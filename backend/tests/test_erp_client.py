"""app.core.erp_client — the OAuth 2.0 (client-credentials) enterprise
ERP/vendor-master-data integration.

A standalone mock OAuth2 token endpoint + mock vendor-data endpoint are
stood up with ``responses`` (a requests-mocking library, already used
transitively by this project's HTTP stack) so the connector's real HTTP +
OAuth flow is genuinely exercised — token request body/grant_type, bearer
auth header on the data call, expiry-driven refresh — rather than just
monkeypatching the Python function boundary, matching the existing pattern
of stubbing external services (Redis, S3, the FX API) at the network
boundary in this test suite.
"""
import time

import pytest
import responses

from app.core.erp_client import ERPDataError, get_vendor_master_data

TOKEN_URL = "https://erp.example.com/oauth/token"
API_BASE_URL = "https://erp.example.com/api/v1"
VENDORS_URL = f"{API_BASE_URL}/vendors"


def _configure_erp(monkeypatch, timeout=5.0):
    monkeypatch.setattr("app.core.erp_client.settings.ERP_CLIENT_ID", "test-client-id")
    monkeypatch.setattr("app.core.erp_client.settings.ERP_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr("app.core.erp_client.settings.ERP_TOKEN_URL", TOKEN_URL)
    monkeypatch.setattr("app.core.erp_client.settings.ERP_API_BASE_URL", API_BASE_URL)
    monkeypatch.setattr("app.core.erp_client.settings.ERP_API_TIMEOUT_SECONDS", timeout)


@pytest.fixture(autouse=True)
def _reset_token_cache():
    """The module-level token cache is process-local shared state (one
    enterprise system per deployment) — reset it around every test so one
    test's acquired/expired token can't leak into the next."""
    import app.core.erp_client as erp_client
    erp_client._token_cache.clear()
    yield
    erp_client._token_cache.clear()


def _mock_token_endpoint(expires_in=3600, access_token="mock-access-token"):
    responses.add(
        responses.POST,
        TOKEN_URL,
        json={"access_token": access_token, "token_type": "Bearer", "expires_in": expires_in},
        status=200,
    )


def _mock_vendors_endpoint(vendors=None, status=200):
    vendors = vendors if vendors is not None else [
        {"vendor_id": "V-1001", "name": "Acme Supplies Ltd", "status": "active", "payment_terms": "NET30", "gl_account": "2000-AP"},
        {"vendor_id": "V-1002", "name": "Globex Logistics", "status": "active", "payment_terms": "NET45", "gl_account": "2000-AP"},
    ]
    responses.add(responses.GET, VENDORS_URL, json={"vendors": vendors}, status=status)


# --- Not configured: graceful no-op, mirrors aws_client's bucket fallback --

def test_returns_none_when_erp_integration_not_configured(monkeypatch):
    monkeypatch.setattr("app.core.erp_client.settings.ERP_CLIENT_ID", "")
    monkeypatch.setattr("app.core.erp_client.settings.ERP_CLIENT_SECRET", "")
    monkeypatch.setattr("app.core.erp_client.settings.ERP_TOKEN_URL", "")
    monkeypatch.setattr("app.core.erp_client.settings.ERP_API_BASE_URL", "")

    assert get_vendor_master_data() is None


# --- Token acquisition + a successful data fetch ---------------------------

@responses.activate
def test_token_acquired_and_vendor_data_fetched(monkeypatch):
    _configure_erp(monkeypatch)
    _mock_token_endpoint()
    _mock_vendors_endpoint()

    vendors = get_vendor_master_data()

    assert len(vendors) == 2
    assert vendors[0]["vendor_id"] == "V-1001"

    token_calls = [c for c in responses.calls if c.request.url == TOKEN_URL]
    data_calls = [c for c in responses.calls if c.request.url == VENDORS_URL]
    assert len(token_calls) == 1
    assert len(data_calls) == 1
    # The data call must carry the bearer token the token endpoint issued.
    assert data_calls[0].request.headers["Authorization"] == "Bearer mock-access-token"
    # client-credentials grant was actually requested.
    body = token_calls[0].request.body
    body = body.decode() if isinstance(body, bytes) else body
    assert "grant_type=client_credentials" in body


@responses.activate
def test_access_token_is_cached_across_calls(monkeypatch):
    """A second fetch within the token's lifetime must reuse the cached
    token rather than re-authenticating — one token request, two data
    requests."""
    _configure_erp(monkeypatch)
    _mock_token_endpoint(expires_in=3600)
    _mock_vendors_endpoint()
    _mock_vendors_endpoint()

    get_vendor_master_data()
    get_vendor_master_data()

    token_calls = [c for c in responses.calls if c.request.url == TOKEN_URL]
    data_calls = [c for c in responses.calls if c.request.url == VENDORS_URL]
    assert len(token_calls) == 1
    assert len(data_calls) == 2


# --- Token refresh / expiry -------------------------------------------------

@responses.activate
def test_expired_token_is_refreshed_before_next_fetch(monkeypatch):
    """An already-expired cached token must trigger a fresh token request
    on the next call instead of being reused."""
    _configure_erp(monkeypatch)
    _mock_token_endpoint(expires_in=3600, access_token="first-token")
    _mock_vendors_endpoint()
    get_vendor_master_data()

    # Simulate time passing well past expiry.
    import app.core.erp_client as erp_client
    erp_client._token_cache["expires_at"] = time.time() - 1

    _mock_token_endpoint(expires_in=3600, access_token="second-token")
    _mock_vendors_endpoint()
    get_vendor_master_data()

    token_calls = [c for c in responses.calls if c.request.url == TOKEN_URL]
    data_calls = [c for c in responses.calls if c.request.url == VENDORS_URL]
    assert len(token_calls) == 2
    assert data_calls[1].request.headers["Authorization"] == "Bearer second-token"


@responses.activate
def test_401_on_data_call_forces_one_token_refresh_and_retry(monkeypatch):
    """The enterprise system can invalidate a token server-side before our
    own cached expiry elapses — a 401 on the data call should trigger one
    refresh + retry, not an immediate hard failure."""
    _configure_erp(monkeypatch)
    _mock_token_endpoint(expires_in=3600, access_token="stale-token")
    responses.add(responses.GET, VENDORS_URL, status=401)
    _mock_token_endpoint(expires_in=3600, access_token="fresh-token")
    _mock_vendors_endpoint()

    vendors = get_vendor_master_data()

    assert len(vendors) == 2
    token_calls = [c for c in responses.calls if c.request.url == TOKEN_URL]
    assert len(token_calls) == 2


# --- Failure / retry path ---------------------------------------------------

@responses.activate
def test_token_endpoint_rejection_raises_erp_data_error(monkeypatch):
    """Bad credentials -> OAuth2Error from authlib -> wrapped as the
    connector's own ERPDataError, the same "genuine failure" tier
    market_data_client.ExchangeRateError documents — not silently
    swallowed."""
    _configure_erp(monkeypatch)
    responses.add(
        responses.POST, TOKEN_URL,
        json={"error": "invalid_client", "error_description": "client authentication failed"},
        status=401,
    )

    with pytest.raises(ERPDataError):
        get_vendor_master_data()


@responses.activate
def test_vendor_endpoint_failure_raises_erp_data_error(monkeypatch):
    _configure_erp(monkeypatch)
    _mock_token_endpoint()
    # A retried-refresh path only triggers on a 401 (see the 401 test above);
    # a 500 should surface as ERPDataError after a single data call.
    responses.add(responses.GET, VENDORS_URL, status=500)

    with pytest.raises(ERPDataError):
        get_vendor_master_data()


@responses.activate
def test_malformed_vendor_response_raises_erp_data_error(monkeypatch):
    _configure_erp(monkeypatch)
    _mock_token_endpoint()
    responses.add(responses.GET, VENDORS_URL, json={"unexpected": "shape"}, status=200)

    with pytest.raises(ERPDataError):
        get_vendor_master_data()


def test_erp_failure_is_recovered_by_the_existing_celery_retry_path(monkeypatch, eager_celery):
    """The connector itself never retries (see module docstring) — a
    genuine failure is meant to propagate through
    VendorMasterDataAgent -> OrchestratorAgent -> the Celery close task and
    be handled by the *existing* retry/backoff/dead-letter machinery in
    app/workers/tasks.py (_classify_failure/_backoff_seconds), exactly like
    the FX-rate-agent failure-recovery scenario in
    tests/test_workflow_status.py. No new error handling is invented here —
    this just proves the wiring reuses what's already there."""
    import app.workers.tasks as tasks
    from app.agents.agent_workflows import VendorMasterDataAgent
    from app.models.database import SessionLocal
    from app.models.domain import Company, WorkflowRun

    company_id = "acme_corp"
    db = SessionLocal()
    db.add(Company(id=company_id, name="Acme Corp", industry="Tech", revenue_annual=1_000_000, employees=50))
    run = WorkflowRun(workflow_type="month_end_close", company_id=company_id, status="pending", trigger="api")
    db.add(run)
    db.commit()
    db.refresh(run)
    run_id = run.id
    db.close()

    call_count = {"n": 0}
    real_run = VendorMasterDataAgent.run

    def flaky_run(self, company_id, db):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise ERPDataError("simulated ERP outage")
        return real_run(self, company_id, db)

    monkeypatch.setattr(VendorMasterDataAgent, "run", flaky_run)

    result = tasks.run_company_close_task.apply(args=[company_id], kwargs={"workflow_run_id": run_id})

    assert result.successful()
    assert result.result["success"] is True
    assert call_count["n"] == 2  # failed once, succeeded on the Celery-level retry

    db = SessionLocal()
    refreshed = db.query(WorkflowRun).filter(WorkflowRun.id == run_id).first()
    db.close()
    assert refreshed.status == "succeeded"
    assert refreshed.attempt == 2
