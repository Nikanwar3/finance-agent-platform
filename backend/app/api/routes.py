import json
from datetime import datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Depends, Header, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..core.audit import record_audit
from ..core.config import settings
from ..core.exceptions import (
    CloseAlreadyInProgressError,
    CompanyNotFoundError,
    DeadLetterTaskNotFoundError,
    IdempotencyKeyConflictError,
    IdempotencyRequestInProgressError,
    UnknownCurrencyError,
    WorkflowRunNotFoundError,
)
from ..core.idempotency import IdempotencyConflict, begin, complete, fingerprint, get_cached_response
from ..core.logging_config import request_id_ctx_var
from ..core.market_data_client import ExchangeRateError, get_exchange_rate
from ..core.rate_limit import limiter
from ..models.database import get_db
from ..models.domain import ActionLog, AuditLog, Company, DeadLetterTask, Issue, WorkflowRun
from ..schemas.domain import (
    ActionLogResponse,
    AuditLogResponse,
    CompanyResponse,
    DeadLetterTaskResponse,
    ExchangeRateResponse,
    IssueResponse,
    ProcessingTimeReportResponse,
    WorkflowRunResponse,
    WorkflowStatsBucket,
    WorkflowStatsResponse,
)
from ..workers.tasks import process_webhook_event_task, run_company_close_task

router = APIRouter()

# Requests/minute allowed for the (cheap) list/read endpoints vs. the
# (expensive — enqueues a multi-agent workflow) close-trigger endpoint.
LIST_RATE_LIMIT = "60/minute"
CLOSE_RATE_LIMIT = "5/minute"
CLOSE_ENDPOINT = "close"


# WebSockets connection manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in self.active_connections:
            await connection.send_text(message)

manager = ConnectionManager()

@router.get("/companies", response_model=List[CompanyResponse])
@limiter.limit(LIST_RATE_LIMIT)
def get_companies(request: Request, db: Session = Depends(get_db)):
    return db.query(Company).all()

@router.get("/companies/{company_id}", response_model=CompanyResponse)
@limiter.limit(LIST_RATE_LIMIT)
def get_company(request: Request, company_id: str, db: Session = Depends(get_db)):
    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise CompanyNotFoundError(company_id)
    return company

@router.get("/companies/{company_id}/issues", response_model=List[IssueResponse])
@limiter.limit(LIST_RATE_LIMIT)
def get_company_issues(request: Request, company_id: str, db: Session = Depends(get_db)):
    return db.query(Issue).filter(Issue.company_id == company_id).all()

@router.get("/issues", response_model=List[IssueResponse])
@limiter.limit(LIST_RATE_LIMIT)
def get_all_issues(request: Request, db: Session = Depends(get_db)):
    return db.query(Issue).all()

@router.get("/logs", response_model=List[ActionLogResponse])
@limiter.limit(LIST_RATE_LIMIT)
def get_logs(request: Request, db: Session = Depends(get_db)):
    return db.query(ActionLog).order_by(ActionLog.timestamp.desc()).limit(100).all()

@router.post("/close/{company_id}")
@limiter.limit(CLOSE_RATE_LIMIT)
def run_month_end_close(
    request: Request,
    company_id: str,
    db: Session = Depends(get_db),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Trigger a company's month-end close.

    Mutating + potentially retried by clients (a dropped connection
    shouldn't double-queue the workflow), so this honors an optional
    ``Idempotency-Key`` header: replaying the same key returns the original
    response instead of re-triggering the close (see
    ``app.core.idempotency``).
    """
    request_fp = fingerprint({"company_id": company_id})

    if idempotency_key:
        try:
            cached_status, cached = get_cached_response(db, idempotency_key, CLOSE_ENDPOINT, request_fp)
        except IdempotencyConflict as exc:
            raise IdempotencyKeyConflictError(str(exc))

        if cached_status == "completed":
            record_audit(
                db, actor="api", action="idempotency.replayed", entity_type="close",
                entity_id=company_id, company_id=company_id, request_id=request_id_ctx_var.get(),
            )
            return cached["body"]
        if cached_status == "processing":
            raise IdempotencyRequestInProgressError(idempotency_key)

    company = db.query(Company).filter(Company.id == company_id).first()
    if not company:
        raise CompanyNotFoundError(company_id)
    if company.status == "in_progress":
        raise CloseAlreadyInProgressError(company_id)

    if idempotency_key:
        reservation = begin(db, idempotency_key, CLOSE_ENDPOINT, request_fp)
        if reservation is None:
            raise IdempotencyRequestInProgressError(idempotency_key)

    workflow_run = WorkflowRun(workflow_type="month_end_close", company_id=company_id, status="pending", trigger="api")
    db.add(workflow_run)
    db.commit()
    db.refresh(workflow_run)

    record_audit(
        db, actor="api", action="close.requested", entity_type="workflow_run",
        entity_id=workflow_run.id, company_id=company_id, request_id=request_id_ctx_var.get(),
    )

    # Enqueue onto the Celery/RabbitMQ task queue and return immediately —
    # the actual multi-agent close workflow runs in a separate `worker`
    # process (see docker-compose.yml), not on this request's thread.
    run_company_close_task.delay(company_id, workflow_run_id=workflow_run.id)

    body = {"message": "Close process queued", "company_id": company_id, "workflow_run_id": workflow_run.id}

    if idempotency_key:
        complete(db, idempotency_key, CLOSE_ENDPOINT, 200, body)

    return body

@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
            # Just keep the connection alive; server -> client updates are
            # pushed via ConnectionManager.broadcast() from the Redis
            # pub/sub relay (see services/pubsub_relay.py), not in response
            # to anything the client sends here.
    except WebSocketDisconnect:
        manager.disconnect(websocket)


# --- External market-data integration -------------------------------------

@router.get("/fx-rates/{base}/{quote}", response_model=ExchangeRateResponse)
@limiter.limit(LIST_RATE_LIMIT)
def get_fx_rate(request: Request, base: str, quote: str):
    """Current reference exchange rate from the external FX provider (see
    app/core/market_data_client.py), the same client the close workflow's
    FX Rate Agent uses for intercompany revaluation."""
    try:
        return get_exchange_rate(base, quote)
    except ExchangeRateError as exc:
        raise UnknownCurrencyError(str(exc))


# --- Workflow execution status tracking -----------------------------------

@router.get("/workflow-runs", response_model=List[WorkflowRunResponse])
@limiter.limit(LIST_RATE_LIMIT)
def list_workflow_runs(
    request: Request,
    db: Session = Depends(get_db),
    company_id: Optional[str] = None,
    workflow_type: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
):
    query = db.query(WorkflowRun)
    if company_id:
        query = query.filter(WorkflowRun.company_id == company_id)
    if workflow_type:
        query = query.filter(WorkflowRun.workflow_type == workflow_type)
    if status:
        query = query.filter(WorkflowRun.status == status)
    return query.order_by(WorkflowRun.started_at.desc()).limit(min(limit, 500)).all()


@router.get("/workflow-runs/{run_id}", response_model=WorkflowRunResponse)
@limiter.limit(LIST_RATE_LIMIT)
def get_workflow_run(request: Request, run_id: int, db: Session = Depends(get_db)):
    run = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    if not run:
        raise WorkflowRunNotFoundError(run_id)
    return run


# --- Audit log --------------------------------------------------------------

@router.get("/audit-logs", response_model=List[AuditLogResponse])
@limiter.limit(LIST_RATE_LIMIT)
def list_audit_logs(
    request: Request,
    db: Session = Depends(get_db),
    company_id: Optional[str] = None,
    actor: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 200,
):
    query = db.query(AuditLog)
    if company_id:
        query = query.filter(AuditLog.company_id == company_id)
    if actor:
        query = query.filter(AuditLog.actor == actor)
    if action:
        query = query.filter(AuditLog.action == action)
    return query.order_by(AuditLog.created_at.desc()).limit(min(limit, 1000)).all()


# --- Dead-letter queue inspection/requeue -----------------------------------

@router.get("/dead-letter", response_model=List[DeadLetterTaskResponse])
@limiter.limit(LIST_RATE_LIMIT)
def list_dead_letter_tasks(request: Request, db: Session = Depends(get_db), status: Optional[str] = None):
    query = db.query(DeadLetterTask)
    if status:
        query = query.filter(DeadLetterTask.status == status)
    return query.order_by(DeadLetterTask.created_at.desc()).all()


_REQUEUEABLE_TASKS = {
    "app.workers.tasks.run_company_close_task": run_company_close_task,
    "app.workers.tasks.process_webhook_event_task": process_webhook_event_task,
}


@router.post("/dead-letter/{task_id}/requeue")
@limiter.limit(CLOSE_RATE_LIMIT)
def requeue_dead_letter_task(request: Request, task_id: int, db: Session = Depends(get_db)):
    record = db.query(DeadLetterTask).filter(DeadLetterTask.id == task_id).first()
    if not record:
        raise DeadLetterTaskNotFoundError(task_id)

    task = _REQUEUEABLE_TASKS.get(record.task_name)
    args = json.loads(record.task_args) if record.task_args else []
    kwargs = json.loads(record.task_kwargs) if record.task_kwargs else {}

    if task is not None:
        task.delay(*args, **kwargs)

    record.status = "requeued"
    record.requeued_at = datetime.utcnow()
    db.commit()

    record_audit(
        db, actor="api", action="dead_letter.requeued", entity_type="task", entity_id=task_id,
        details={"task_name": record.task_name}, request_id=request_id_ctx_var.get(),
    )

    return {"message": "Requeued", "task_id": task_id, "task_name": record.task_name}


# --- Processing-time (automation vs. manual baseline) report ---------------

@router.get("/metrics/processing-time", response_model=ProcessingTimeReportResponse)
@limiter.limit(LIST_RATE_LIMIT)
def get_processing_time_report(
    request: Request, db: Session = Depends(get_db), workflow_type: str = "month_end_close"
):
    durations_ms = [
        row[0]
        for row in db.query(WorkflowRun.duration_ms)
        .filter(WorkflowRun.workflow_type == workflow_type, WorkflowRun.status == "succeeded",
                WorkflowRun.duration_ms.isnot(None))
        .all()
    ]

    manual_baseline_minutes = settings.MANUAL_CLOSE_BASELINE_MINUTES

    if not durations_ms:
        return {
            "workflow_type": workflow_type,
            "sample_size": 0,
            "avg_automated_minutes": None,
            "min_automated_minutes": None,
            "max_automated_minutes": None,
            "manual_baseline_minutes": manual_baseline_minutes,
            "minutes_saved_per_run": None,
            "percent_faster": None,
        }

    durations_min = [d / 60000 for d in durations_ms]
    avg_minutes = sum(durations_min) / len(durations_min)

    return {
        "workflow_type": workflow_type,
        "sample_size": len(durations_min),
        "avg_automated_minutes": round(avg_minutes, 4),
        "min_automated_minutes": round(min(durations_min), 4),
        "max_automated_minutes": round(max(durations_min), 4),
        "manual_baseline_minutes": manual_baseline_minutes,
        "minutes_saved_per_run": round(manual_baseline_minutes - avg_minutes, 4),
        "percent_faster": round((1 - avg_minutes / manual_baseline_minutes) * 100, 2) if manual_baseline_minutes else None,
    }


# --- Dashboard analytics: completion/failure rates over time ---------------

_TRACKED_STATUSES = ("succeeded", "failed", "running", "pending", "retrying")


@router.get("/analytics/workflow-stats", response_model=WorkflowStatsResponse)
@limiter.limit(LIST_RATE_LIMIT)
def get_workflow_stats(
    request: Request, db: Session = Depends(get_db), workflow_type: Optional[str] = None, days: int = 30
):
    """Per-day workflow run counts by status, for the completion/failure-rate
    dashboard chart. DB-agnostic (works on both the SQLite used in tests/
    local dev and the Postgres used in production) by grouping on
    ``func.date(started_at)``, which both support."""
    since = datetime.utcnow() - timedelta(days=max(days, 1))

    query = db.query(
        func.date(WorkflowRun.started_at).label("day"),
        WorkflowRun.status,
        func.count(WorkflowRun.id),
    ).filter(WorkflowRun.started_at >= since)
    if workflow_type:
        query = query.filter(WorkflowRun.workflow_type == workflow_type)
    rows = query.group_by("day", WorkflowRun.status).order_by("day").all()

    buckets_by_day: dict[str, dict[str, int]] = {}
    for day, status_value, count in rows:
        day_key = str(day)
        bucket = buckets_by_day.setdefault(day_key, {s: 0 for s in _TRACKED_STATUSES})
        if status_value in bucket:
            bucket[status_value] = count

    totals = {s: 0 for s in _TRACKED_STATUSES}
    buckets = []
    for day_key in sorted(buckets_by_day.keys()):
        counts = buckets_by_day[day_key]
        total = sum(counts.values())
        for s in _TRACKED_STATUSES:
            totals[s] += counts[s]
        buckets.append(WorkflowStatsBucket(date=day_key, total=total, **counts))

    totals_total = sum(totals.values())
    return WorkflowStatsResponse(
        workflow_type=workflow_type,
        buckets=buckets,
        totals=WorkflowStatsBucket(date="total", total=totals_total, **totals),
    )
