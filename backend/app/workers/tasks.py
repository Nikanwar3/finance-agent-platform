"""Celery tasks — the actual background-worker execution of the month-end
close and webhook-triggered financial events, decoupled from the
request/response cycle of the API.

``POST /api/close/{company_id}`` and the webhook endpoint only enqueue a
task and return immediately; a separate ``worker`` process (see
docker-compose.yml) pulls it off the RabbitMQ-backed queue and runs it.
Progress/completion events are published to Redis pub/sub so the API
process's WebSocket connections can relay them to the frontend without
polling the DB.

Every task here shares the same bounded retry-with-backoff policy: on
failure it retries up to ``settings.TASK_MAX_RETRIES`` times with capped
exponential backoff, and once that budget is exhausted the task is recorded
in the ``dead_letter_tasks`` table (inspectable/requeueable via
``/api/dead-letter``) instead of silently dropping the work. See
``_classify_failure``/``_backoff_seconds`` (pure, unit-tested in isolation)
for the retry/DLQ decision itself, and ``app/core/celery_app.py`` for the
RabbitMQ-level dead-letter-exchange wiring backing it.
"""
import json
import logging
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from ..agents.agent_workflows import IntercompanyEliminationAgent, OrchestratorAgent
from ..agents.base import redis_client, MockRedis
from ..core.audit import record_audit
from ..core.celery_app import celery_app
from ..core.config import settings
from ..models.database import SessionLocal
from ..models.domain import DeadLetterTask, FinancialTransaction, WorkflowRun

logger = logging.getLogger(__name__)

CLOSE_EVENTS_CHANNEL = "close_events"

# One orchestrator per worker process — its sub-agents are stateless aside
# from the shared Redis memory, so it's safe to reuse across tasks.
_orchestrator = OrchestratorAgent()
_intercompany_agent = IntercompanyEliminationAgent()


def publish_close_event(payload: dict) -> None:
    if isinstance(redis_client, MockRedis):
        # No real Redis available (local dev without Docker) — there's no
        # cross-process pub/sub to relay to, so just skip it.
        return
    try:
        redis_client.publish(CLOSE_EVENTS_CHANNEL, json.dumps(payload))
    except Exception:
        logger.warning("failed_to_publish_close_event", exc_info=True, extra={"payload": payload})


def _classify_failure(attempt: int, max_retries: int) -> str:
    """Pure retry/DLQ decision, kept free of any Celery ``self``/broker state
    so it's trivially unit-testable: given how many attempts have already
    been made (``attempt`` is Celery's 0-indexed ``self.request.retries``)
    and the bound on retries, decide whether to retry again or dead-letter."""
    return "retry" if attempt < max_retries else "dead_letter"


def _backoff_seconds(attempt: int, base: int = 2, cap: Optional[int] = None) -> int:
    """Capped exponential backoff: 2s, 4s, 8s, ... up to ``cap`` seconds."""
    cap = settings.TASK_RETRY_BACKOFF_CAP_SECONDS if cap is None else cap
    return min(base ** (attempt + 1), cap)


def _send_to_dead_letter(
    task_name: str,
    task_args: List[Any],
    task_kwargs: Dict[str, Any],
    original_task_id: Optional[str],
    exc: Exception,
    attempts: int,
) -> DeadLetterTask:
    db = SessionLocal()
    try:
        entry = DeadLetterTask(
            task_name=task_name,
            task_args=json.dumps(task_args, default=str),
            task_kwargs=json.dumps(task_kwargs, default=str),
            original_task_id=original_task_id,
            error=f"{exc.__class__.__name__}: {exc}",
            attempts=attempts,
            status="dead",
        )
        db.add(entry)
        db.commit()
        db.refresh(entry)
        record_audit(
            db, actor="celery", action="task.dead_lettered",
            entity_type="task", entity_id=entry.id,
            details={"task_name": task_name, "original_task_id": original_task_id, "error": entry.error},
        )
        logger.error(
            "task_dead_lettered",
            extra={"task_name": task_name, "original_task_id": original_task_id, "attempts": attempts},
        )
        return entry
    finally:
        db.close()


def _get_or_create_workflow_run(
    db, workflow_run_id: Optional[int], company_id: Optional[str], workflow_type: str, trigger: str = "api"
) -> WorkflowRun:
    if workflow_run_id is not None:
        run = db.query(WorkflowRun).filter(WorkflowRun.id == workflow_run_id).first()
        if run is not None:
            return run
    run = WorkflowRun(workflow_type=workflow_type, company_id=company_id, status="pending", trigger=trigger)
    db.add(run)
    db.commit()
    db.refresh(run)
    return run


@celery_app.task(name="app.workers.tasks.run_company_close_task", bind=True, max_retries=settings.TASK_MAX_RETRIES)
def run_company_close_task(self, company_id: str, workflow_run_id: Optional[int] = None):
    logger.info("close_task_started", extra={"company_id": company_id, "attempt": self.request.retries + 1})
    publish_close_event({"event": "close_started", "company_id": company_id})

    db = SessionLocal()
    try:
        workflow_run = _get_or_create_workflow_run(db, workflow_run_id, company_id, "month_end_close")
        workflow_run.attempt = self.request.retries + 1
        workflow_run.celery_task_id = self.request.id
        db.commit()

        start = time.perf_counter()
        success = _orchestrator.run_company_close(company_id, db, workflow_run=workflow_run)
        duration_ms = round((time.perf_counter() - start) * 1000, 2)

        workflow_run.status = "succeeded" if success else "failed"
        workflow_run.completed_at = datetime.utcnow()
        workflow_run.duration_ms = duration_ms
        db.commit()

        publish_close_event({
            "event": "close_completed" if success else "close_failed",
            "company_id": company_id,
        })
        logger.info("close_task_finished", extra={"company_id": company_id, "success": success, "duration_ms": duration_ms})
        return {"company_id": company_id, "success": success, "workflow_run_id": workflow_run.id}
    except Exception as exc:
        logger.exception("close_task_failed", extra={"company_id": company_id})
        publish_close_event({"event": "close_failed", "company_id": company_id, "error": str(exc)})

        decision = _classify_failure(self.request.retries, self.max_retries)
        workflow_run.error = f"{exc.__class__.__name__}: {exc}"

        if decision == "dead_letter":
            workflow_run.status = "failed"
            workflow_run.completed_at = datetime.utcnow()
            db.commit()
            _send_to_dead_letter(
                self.name, [company_id], {"workflow_run_id": workflow_run.id},
                self.request.id, exc, attempts=self.request.retries + 1,
            )
            return {"company_id": company_id, "success": False, "workflow_run_id": workflow_run.id, "status": "dead_lettered"}

        workflow_run.status = "retrying"
        db.commit()
        raise self.retry(exc=exc, countdown=_backoff_seconds(self.request.retries))
    finally:
        db.close()


def _dispatch_financial_event(event: Dict[str, Any], db) -> Dict[str, Any]:
    """Book the inbound webhook event and, for events that represent actual
    reconciliation work, dispatch it into the existing agent pipeline rather
    than just recording it."""
    event_id = event["event_id"]
    event_type = event["event_type"]
    company_id = event.get("company_id")

    txn = db.query(FinancialTransaction).filter(FinancialTransaction.external_id == event_id).first()
    if txn is None:
        txn = FinancialTransaction(
            external_id=event_id,
            company_id=company_id,
            event_type=event_type,
            amount=event.get("amount"),
            currency=event.get("currency"),
            status="received",
            raw_payload=json.dumps(event, default=str),
        )
        db.add(txn)
        db.commit()
        db.refresh(txn)

    record_audit(
        db, actor=f"webhook:{event_type}", action="transaction.booked",
        entity_type="financial_transaction", entity_id=txn.id, company_id=company_id,
        details={"event_id": event_id, "event_type": event_type, "amount": event.get("amount")},
    )

    workflow_run_id = None
    if event_type == "transaction_reconciled" and company_id:
        # Route into the existing close-workflow agent pipeline: a reconciled
        # transaction re-runs intercompany elimination for that company so
        # the netted balances reflect it, instead of only being logged.
        run = WorkflowRun(workflow_type="webhook_reconciliation", company_id=company_id, status="running", trigger="webhook")
        db.add(run)
        db.commit()
        db.refresh(run)
        workflow_run_id = run.id

        start = time.perf_counter()
        _intercompany_agent.run(company_id, db)
        run.status = "succeeded"
        run.completed_at = datetime.utcnow()
        run.duration_ms = round((time.perf_counter() - start) * 1000, 2)
        db.commit()

    txn.status = "processed"
    db.commit()

    return {"event_id": event_id, "transaction_id": txn.id, "workflow_run_id": workflow_run_id}


@celery_app.task(
    name="app.workers.tasks.process_webhook_event_task", bind=True, max_retries=settings.TASK_MAX_RETRIES
)
def process_webhook_event_task(self, event: Dict[str, Any]):
    db = SessionLocal()
    try:
        result = _dispatch_financial_event(event, db)
        logger.info("webhook_event_processed", extra={"event_id": event.get("event_id")})
        return {**result, "status": "processed"}
    except Exception as exc:
        logger.exception("webhook_event_processing_failed", extra={"event_id": event.get("event_id")})
        decision = _classify_failure(self.request.retries, self.max_retries)

        if decision == "dead_letter":
            _send_to_dead_letter(
                self.name, [event], {}, self.request.id, exc, attempts=self.request.retries + 1,
            )
            return {"event_id": event.get("event_id"), "status": "dead_lettered"}

        raise self.retry(exc=exc, countdown=_backoff_seconds(self.request.retries))
    finally:
        db.close()
