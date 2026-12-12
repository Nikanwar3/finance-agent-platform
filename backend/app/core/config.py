import os
from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    PROJECT_NAME: str = "Real-Time Financial Analysis Backend Platform"
    API_V1_STR: str = "/api/v1"
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development")
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")

    # Defaults to SQLite for local development without Docker
    DATABASE_URL: str = os.getenv("DATABASE_URL", "sqlite:///./finance.db")
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")

    # Celery broker. RabbitMQ carries the task queue (durable delivery,
    # per-queue routing for the close-workflow agents); Redis stays on as the
    # result backend and the pub/sub relay used elsewhere (see agents/base.py,
    # rate_limit.py) so those don't need to change.
    RABBITMQ_URL: str = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672//")

    # Rate limiting (requests per window, parsed by slowapi's "N/period" syntax)
    RATE_LIMIT_READ: str = os.getenv("RATE_LIMIT_READ", "60/minute")
    RATE_LIMIT_CLOSE: str = os.getenv("RATE_LIMIT_CLOSE", "5/minute")

    # AWS (close-report archival to S3; falls back to a no-op if unset,
    # mirroring the Redis MockRedis fallback pattern below)
    AWS_REGION: str = os.getenv("AWS_REGION", "us-east-1")
    AWS_S3_BUCKET: str = os.getenv("AWS_S3_BUCKET", "")

    # API Keys
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")

    # Foreign-exchange reference rates (used by the close workflow's FX Rate
    # Agent for intercompany revaluation). A free, keyless REST API — no
    # account/API key needed, so it's genuinely callable out of the box. See
    # app/core/market_data_client.py for the documented fallback used when
    # it's unreachable (offline dev, CI sandboxes with no outbound network).
    FX_API_BASE_URL: str = os.getenv("FX_API_BASE_URL", "https://open.er-api.com/v6/latest")
    FX_API_TIMEOUT_SECONDS: float = float(os.getenv("FX_API_TIMEOUT_SECONDS", "5"))

    # Enterprise system (ERP/Salesforce-style) OAuth 2.0 client-credentials
    # integration — vendor master data, consumed by the close workflow's
    # Vendor Master Data Agent for intercompany cross-checking. Left blank,
    # the connector degrades to a no-op (app/core/erp_client.py), mirroring
    # the AWS_S3_BUCKET fallback pattern above.
    ERP_CLIENT_ID: str = os.getenv("ERP_CLIENT_ID", "")
    ERP_CLIENT_SECRET: str = os.getenv("ERP_CLIENT_SECRET", "")
    ERP_TOKEN_URL: str = os.getenv("ERP_TOKEN_URL", "")
    ERP_API_BASE_URL: str = os.getenv("ERP_API_BASE_URL", "")
    ERP_API_TIMEOUT_SECONDS: float = float(os.getenv("ERP_API_TIMEOUT_SECONDS", "5"))

    # Webhook signature verification (HMAC-SHA256 over the raw request body).
    # Left blank, inbound webhooks are accepted unsigned — fine for local
    # dev, never for production (see app/api/webhooks.py).
    WEBHOOK_SECRET: str = os.getenv("WEBHOOK_SECRET", "")

    # Bounded retry budget shared by every Celery task before it's moved to
    # the dead-letter table (app.workers.tasks._send_to_dead_letter).
    TASK_MAX_RETRIES: int = int(os.getenv("TASK_MAX_RETRIES", "3"))
    TASK_RETRY_BACKOFF_CAP_SECONDS: int = int(os.getenv("TASK_RETRY_BACKOFF_CAP_SECONDS", "60"))

    # Estimated wall-clock minutes a single company's month-end close takes
    # when done by hand (pulling trial balances, tying out accruals,
    # eliminating intercompany balances, etc. manually) — the baseline the
    # "processing time" report compares automated workflow runs against.
    # Configurable since this varies a lot by org; the default is a
    # conservative industry rule-of-thumb for a small/mid-size entity.
    MANUAL_CLOSE_BASELINE_MINUTES: float = float(os.getenv("MANUAL_CLOSE_BASELINE_MINUTES", "240"))

    class Config:
        env_file = ".env"

settings = Settings()
