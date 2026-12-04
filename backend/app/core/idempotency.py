"""Idempotency-key dedup mechanism for mutating financial endpoints.

A client retrying a request (timeout, dropped connection, at-least-once
delivery from an upstream system) must not cause the underlying financial
mutation to apply twice. Callers supply an ``Idempotency-Key`` header (or,
for webhooks, the upstream event id doubles as one); this module persists a
row per (key, endpoint) in ``IdempotencyKey`` — the DB's unique constraint on
that pair is the actual dedup guarantee under concurrent retries, not just
the application-level check.

Usage, from a route:

    fp = fingerprint({"company_id": company_id})
    status, cached = get_cached_response(db, key, "close", fp)
    if status == "completed":
        return cached["body"]          # replay, mutation not re-run
    if status == "processing":
        raise IdempotencyRequestInProgressError(key)
    begin(db, key, "close", fp)
    ... perform the mutation ...
    complete(db, key, "close", 200, body)
"""
import hashlib
import json
import logging
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models.domain import IdempotencyKey

logger = logging.getLogger(__name__)


class IdempotencyConflict(Exception):
    """The same Idempotency-Key was reused for a request with a different
    body than the one it was first used for."""


def fingerprint(payload: Dict[str, Any]) -> str:
    """Stable hash of a request's semantically-relevant fields, used to
    detect a key being reused for a *different* request."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def get_cached_response(
    db: Session, key: str, endpoint: str, request_fingerprint: str
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Returns (None, None) if this is a new key, ("processing", None) if a
    request with this key is still in flight, or ("completed", {status_code,
    body}) if it already ran to completion."""
    record = db.query(IdempotencyKey).filter(
        IdempotencyKey.key == key, IdempotencyKey.endpoint == endpoint
    ).first()
    if record is None:
        return None, None

    if record.request_fingerprint != request_fingerprint:
        raise IdempotencyConflict(
            f"Idempotency-Key '{key}' was already used on '{endpoint}' with a different request body."
        )

    if record.status == "processing":
        return "processing", None

    return "completed", {
        "status_code": record.status_code,
        "body": json.loads(record.response_body) if record.response_body else None,
    }


def begin(db: Session, key: str, endpoint: str, request_fingerprint: str) -> Optional[IdempotencyKey]:
    """Reserve a (key, endpoint) pair. Returns None (instead of raising) if a
    concurrent request already reserved it first — the DB's unique
    constraint, not this check, is what actually prevents a double-apply
    under a race; the caller should treat None the same as the
    ``get_cached_response`` "processing" case."""
    record = IdempotencyKey(key=key, endpoint=endpoint, request_fingerprint=request_fingerprint, status="processing")
    db.add(record)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("idempotency_key_race_lost", extra={"key": key, "endpoint": endpoint})
        return None
    return record


def complete(db: Session, key: str, endpoint: str, status_code: int, body: Dict[str, Any]) -> None:
    record = db.query(IdempotencyKey).filter(
        IdempotencyKey.key == key, IdempotencyKey.endpoint == endpoint
    ).first()
    if record is None:
        return
    record.status = "completed"
    record.status_code = status_code
    record.response_body = json.dumps(body, default=str)
    record.completed_at = datetime.utcnow()
    db.commit()
