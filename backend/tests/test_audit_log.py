"""The append-only audit trail (AuditLog / app.core.audit.record_audit) and
its query endpoint. Every agent action (via log_agent_action) and every
financial mutation (close requested, webhook received, dead-letter
requeued, idempotent replay) writes one of these."""
import json

from app.core.audit import record_audit
from app.models.database import SessionLocal
from app.models.domain import AuditLog, Company


def test_record_audit_persists_actor_action_and_details():
    db = SessionLocal()
    entry = record_audit(
        db, actor="api", action="close.requested",
        entity_type="company", entity_id="acme_corp", company_id="acme_corp",
        details={"foo": "bar"}, request_id="req-1",
    )
    entry_id = entry.id
    db.close()

    db = SessionLocal()
    fetched = db.query(AuditLog).filter(AuditLog.id == entry_id).first()
    db.close()

    assert fetched.actor == "api"
    assert fetched.action == "close.requested"
    assert fetched.company_id == "acme_corp"
    assert fetched.request_id == "req-1"
    assert json.loads(fetched.details) == {"foo": "bar"}


def test_close_request_is_audited(client, monkeypatch):
    monkeypatch.setattr(
        "app.api.routes.run_company_close_task.delay",
        lambda company_id, workflow_run_id=None: None,
    )

    company_id = client.get("/api/companies").json()[0]["id"]
    client.post(f"/api/close/{company_id}")

    response = client.get(f"/api/audit-logs?company_id={company_id}&action=close.requested")

    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["actor"] == "api"


def test_agent_actions_are_audited(eager_celery):
    import app.workers.tasks as tasks
    from app.models.domain import WorkflowRun

    db = SessionLocal()
    db.add(Company(id="acme_corp", name="Acme Corp", industry="Tech", revenue_annual=1_000_000, employees=50))
    run = WorkflowRun(workflow_type="month_end_close", company_id="acme_corp", status="pending", trigger="api")
    db.add(run)
    db.commit()
    db.refresh(run)
    run_id = run.id
    db.close()

    tasks.run_company_close_task.apply(args=["acme_corp"], kwargs={"workflow_run_id": run_id})

    db = SessionLocal()
    agent_audit_entries = db.query(AuditLog).filter(AuditLog.company_id == "acme_corp", AuditLog.actor != "api").all()
    db.close()

    # One per agent action across the whole DAG (trial balance, variance, fx
    # rate, accrual, intercompany, orchestrator start/finish) — just assert
    # there's a healthy, non-trivial trail rather than an exact brittle count.
    assert len(agent_audit_entries) >= 10
    assert any(e.action == "agent.started_close_workflow" for e in agent_audit_entries)


def test_audit_log_endpoint_orders_newest_first(client):
    db = SessionLocal()
    record_audit(db, actor="system", action="event.one")
    record_audit(db, actor="system", action="event.two")
    db.close()

    response = client.get("/api/audit-logs?actor=system")

    assert response.status_code == 200
    body = response.json()
    assert [b["action"] for b in body] == ["event.two", "event.one"]
