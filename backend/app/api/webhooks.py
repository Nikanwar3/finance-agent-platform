"""Inbound webhook ingestion — "payment settled" / "transaction reconciled"
style events from an external financial system.

Every event is:
  1. Signature-verified (HMAC-SHA256 over the raw request body).
  2. Deduplicated via the idempotency mechanism (``app.core.idempotency``) —
     keyed on an explicit ``Idempotency-Key`` header if the sender provides
     one, otherwise on the event's own ``event_id`` (most webhook providers
     guarantee that's stable across redelivery of the same event).
  3. Audited (``app.core.audit``).
  4. Dispatched onto the Celery/RabbitMQ queue for asynchronous processing
     by the existing agent pipeline (``app.workers.tasks``) — never run
     inline on the request thread.
"""
import hashlib
import hmac
import json
import logging

from fastapi import APIRouter, Depends, Header, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from ..core.audit import record_audit
from ..core.config import settings
from ..core.exceptions import (
    IdempotencyKeyConflictError,
    IdempotencyRequestInProgressError,
    WebhookPayloadInvalidError,
    WebhookSignatureInvalidError,
)
from ..core.idempotency import IdempotencyConflict, begin, complete, fingerprint, get_cached_response
from ..core.logging_config import request_id_ctx_var
from ..core.rate_limit import limiter
from ..models.database import get_db
from ..schemas.domain import WebhookAckResponse, WebhookEventIn
from ..workers.tasks import process_webhook_event_task

logger = logging.getLogger(__name__)
router = APIRouter()

SIGNATURE_HEADER = "X-Signature-256"
IDEMPOTENCY_HEADER = "Idempotency-Key"
WEBHOOK_ENDPOINT = "webhooks.financial-events"


def verify_signature(raw_body: bytes, signature: str | None) -> bool:
    """HMAC-SHA256 over the raw body, using ``settings.WEBHOOK_SECRET``.
    Accepts both a bare hex digest and GitHub/Stripe-style ``sha256=<hex>``.
    With no secret configured (local dev default), signature checking is
    skipped — production deployments must set ``WEBHOOK_SECRET``."""
    if not settings.WEBHOOK_SECRET:
        logger.warning("webhook_secret_not_configured")
        return True
    if not signature:
        return False

    expected = hmac.new(settings.WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    provided = signature.split("=", 1)[-1] if "=" in signature else signature
    return hmac.compare_digest(expected, provided)


@router.post("/webhooks/financial-events", response_model=WebhookAckResponse, status_code=202)
@limiter.limit(settings.RATE_LIMIT_CLOSE)
async def receive_financial_event(
    request: Request,
    db: Session = Depends(get_db),
    x_signature_256: str | None = Header(default=None, alias=SIGNATURE_HEADER),
    idempotency_key: str | None = Header(default=None, alias=IDEMPOTENCY_HEADER),
):
    raw_body = await request.body()

    if not verify_signature(raw_body, x_signature_256):
        logger.warning("webhook_signature_invalid")
        raise WebhookSignatureInvalidError()

    try:
        event = WebhookEventIn.model_validate_json(raw_body)
    except ValidationError as exc:
        raise WebhookPayloadInvalidError(f"Malformed webhook payload: {exc}")

    key = idempotency_key or f"event:{event.event_id}"
    fp = fingerprint(event.model_dump(mode="json"))

    try:
        cached_status, cached = get_cached_response(db, key, WEBHOOK_ENDPOINT, fp)
    except IdempotencyConflict as exc:
        raise IdempotencyKeyConflictError(str(exc))

    if cached_status == "completed":
        record_audit(
            db, actor="api", action="webhook.replayed", entity_type="financial_event",
            entity_id=event.event_id, company_id=event.company_id, request_id=request_id_ctx_var.get(),
        )
        return cached["body"]

    if cached_status == "processing":
        raise IdempotencyRequestInProgressError(key)

    reservation = begin(db, key, WEBHOOK_ENDPOINT, fp)
    if reservation is None:
        raise IdempotencyRequestInProgressError(key)

    record_audit(
        db, actor=f"webhook:{event.event_type}", action="webhook.received",
        entity_type="financial_event", entity_id=event.event_id, company_id=event.company_id,
        details=event.model_dump(mode="json"), request_id=request_id_ctx_var.get(),
    )

    task = process_webhook_event_task.delay(event.model_dump(mode="json"))
    task_id = getattr(task, "id", None)

    body = {"message": "Event accepted", "event_id": event.event_id, "task_id": task_id, "workflow_run_id": None}
    complete(db, key, WEBHOOK_ENDPOINT, 202, body)
    return body
