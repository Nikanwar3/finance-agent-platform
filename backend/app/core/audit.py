"""Append-only audit trail for financial mutations and agent actions.

``record_audit`` is the only write path onto ``AuditLog`` — application code
never updates or deletes a row once written. Every financial mutation (a
close requested, a webhook event booked, a dead-letter task requeued, an
idempotent replay served) and every agent action (via
``agents.agent_workflows.log_agent_action``) goes through here, so
``GET /api/audit-logs`` gives one queryable "who/what/when" trail across
both.
"""
import json
import logging
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from ..models.domain import AuditLog

logger = logging.getLogger(__name__)


def record_audit(
    db: Session,
    actor: str,
    action: str,
    *,
    entity_type: Optional[str] = None,
    entity_id: Optional[Any] = None,
    company_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
    request_id: Optional[str] = None,
) -> AuditLog:
    entry = AuditLog(
        actor=actor,
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        company_id=company_id,
        details=json.dumps(details, default=str) if details is not None else None,
        request_id=request_id,
    )
    db.add(entry)
    db.commit()
    return entry
