"""Per-workflow-run status tracking (WorkflowRun) and integration-failure
recovery: a failed step's state is preserved so a retry resumes from where
it left off instead of restarting the whole close from scratch."""
from unittest.mock import patch

from app.agents.agent_workflows import OrchestratorAgent
from app.models.database import SessionLocal
from app.models.domain import ActionLog, Company, WorkflowRun


def _seed_company(company_id="acme_corp"):
    db = SessionLocal()
    db.add(Company(id=company_id, name="Acme Corp", industry="Tech", revenue_annual=1_000_000, employees=50))
    db.commit()
    db.close()
    return company_id


# --- Status transitions / API --------------------------------------------

def test_close_creates_a_pending_workflow_run(client, monkeypatch):
    monkeypatch.setattr(
        "app.api.routes.run_company_close_task.delay",
        lambda company_id, workflow_run_id=None: None,
    )

    company_id = client.get("/api/companies").json()[0]["id"]
    response = client.post(f"/api/close/{company_id}")
    run_id = response.json()["workflow_run_id"]

    status_response = client.get(f"/api/workflow-runs/{run_id}")

    assert status_response.status_code == 200
    body = status_response.json()
    assert body["workflow_type"] == "month_end_close"
    assert body["company_id"] == company_id
    assert body["status"] == "pending"


def test_unknown_workflow_run_returns_404(client):
    response = client.get("/api/workflow-runs/999999")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "WORKFLOW_RUN_NOT_FOUND"


def test_list_workflow_runs_filters_by_company_and_status(client, monkeypatch):
    monkeypatch.setattr(
        "app.api.routes.run_company_close_task.delay",
        lambda company_id, workflow_run_id=None: None,
    )

    companies = client.get("/api/companies").json()
    client.post(f"/api/close/{companies[0]['id']}")
    client.post(f"/api/close/{companies[1]['id']}")

    response = client.get(f"/api/workflow-runs?company_id={companies[0]['id']}")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["company_id"] == companies[0]["id"]


def test_run_company_close_task_tracks_status_and_duration(eager_celery, monkeypatch):
    """Runs the real Celery task body (eager mode) end to end against the
    real OrchestratorAgent — no OpenAI/network calls happen because the
    mock agents never call out to the LLM (see agent_workflows.py)."""
    import app.workers.tasks as tasks

    company_id = _seed_company()

    db = SessionLocal()
    run = WorkflowRun(workflow_type="month_end_close", company_id=company_id, status="pending", trigger="api")
    db.add(run)
    db.commit()
    db.refresh(run)
    run_id = run.id
    db.close()

    result = tasks.run_company_close_task.apply(args=[company_id], kwargs={"workflow_run_id": run_id})

    assert result.successful()
    assert result.result["success"] is True

    db = SessionLocal()
    refreshed = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    db.close()

    assert refreshed.status == "succeeded"
    assert refreshed.completed_at is not None
    assert refreshed.duration_ms is not None and refreshed.duration_ms >= 0


# --- Integration failure recovery: resume from the failed step -------------

def test_close_recovers_from_external_api_failure(eager_celery):
    """Force the FX Rate Agent's external-API call to fail on the first
    attempt. The task retries and the close still completes successfully —
    the FX Rate Agent step itself is re-run with a working call the second
    time (see test below for proof that *earlier, already-completed* levels
    are not redone on a later-level failure)."""
    import app.workers.tasks as tasks

    company_id = _seed_company()

    db = SessionLocal()
    run = WorkflowRun(workflow_type="month_end_close", company_id=company_id, status="pending", trigger="api")
    db.add(run)
    db.commit()
    db.refresh(run)
    run_id = run.id
    db.close()

    call_count = {"n": 0}

    def flaky_get_exchange_rate(base, quote):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("FX provider unreachable")
        return {"base": base, "quote": quote, "rate": 0.9, "source": "fallback", "fetched_at": "2026-01-01T00:00:00+00:00"}

    with patch("app.agents.agent_workflows.get_exchange_rate", side_effect=flaky_get_exchange_rate):
        result = tasks.run_company_close_task.apply(args=[company_id], kwargs={"workflow_run_id": run_id})

    assert result.successful()
    assert result.result["success"] is True
    assert call_count["n"] == 2  # failed once, succeeded on the retry

    db = SessionLocal()
    refreshed = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    db.close()
    assert refreshed.status == "succeeded"
    assert refreshed.attempt == 2


def test_close_resumes_from_failed_step_instead_of_restarting(eager_celery):
    """Force a later-DAG-level step (accrual verification) to fail on its
    first invocation only. The retry must resume *after* the already-settled
    trial-balance/variance/FX-rate level rather than redoing it — observable
    here as those steps only being logged once, even though the close as a
    whole took two attempts."""
    import app.workers.tasks as tasks
    from app.agents.agent_workflows import AccrualVerificationAgent

    company_id = _seed_company()

    db = SessionLocal()
    run = WorkflowRun(workflow_type="month_end_close", company_id=company_id, status="pending", trigger="api")
    db.add(run)
    db.commit()
    db.refresh(run)
    run_id = run.id
    db.close()

    call_count = {"n": 0}
    real_run = AccrualVerificationAgent.run

    def flaky_run(self, company_id, db):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("accrual data source unavailable")
        return real_run(self, company_id, db)

    with patch.object(AccrualVerificationAgent, "run", flaky_run):
        result = tasks.run_company_close_task.apply(args=[company_id], kwargs={"workflow_run_id": run_id})

    assert result.successful()
    assert result.result["success"] is True

    db = SessionLocal()
    refreshed = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    trial_balance_logs = db.query(ActionLog).filter(
        ActionLog.company_id == company_id, ActionLog.agent_name == "Trial Balance Validator"
    ).all()
    resumed_logs = db.query(ActionLog).filter(
        ActionLog.company_id == company_id, ActionLog.action == "Resumed Close Workflow"
    ).all()
    db.close()

    assert refreshed.status == "succeeded"
    assert refreshed.attempt == 2
    # The level containing trial-balance validation (which completed before
    # the accrual-level failure) was NOT re-run on retry.
    assert len(trial_balance_logs) == 2  # "Started Validation" + one outcome log
    assert len(resumed_logs) == 1
