from sqlalchemy import Column, Integer, String, Float, DateTime, ForeignKey, Boolean, Text, UniqueConstraint
from sqlalchemy.orm import declarative_base, relationship
from datetime import datetime

Base = declarative_base()

class Company(Base):
    __tablename__ = "companies"
    id = Column(String, primary_key=True, index=True)
    name = Column(String)
    industry = Column(String)
    revenue_annual = Column(Float)
    employees = Column(Integer)
    status = Column(String, default="pending")  # pending, in_progress, completed, error
    progress = Column(Integer, default=0)

class Issue(Base):
    __tablename__ = "issues"
    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(String, ForeignKey("companies.id"))
    category = Column(String)  # variance, accrual, intercompany, etc.
    description = Column(String)
    severity = Column(String)  # high, medium, low
    status = Column(String, default="open")  # open, addressed, ignored
    created_at = Column(DateTime, default=datetime.utcnow)

    company = relationship("Company")

class Metric(Base):
    __tablename__ = "metrics"
    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(String, ForeignKey("companies.id"))
    name = Column(String) # Revenue, EBITDA, Cash
    value = Column(Float)
    period = Column(String)

    company = relationship("Company")

class ActionLog(Base):
    __tablename__ = "action_logs"
    id = Column(Integer, primary_key=True, index=True)
    agent_name = Column(String)
    company_id = Column(String, ForeignKey("companies.id"), nullable=True)
    action = Column(String)
    details = Column(String)
    timestamp = Column(DateTime, default=datetime.utcnow)

    company = relationship("Company")


class WorkflowRun(Base):
    """One execution attempt of a background workflow (a month-end close, a
    webhook-triggered reconciliation, ...). Separate from ``ActionLog``
    (which records individual agent steps within a run): this is the
    run-level state machine — pending -> running -> (retrying ->)*
    succeeded|failed — plus enough to resume a failed run from where it left
    off (``current_step``) and to measure wall-clock duration."""

    __tablename__ = "workflow_runs"
    id = Column(Integer, primary_key=True, index=True)
    workflow_type = Column(String, nullable=False)  # e.g. "month_end_close", "webhook_reconciliation"
    company_id = Column(String, ForeignKey("companies.id"), nullable=True)
    status = Column(String, default="pending")  # pending, running, retrying, succeeded, failed
    current_step = Column(String, nullable=True)  # last completed DAG level index, for resume-on-retry
    attempt = Column(Integer, default=1)
    error = Column(Text, nullable=True)
    trigger = Column(String, default="api")  # api, webhook, schedule
    celery_task_id = Column(String, nullable=True)
    started_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)
    duration_ms = Column(Float, nullable=True)

    company = relationship("Company")


class AuditLog(Base):
    """Append-only trail of every financial mutation and every agent action.
    Application code only ever inserts rows here (see
    ``app.core.audit.record_audit``) — nothing updates or deletes a row once
    written."""

    __tablename__ = "audit_logs"
    id = Column(Integer, primary_key=True, index=True)
    actor = Column(String, nullable=False)  # agent name, "api", "webhook:<event_type>", ...
    action = Column(String, nullable=False)  # e.g. "close.started", "transaction.settled"
    entity_type = Column(String, nullable=True)  # "company", "workflow_run", "financial_transaction", ...
    entity_id = Column(String, nullable=True)
    company_id = Column(String, ForeignKey("companies.id"), nullable=True)
    details = Column(Text, nullable=True)  # JSON-encoded context
    request_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    company = relationship("Company")


class IdempotencyKey(Base):
    """Dedup table backing the ``Idempotency-Key`` header on mutating
    financial endpoints. The first request for a given key on a given
    endpoint "wins" and its response is cached; a retried request with the
    same key+endpoint gets that cached response back instead of re-running
    the mutation; the same key reused with a *different* request body is
    rejected as a conflict rather than silently returning a mismatched
    cached response."""

    __tablename__ = "idempotency_keys"
    id = Column(Integer, primary_key=True, index=True)
    key = Column(String, nullable=False, index=True)
    endpoint = Column(String, nullable=False)
    request_fingerprint = Column(String, nullable=False)
    status = Column(String, default="processing")  # processing, completed
    status_code = Column(Integer, nullable=True)
    response_body = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    completed_at = Column(DateTime, nullable=True)

    __table_args__ = (UniqueConstraint("key", "endpoint", name="uq_idempotency_key_endpoint"),)


class FinancialTransaction(Base):
    """A financial event booked from an inbound webhook (payment settled,
    transaction reconciled, ...). ``external_id`` is the upstream provider's
    event id and is the dedup key that makes replays of the same webhook
    delivery a no-op."""

    __tablename__ = "financial_transactions"
    id = Column(Integer, primary_key=True, index=True)
    external_id = Column(String, nullable=False, unique=True, index=True)
    company_id = Column(String, ForeignKey("companies.id"), nullable=True)
    event_type = Column(String, nullable=False)  # payment_settled, transaction_reconciled
    amount = Column(Float, nullable=True)
    currency = Column(String, nullable=True)
    status = Column(String, default="received")  # received, processed, failed
    raw_payload = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    company = relationship("Company")


class DeadLetterTask(Base):
    """A Celery task that exhausted its bounded retry budget. Kept here
    (rather than only in RabbitMQ's dead-letter queue) so it can be listed
    and requeued through a normal DB-backed API without needing a broker
    management connection."""

    __tablename__ = "dead_letter_tasks"
    id = Column(Integer, primary_key=True, index=True)
    task_name = Column(String, nullable=False)
    task_args = Column(Text, nullable=True)  # JSON-encoded list
    task_kwargs = Column(Text, nullable=True)  # JSON-encoded dict
    original_task_id = Column(String, nullable=True)
    error = Column(Text, nullable=True)
    attempts = Column(Integer, default=0)
    status = Column(String, default="dead")  # dead, requeued
    created_at = Column(DateTime, default=datetime.utcnow)
    requeued_at = Column(DateTime, nullable=True)
