"""app.core.market_data_client — the external FX-rate REST integration.
The real provider (open.er-api.com) is a free, keyless API that's genuinely
callable (see README), but tests mock ``requests.get`` so the suite never
depends on outbound network access, matching the existing pattern of
stubbing external services (Redis, S3) in this test suite."""
import pytest
import requests

from app.core.market_data_client import ExchangeRateError, get_exchange_rate


class _FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


def test_live_quote_used_when_api_responds(monkeypatch):
    def fake_get(url, timeout):
        assert "USD" in url
        return _FakeResponse({"rates": {"EUR": 0.91, "GBP": 0.78}})

    monkeypatch.setattr("app.core.market_data_client.requests.get", fake_get)

    result = get_exchange_rate("usd", "eur")

    assert result["base"] == "USD"
    assert result["quote"] == "EUR"
    assert result["rate"] == 0.91
    assert result["source"] == "live"
    assert "fetched_at" in result


def test_falls_back_to_static_table_on_network_failure(monkeypatch):
    def fake_get(url, timeout):
        raise requests.exceptions.ConnectTimeout("simulated network outage")

    monkeypatch.setattr("app.core.market_data_client.requests.get", fake_get)

    result = get_exchange_rate("USD", "EUR")

    assert result["source"] == "fallback"
    assert result["rate"] > 0


def test_falls_back_on_malformed_response(monkeypatch):
    def fake_get(url, timeout):
        return _FakeResponse({"unexpected": "shape"})

    monkeypatch.setattr("app.core.market_data_client.requests.get", fake_get)

    result = get_exchange_rate("USD", "GBP")

    assert result["source"] == "fallback"


def test_falls_back_on_http_error_status(monkeypatch):
    def fake_get(url, timeout):
        return _FakeResponse({}, status_code=503)

    monkeypatch.setattr("app.core.market_data_client.requests.get", fake_get)

    result = get_exchange_rate("USD", "JPY")

    assert result["source"] == "fallback"


def test_unknown_currency_with_no_fallback_raises(monkeypatch):
    def fake_get(url, timeout):
        raise requests.exceptions.ConnectTimeout("simulated network outage")

    monkeypatch.setattr("app.core.market_data_client.requests.get", fake_get)

    with pytest.raises(ExchangeRateError):
        get_exchange_rate("USD", "ZZZ")


def test_fx_rate_endpoint_returns_quote(client, monkeypatch):
    def fake_get(url, timeout):
        return _FakeResponse({"rates": {"EUR": 0.9}})

    monkeypatch.setattr("app.core.market_data_client.requests.get", fake_get)

    response = client.get("/api/fx-rates/USD/EUR")

    assert response.status_code == 200
    body = response.json()
    assert body["base"] == "USD"
    assert body["quote"] == "EUR"
    assert body["rate"] == 0.9


def test_fx_rate_endpoint_unknown_currency_returns_422(client, monkeypatch):
    def fake_get(url, timeout):
        raise requests.exceptions.ConnectTimeout("simulated network outage")

    monkeypatch.setattr("app.core.market_data_client.requests.get", fake_get)

    response = client.get("/api/fx-rates/USD/ZZZ")

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "UNKNOWN_CURRENCY"
