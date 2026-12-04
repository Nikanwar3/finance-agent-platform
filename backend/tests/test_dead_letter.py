"""Bounded retry-with-backoff, then dead-letter, for Celery tasks
(app.workers.tasks). The pure decision functions are tested directly;
`test_task_lands_in_dead_letter_after_exhausting_retries` exercises the real
task body end to end via Celery's eager-execution mode (no broker needed —
see the `eager_celery` fixture in conftest.py), and the remaining tests cover
the inspect/requeue API."""
import app.workers.tasks as tasks
from app.models.database import SessionLocal
from app.models.domain import Company, DeadLetterTask


def _first_company_id():
    db = SessionLocal()
    company_id = db.query(Company).first().id
    db.close()
    return company_id


# --- Pure retry/backoff decision functions ----------------------------------

def test_classify_failure_retries_below_the_bound():
    assert tasks._classify_failure(attempt=0, max_retries=3) == "retry"
    assert tasks._classify_failure(attempt=2, max_retries=3) == "retry"


def test_classify_failure_dead_letters_at_the_bound():
    assert tasks._classify_failure(attempt=3, max_retries=3) == "dead_letter"
    assert tasks._classify_failure(attempt=10, max_retries=3) == "dead_letter"


def test_backoff_seconds_grows_and_is_capped():
    assert tasks._backoff_seconds(0, base=2, cap=60) == 2
    assert tasks._backoff_seconds(1, base=2, cap=60) == 4
    assert tasks._backoff_seconds(2, base=2, cap=60) == 8
    assert tasks._backoff_seconds(10, base=2, cap=60) == 60  # capped, not 2**11


# --- Real task execution (eager mode) ---------------------------------------

def test_task_lands_in_dead_letter_after_exhausting_retries(eager_celery, monkeypatch):
    def always_fails(event, db):
        raise RuntimeError("downstream system unavailable")

    monkeypatch.setattr(tasks, "_dispatch_financial_event", always_fails)

    event = {"event_id": "evt_dlq", "event_type": "payment_settled", "company_id": _first_company_id()}
    result = tasks.process_webhook_event_task.apply(args=[event])

    assert result.successful()
    assert result.result["status"] == "dead_lettered"

    db = SessionLocal()
    entries = db.query(DeadLetterTask).all()
    db.close()

    assert len(entries) == 1
    assert entries[0].task_name == "app.workers.tasks.process_webhook_event_task"
    assert entries[0].status == "dead"
    assert entries[0].attempts == tasks.settings.TASK_MAX_RETRIES + 1
    assert "downstream system unavailable" in entries[0].error


def test_task_succeeds_without_dead_lettering_on_transient_then_ok(eager_celery, monkeypatch):
    attempts = {"count": 0}

    def fails_once_then_ok(event, db):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("transient failure")
        return {"event_id": event["event_id"], "transaction_id": 1, "workflow_run_id": None}

    monkeypatch.setattr(tasks, "_dispatch_financial_event", fails_once_then_ok)

    event = {"event_id": "evt_transient", "event_type": "payment_settled", "company_id": _first_company_id()}
    result = tasks.process_webhook_event_task.apply(args=[event])

    assert result.successful()
    assert result.result["status"] == "processed"
    assert attempts["count"] == 2

    db = SessionLocal()
    assert db.query(DeadLetterTask).count() == 0
    db.close()


# --- Inspect/requeue API -----------------------------------------------------

def test_list_dead_letter_tasks_endpoint(client):
    db = SessionLocal()
    db.add(DeadLetterTask(
        task_name="app.workers.tasks.process_webhook_event_task",
        task_args='[{"event_id": "evt_x"}]', task_kwargs="{}",
        original_task_id="abc", error="RuntimeError: boom", attempts=4, status="dead",
    ))
    db.commit()
    db.close()

    response = client.get("/api/dead-letter")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["status"] == "dead"


def test_requeue_dead_letter_task_dispatches_and_marks_requeued(client, monkeypatch):
    redispatched = []
    monkeypatch.setattr(
        "app.api.routes.process_webhook_event_task.delay",
        lambda event: redispatched.append(event),
    )

    db = SessionLocal()
    entry = DeadLetterTask(
        task_name="app.workers.tasks.process_webhook_event_task",
        task_args='[{"event_id": "evt_requeue"}]', task_kwargs="{}",
        original_task_id="abc", error="RuntimeError: boom", attempts=4, status="dead",
    )
    db.add(entry)
    db.commit()
    db.refresh(entry)
    entry_id = entry.id
    db.close()

    response = client.post(f"/api/dead-letter/{entry_id}/requeue")

    assert response.status_code == 200
    assert redispatched == [{"event_id": "evt_requeue"}]

    db = SessionLocal()
    refreshed = db.query(DeadLetterTask).filter(DeadLetterTask.id == entry_id).first()
    db.close()
    assert refreshed.status == "requeued"
    assert refreshed.requeued_at is not None


def test_requeue_unknown_dead_letter_task_returns_404(client):
    response = client.post("/api/dead-letter/999999/requeue")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "DEAD_LETTER_TASK_NOT_FOUND"
