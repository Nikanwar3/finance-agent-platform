from pydantic import BaseModel, ConfigDict, Field
from typing import Any, Dict, List, Optional
from datetime import datetime

class CompanyBase(BaseModel):
    id: str
    name: str
    industry: str
    revenue_annual: float
    employees: int
    status: str
    progress: int

class CompanyCreate(CompanyBase):
    pass

class CompanyResponse(CompanyBase):
    class Config:
        orm_mode = True

class IssueBase(BaseModel):
    category: str
    description: str
    severity: str
    status: str

class IssueResponse(IssueBase):
    id: int
    company_id: str
    created_at: datetime
    class Config:
        orm_mode = True

class MetricResponse(BaseModel):
    id: int
    company_id: str
    name: str
    value: float
    period: str
    class Config:
        orm_mode = True

class ActionLogResponse(BaseModel):
    id: int
    agent_name: str
    company_id: Optional[str]
    action: str
    details: str
    timestamp: datetime
    class Config:
        orm_mode = True


class WorkflowRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    workflow_type: str
    company_id: Optional[str]
    status: str
    current_step: Optional[str]
    attempt: int
    error: Optional[str]
    trigger: str
    celery_task_id: Optional[str]
    started_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime]
    duration_ms: Optional[float]


class AuditLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    actor: str
    action: str
    entity_type: Optional[str]
    entity_id: Optional[str]
    company_id: Optional[str]
    details: Optional[str]
    request_id: Optional[str]
    created_at: datetime


class DeadLetterTaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    task_name: str
    task_args: Optional[str]
    task_kwargs: Optional[str]
    original_task_id: Optional[str]
    error: Optional[str]
    attempts: int
    status: str
    created_at: datetime
    requeued_at: Optional[datetime]


class FinancialTransactionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    external_id: str
    company_id: Optional[str]
    event_type: str
    amount: Optional[float]
    currency: Optional[str]
    status: str
    created_at: datetime


class ExchangeRateResponse(BaseModel):
    base: str
    quote: str
    rate: float
    source: str  # "live" or "fallback"
    fetched_at: str


class WebhookEventIn(BaseModel):
    """Inbound webhook payload. ``event_id`` is the upstream provider's
    unique delivery/event identifier — it doubles as the idempotency key
    when the caller doesn't supply an explicit ``Idempotency-Key`` header."""

    event_id: str = Field(..., min_length=1)
    event_type: str = Field(..., min_length=1)  # payment_settled | transaction_reconciled
    company_id: Optional[str] = None
    amount: Optional[float] = None
    currency: str = "USD"
    occurred_at: Optional[datetime] = None
    metadata: Optional[Dict[str, Any]] = None


class WebhookAckResponse(BaseModel):
    message: str
    event_id: str
    task_id: Optional[str] = None
    workflow_run_id: Optional[int] = None


class ProcessingTimeReportResponse(BaseModel):
    workflow_type: str
    sample_size: int
    avg_automated_minutes: Optional[float]
    min_automated_minutes: Optional[float]
    max_automated_minutes: Optional[float]
    manual_baseline_minutes: float
    minutes_saved_per_run: Optional[float]
    percent_faster: Optional[float]


class WorkflowStatsBucket(BaseModel):
    date: str
    succeeded: int
    failed: int
    running: int
    pending: int
    retrying: int
    total: int


class WorkflowStatsResponse(BaseModel):
    workflow_type: Optional[str]
    buckets: List[WorkflowStatsBucket]
    totals: WorkflowStatsBucket
