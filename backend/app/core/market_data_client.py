"""Foreign-exchange reference-rate client.

Talks to open.er-api.com — a free, keyless REST endpoint
(``GET {FX_API_BASE_URL}/{base_currency}``) — over plain HTTP with a bounded
timeout, so it's a genuinely callable external integration rather than a
stub. Network failures, timeouts, and malformed responses are all handled at
this boundary and degrade to a small static fallback table rather than
propagating as an unhandled error — the same "degrade gracefully, don't take
down local dev / CI" pattern already used for Redis (``MockRedis``) and S3
(``aws_client.upload_close_report``) elsewhere in this codebase.
"""
import logging
from datetime import datetime, timezone
from typing import Optional

import requests

from .config import settings

logger = logging.getLogger(__name__)

# Last-resort static rates (USD base), used only when the live API can't be
# reached at all (no outbound network, provider outage) or returns something
# we don't recognize. Every quote derived from this table is tagged
# ``"source": "fallback"`` so callers can tell a live quote from a degraded
# one instead of silently treating them the same.
_FALLBACK_RATES_USD = {
    "USD": 1.0,
    "EUR": 0.92,
    "GBP": 0.79,
    "JPY": 149.50,
    "INR": 83.30,
    "CAD": 1.36,
    "AUD": 1.52,
    "CNY": 7.24,
    "CHF": 0.88,
}


class ExchangeRateError(Exception):
    """Raised only when neither a live quote nor a fallback rate exists for
    the requested currency pair (an unknown currency code) — network/HTTP
    failures never raise; they fall back instead, see ``get_exchange_rate``."""


def _fetch_live_rates(base_currency: str) -> Optional[dict]:
    url = f"{settings.FX_API_BASE_URL.rstrip('/')}/{base_currency}"
    try:
        response = requests.get(url, timeout=settings.FX_API_TIMEOUT_SECONDS)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        logger.warning("fx_api_unreachable", exc_info=True, extra={"base_currency": base_currency})
        return None

    rates = payload.get("rates")
    if not isinstance(rates, dict) or not rates:
        logger.warning("fx_api_malformed_response", extra={"base_currency": base_currency})
        return None
    return rates


def get_exchange_rate(base_currency: str, quote_currency: str) -> dict:
    """Return the ``quote_currency`` price of one unit of ``base_currency``.

    Never raises for a network/provider failure — degrades to the static
    fallback table (``"source": "fallback"``) so a third-party outage never
    hard-fails the workflow step that depends on this. Only raises
    ``ExchangeRateError`` for a currency code this process has no data for
    at all, live or fallback.
    """
    base = base_currency.upper()
    quote = quote_currency.upper()

    rates = _fetch_live_rates(base)
    if rates is not None and quote in rates:
        return {
            "base": base,
            "quote": quote,
            "rate": float(rates[quote]),
            "source": "live",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
        }

    if base not in _FALLBACK_RATES_USD or quote not in _FALLBACK_RATES_USD:
        raise ExchangeRateError(
            f"No exchange rate available for {base}->{quote} "
            "(live API unreachable and no fallback rate for this currency)"
        )

    rate = _FALLBACK_RATES_USD[quote] / _FALLBACK_RATES_USD[base]
    logger.info("fx_rate_fallback_used", extra={"base": base, "quote": quote})
    return {
        "base": base,
        "quote": quote,
        "rate": round(rate, 6),
        "source": "fallback",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
