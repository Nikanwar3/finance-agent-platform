"""POST /api/webhooks/financial-events — HMAC signature verification,
payload validation, and idempotent dispatch onto the Celery/RabbitMQ queue.
Task dispatch itself is monkeypatched here (narrow endpoint-level tests);
see test_integration_e2e.py for the full webhook -> workflow -> audit path
exercised with real (eager-mode) task execution."""
import hashlib
import hmac
import json

from app.models.database import SessionLocal
from app.models.domain import Company

WEBHOOK_SECRET = "test-webhook-secret"  # matches conftest.py's WEBHOOK_SECRET env default


def _sign(body: bytes) -> str:
    return hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


def _first_company_id():
    db = SessionLocal()
    company_id = db.query(Company).first().id
    db.close()
    return company_id


def _payload(company_id, event_id="evt_1", event_type="payment_settled", amount=100.0):
    return {
        "event_id": event_id,
        "event_type": event_type,
        "company_id": company_id,
        "amount": amount,
        "currency": "USD",
    }


def test_webhook_rejects_missing_signature(client):
    body = json.dumps(_payload(_first_company_id())).encode()
    response = client.post("/api/webhooks/financial-events", content=body)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "WEBHOOK_SIGNATURE_INVALID"


def test_webhook_rejects_wrong_signature(client):
    body = json.dumps(_payload(_first_company_id())).encode()
    response = client.post(
        "/api/webhooks/financial-events", content=body,
        headers={"X-Signature-256": "deadbeef" * 8},
    )

    assert response.status_code == 401


def test_webhook_rejects_malformed_payload(client):
    body = b'{"not": "a valid event"}'
    response = client.post(
        "/api/webhooks/financial-events", content=body,
        headers={"X-Signature-256": _sign(body)},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "WEBHOOK_PAYLOAD_INVALID"


def test_webhook_accepted_and_dispatched_to_worker(client, monkeypatch):
    dispatched = []

    class _FakeAsyncResult:
        id = "task-123"

    monkeypatch.setattr(
        "app.api.webhooks.process_webhook_event_task.delay",
        lambda event: dispatched.append(event) or _FakeAsyncResult(),
    )

    body = json.dumps(_payload(_first_company_id())).encode()
    response = client.post(
        "/api/webhooks/financial-events", content=body,
        headers={"X-Signature-256": _sign(body)},
    )

    assert response.status_code == 202
    data = response.json()
    assert data["event_id"] == "evt_1"
    assert data["task_id"] == "task-123"
    assert len(dispatched) == 1
    assert dispatched[0]["event_type"] == "payment_settled"


def test_webhook_replay_of_same_event_id_is_a_noop(client, monkeypatch):
    """Redelivery of the same webhook event (same event_id, no explicit
    Idempotency-Key header) must not re-dispatch the task a second time."""
    dispatched = []

    class _FakeAsyncResult:
        id = "task-456"

    monkeypatch.setattr(
        "app.api.webhooks.process_webhook_event_task.delay",
        lambda event: dispatched.append(event) or _FakeAsyncResult(),
    )

    body = json.dumps(_payload(_first_company_id(), event_id="evt_replay")).encode()
    headers = {"X-Signature-256": _sign(body)}

    first = client.post("/api/webhooks/financial-events", content=body, headers=headers)
    second = client.post("/api/webhooks/financial-events", content=body, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json() == second.json()
    assert len(dispatched) == 1


def test_webhook_same_event_id_different_payload_conflicts(client, monkeypatch):
    monkeypatch.setattr(
        "app.api.webhooks.process_webhook_event_task.delay",
        lambda event: type("R", (), {"id": "t"})(),
    )

    company_id = _first_company_id()
    body1 = json.dumps(_payload(company_id, event_id="evt_conflict", amount=100.0)).encode()
    body2 = json.dumps(_payload(company_id, event_id="evt_conflict", amount=999.0)).encode()

    first = client.post("/api/webhooks/financial-events", content=body1, headers={"X-Signature-256": _sign(body1)})
    second = client.post("/api/webhooks/financial-events", content=body2, headers={"X-Signature-256": _sign(body2)})

    assert first.status_code == 202
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_webhook_unsigned_accepted_when_no_secret_configured(client, monkeypatch):
    """With WEBHOOK_SECRET unset (documented local-dev default), signature
    checking degrades to a no-op rather than rejecting every event."""
    monkeypatch.setattr("app.api.webhooks.settings.WEBHOOK_SECRET", "")
    monkeypatch.setattr(
        "app.api.webhooks.process_webhook_event_task.delay",
        lambda event: type("R", (), {"id": "t"})(),
    )

    body = json.dumps(_payload(_first_company_id(), event_id="evt_unsigned")).encode()
    response = client.post("/api/webhooks/financial-events", content=body)

    assert response.status_code == 202
