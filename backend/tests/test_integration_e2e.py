"""End-to-end: webhook -> idempotency -> agent workflow -> audit log.

Exercises the real Celery task body (via the `eager_celery` fixture — no
broker needed) instead of monkeypatching `.delay`, so this covers what
actually happens to an inbound "transaction reconciled" webhook: signature
verification, idempotent dedup, booking the transaction, dispatching into
the existing IntercompanyEliminationAgent, and the resulting audit trail —
all the way through to the workflow-status and audit-log query endpoints.
"""
import hashlib
import hmac
import json

from app.models.database import SessionLocal
from app.models.domain import AuditLog, Company, FinancialTransaction, WorkflowRun

WEBHOOK_SECRET = "test-webhook-secret"


def _sign(body: bytes) -> str:
    return hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _seed_company(company_id="acme_corp"):
    db = SessionLocal()
    db.add(Company(id=company_id, name="Acme Corp", industry="Tech", revenue_annual=1_000_000, employees=50))
    db.commit()
    db.close()


def test_webhook_to_audit_log_full_path(client, eager_celery):
    company_id = "acme_corp"
    _seed_company(company_id)

    payload = {
        "event_id": "evt_e2e_1",
        "event_type": "transaction_reconciled",
        "company_id": company_id,
        "amount": 1500.0,
        "currency": "USD",
    }
    body = json.dumps(payload).encode()
    headers = {"X-Signature-256": _sign(body), "Content-Type": "application/json"}

    # 1. Webhook ingestion: signature-verified, 202 Accepted, dispatched
    #    (eager mode runs the Celery task inline, synchronously).
    response = client.post("/api/webhooks/financial-events", content=body, headers=headers)
    assert response.status_code == 202
    ack = response.json()
    assert ack["event_id"] == "evt_e2e_1"

    # 2. The financial transaction was booked exactly once.
    db = SessionLocal()
    txn = db.query(FinancialTransaction).filter(FinancialTransaction.external_id == "evt_e2e_1").first()
    assert txn is not None
    assert txn.status == "processed"
    assert txn.company_id == company_id
    db.close()

    # 3. A workflow run was created for the reconciliation and succeeded —
    #    queryable via the workflow-status endpoint.
    runs_response = client.get(f"/api/workflow-runs?company_id={company_id}&workflow_type=webhook_reconciliation")
    assert runs_response.status_code == 200
    runs = runs_response.json()
    assert len(runs) == 1
    assert runs[0]["status"] == "succeeded"
    assert runs[0]["duration_ms"] is not None

    run_detail = client.get(f"/api/workflow-runs/{runs[0]['id']}")
    assert run_detail.status_code == 200

    # 4. The whole path left an audit trail: webhook received, transaction
    #    booked, and the dispatched agent's actions.
    audit_response = client.get(f"/api/audit-logs?company_id={company_id}")
    assert audit_response.status_code == 200
    actions = [entry["action"] for entry in audit_response.json()]
    assert "webhook.received" in actions
    assert "transaction.booked" in actions
    assert any(a.startswith("agent.") for a in actions)

    # 5. Idempotency: redelivering the identical webhook event must not
    #    double-book the transaction or re-run the reconciliation workflow.
    replay = client.post("/api/webhooks/financial-events", content=body, headers=headers)
    assert replay.status_code == 202
    assert replay.json() == ack

    db = SessionLocal()
    assert db.query(FinancialTransaction).filter(FinancialTransaction.external_id == "evt_e2e_1").count() == 1
    assert db.query(WorkflowRun).filter(
        WorkflowRun.company_id == company_id, WorkflowRun.workflow_type == "webhook_reconciliation"
    ).count() == 1
    db.close()


def test_payment_settled_event_books_transaction_without_running_agent_pipeline(client, eager_celery):
    """payment_settled is a terminal financial event (just needs booking +
    audit) — it should NOT spin up a reconciliation workflow run, unlike
    transaction_reconciled."""
    company_id = "acme_corp"
    _seed_company(company_id)

    payload = {
        "event_id": "evt_payment_1",
        "event_type": "payment_settled",
        "company_id": company_id,
        "amount": 250.0,
        "currency": "USD",
    }
    body = json.dumps(payload).encode()
    response = client.post(
        "/api/webhooks/financial-events", content=body, headers={"X-Signature-256": _sign(body)}
    )

    assert response.status_code == 202

    db = SessionLocal()
    txn = db.query(FinancialTransaction).filter(FinancialTransaction.external_id == "evt_payment_1").first()
    workflow_runs = db.query(WorkflowRun).filter(WorkflowRun.company_id == company_id).count()
    audit_actions = [a.action for a in db.query(AuditLog).filter(AuditLog.company_id == company_id).all()]
    db.close()

    assert txn is not None
    assert txn.status == "processed"
    assert workflow_runs == 0
    assert "transaction.booked" in audit_actions
    assert "webhook.received" in audit_actions
