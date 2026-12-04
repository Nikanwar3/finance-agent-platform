"""Idempotency-key dedup mechanism (app.core.idempotency) and its use on the
mutating POST /api/close/{company_id} endpoint."""
from app.core.idempotency import IdempotencyConflict, begin, complete, fingerprint, get_cached_response
from app.models.database import SessionLocal
from app.models.domain import Company, IdempotencyKey


def _first_company_id():
    db = SessionLocal()
    company_id = db.query(Company).first().id
    db.close()
    return company_id


# --- Module-level unit tests -------------------------------------------------

def test_new_key_has_no_cached_response():
    db = SessionLocal()
    status, cached = get_cached_response(db, "key-1", "close", fingerprint({"a": 1}))
    db.close()

    assert status is None
    assert cached is None


def test_begin_then_complete_round_trips_response():
    db = SessionLocal()
    fp = fingerprint({"company_id": "acme"})
    begin(db, "key-2", "close", fp)

    status, cached = get_cached_response(db, "key-2", "close", fp)
    assert status == "processing"
    assert cached is None

    complete(db, "key-2", "close", 200, {"message": "done"})

    status, cached = get_cached_response(db, "key-2", "close", fp)
    db.close()

    assert status == "completed"
    assert cached == {"status_code": 200, "body": {"message": "done"}}


def test_reusing_key_with_different_body_raises_conflict():
    db = SessionLocal()
    begin(db, "key-3", "close", fingerprint({"company_id": "acme"}))

    try:
        get_cached_response(db, "key-3", "close", fingerprint({"company_id": "other"}))
        assert False, "expected IdempotencyConflict"
    except IdempotencyConflict:
        pass
    finally:
        db.close()


def test_begin_returns_none_on_duplicate_reservation():
    db = SessionLocal()
    fp = fingerprint({"company_id": "acme"})
    first = begin(db, "key-4", "close", fp)
    second = begin(db, "key-4", "close", fp)
    db.close()

    assert first is not None
    assert second is None  # the DB's unique constraint is what blocks the race


# --- API-level idempotency on /api/close ------------------------------------

def test_close_replays_cached_response_for_same_idempotency_key(client, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.api.routes.run_company_close_task.delay",
        lambda company_id, workflow_run_id=None: calls.append((company_id, workflow_run_id)),
    )

    company_id = _first_company_id()
    headers = {"Idempotency-Key": "retry-key-1"}

    first = client.post(f"/api/close/{company_id}", headers=headers)
    second = client.post(f"/api/close/{company_id}", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json() == second.json()
    # The underlying mutation (enqueueing the close task) only happened once.
    assert len(calls) == 1


def test_close_rejects_same_key_with_different_company(client, monkeypatch):
    monkeypatch.setattr(
        "app.api.routes.run_company_close_task.delay",
        lambda company_id, workflow_run_id=None: None,
    )

    companies = client.get("/api/companies").json()
    headers = {"Idempotency-Key": "shared-key"}

    first = client.post(f"/api/close/{companies[0]['id']}", headers=headers)
    second = client.post(f"/api/close/{companies[1]['id']}", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"


def test_close_in_flight_idempotency_key_returns_409(client, monkeypatch):
    """A second request with the same key while the first is still
    'processing' (reservation made, response not yet recorded) must not
    re-trigger the mutation."""
    monkeypatch.setattr(
        "app.api.routes.run_company_close_task.delay",
        lambda company_id, workflow_run_id=None: None,
    )

    company_id = _first_company_id()

    db = SessionLocal()
    db.add(IdempotencyKey(
        key="in-flight-key", endpoint="close",
        request_fingerprint=fingerprint({"company_id": company_id}), status="processing",
    ))
    db.commit()
    db.close()

    response = client.post(f"/api/close/{company_id}", headers={"Idempotency-Key": "in-flight-key"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "IDEMPOTENCY_REQUEST_IN_PROGRESS"


def test_close_without_idempotency_key_still_works(client, monkeypatch):
    """The header is optional — omitting it just means no dedup, not an error."""
    monkeypatch.setattr(
        "app.api.routes.run_company_close_task.delay",
        lambda company_id, workflow_run_id=None: None,
    )

    company_id = _first_company_id()
    response = client.post(f"/api/close/{company_id}")

    assert response.status_code == 200
    assert response.json()["workflow_run_id"] is not None
