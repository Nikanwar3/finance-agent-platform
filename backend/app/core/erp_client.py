"""Enterprise system (ERP/Salesforce-style) vendor-master-data connector.

Authenticates via OAuth 2.0 client-credentials (``authlib``'s
``OAuth2Session``) against a configurable enterprise REST API and fetches
vendor master records consumed by the close workflow's
``VendorMasterDataAgent`` (see ``app/agents/agent_workflows.py``) for
intercompany cross-checking.

Follows the same two-tier pattern already used for the FX-rate client
(``core/market_data_client.py``) and S3 archival (``core/aws_client.py``):

* Not configured at all (no client_id/secret/token_url/base_url — the
  default local/CI setup) -> ``get_vendor_master_data`` returns ``None``, a
  no-op, same as ``aws_client.upload_close_report`` with no bucket
  configured.
* Configured but genuinely failing (bad credentials, an unreachable token or
  data endpoint, a malformed response) -> raises ``ERPDataError``. Unlike
  the FX client there is no static fallback table for vendor master data, so
  this is treated as a hard failure the caller is expected to let propagate
  up through ``VendorMasterDataAgent`` -> ``OrchestratorAgent`` -> the Celery
  task, into the *existing* retry/dead-letter handling in
  ``app/workers/tasks.py`` — exactly the "genuine external-call failure"
  case already documented on ``FXRateAgent``. No new retry/backoff logic is
  invented here.
"""
import logging
import time
from typing import List, Optional

import requests
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.requests_client import OAuth2Session

from .config import settings

logger = logging.getLogger(__name__)


class ERPDataError(Exception):
    """Raised only when the ERP connector is configured but a token or data
    request genuinely fails (bad credentials, unreachable endpoint,
    malformed payload). Never raised when the integration is simply
    unconfigured — see ``get_vendor_master_data``."""


# Process-local token cache: {"access_token": ..., "expires_at": epoch_seconds}.
# One enterprise system per deployment, so a single shared cache slot is
# enough — mirrors how aws_client's module-level ``s3_client`` is one shared
# connection rather than per-request/per-company state.
_token_cache: dict = {}


def _is_configured() -> bool:
    return bool(
        settings.ERP_CLIENT_ID
        and settings.ERP_CLIENT_SECRET
        and settings.ERP_TOKEN_URL
        and settings.ERP_API_BASE_URL
    )


def _build_session() -> OAuth2Session:
    return OAuth2Session(client_id=settings.ERP_CLIENT_ID, client_secret=settings.ERP_CLIENT_SECRET)


def _fetch_new_token(session: OAuth2Session) -> dict:
    try:
        token = session.fetch_token(
            url=settings.ERP_TOKEN_URL,
            grant_type="client_credentials",
            timeout=settings.ERP_API_TIMEOUT_SECONDS,
        )
    except OAuthError as exc:
        logger.warning("erp_oauth_token_rejected", exc_info=True)
        raise ERPDataError(f"ERP OAuth token request was rejected: {exc}") from exc
    except requests.RequestException as exc:
        logger.warning("erp_oauth_token_unreachable", exc_info=True)
        raise ERPDataError(f"ERP token endpoint unreachable: {exc}") from exc

    expires_in = token.get("expires_in", 3600)
    _token_cache["access_token"] = token["access_token"]
    _token_cache["expires_at"] = time.time() + expires_in
    logger.info("erp_oauth_token_acquired", extra={"expires_in": expires_in})
    return token


def _get_access_token(session: OAuth2Session, force_refresh: bool = False) -> str:
    """Return a cached access token if it hasn't expired yet, otherwise
    acquire (or refresh) one. A 5-second leeway avoids handing out a token
    that would expire mid-flight."""
    if not force_refresh:
        cached_token = _token_cache.get("access_token")
        expires_at = _token_cache.get("expires_at", 0)
        if cached_token and expires_at > time.time() + 5:
            return cached_token

    token = _fetch_new_token(session)
    return token["access_token"]


def _get_vendors(url: str, access_token: str) -> requests.Response:
    try:
        return requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=settings.ERP_API_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning("erp_vendor_endpoint_unreachable", exc_info=True)
        raise ERPDataError(f"ERP vendor-data endpoint unreachable: {exc}") from exc


def get_vendor_master_data() -> Optional[List[dict]]:
    """Fetch vendor master records (vendor_id, name, status, payment_terms,
    gl_account) from the enterprise system.

    Returns ``None`` if the integration isn't configured at all (the default
    local/CI setup) — callers treat that as a skip, not a failure, the same
    way ``aws_client.upload_close_report`` no-ops with no bucket configured.

    Raises ``ERPDataError`` for a genuine failure once configured (bad
    credentials, an unreachable token/data endpoint, or a malformed
    response). This is intentionally *not* caught here — see the module
    docstring for why it's meant to propagate into the existing Celery
    retry/dead-letter handling instead.
    """
    if not _is_configured():
        logger.info("erp_integration_disabled", extra={"reason": "ERP OAuth credentials not configured"})
        return None

    session = _build_session()
    access_token = _get_access_token(session)

    url = f"{settings.ERP_API_BASE_URL.rstrip('/')}/vendors"
    response = _get_vendors(url, access_token)

    if response.status_code == 401:
        # The token may have been revoked/expired server-side ahead of our
        # own cached expiry — refresh once and retry before giving up.
        access_token = _get_access_token(session, force_refresh=True)
        response = _get_vendors(url, access_token)

    try:
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("erp_vendor_fetch_failed", exc_info=True)
        raise ERPDataError(f"ERP vendor-data fetch failed: {exc}") from exc

    vendors = payload.get("vendors")
    if not isinstance(vendors, list):
        raise ERPDataError("ERP vendor-data response malformed (expected a 'vendors' list)")
    return vendors
