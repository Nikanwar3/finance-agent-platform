# ⚙️ Real-Time Financial Analysis Backend Platform

![Python](https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python)
![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-009688?style=for-the-badge&logo=fastapi)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15-316192?style=for-the-badge&logo=postgresql)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?style=for-the-badge&logo=redis)
![RabbitMQ](https://img.shields.io/badge/RabbitMQ-3-FF6600?style=for-the-badge&logo=rabbitmq)
![Celery](https://img.shields.io/badge/Celery-Background%20Workers-37814A?style=for-the-badge&logo=celery)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=for-the-badge&logo=docker)
![AWS](https://img.shields.io/badge/AWS-ECS%20%7C%20S3-FF9900?style=for-the-badge&logo=amazon-aws)
![pytest](https://img.shields.io/badge/pytest-84%20tests-0A9EDC?style=for-the-badge&logo=pytest)
![Airflow](https://img.shields.io/badge/Airflow-Optional%20DAG-017CEE?style=for-the-badge&logo=apacheairflow)
![Next.js](https://img.shields.io/badge/Next.js-15-black?style=for-the-badge&logo=next.js)

A backend platform for automating month-end financial close across a
portfolio of companies: concurrent workflow execution, a Postgres system of
record, RabbitMQ-queued/Redis-backed background workers, real-time WebSocket
progress streaming, and the operational plumbing (rate limiting, structured
logging, centralized error handling, CI/CD to AWS) that a production API
needs.

The financial-close logic itself is organized as a small set of concurrent,
dependency-ordered workers (validation → variance/accrual/FX-rate →
intercompany elimination) — an implementation detail of the orchestration
engine, not the headline. The headline is what actually had to be built to
run that safely at scale: a task queue instead of blocking the request
thread, pub/sub instead of polling, and the reliability layer around all of
it — bounded retries with backoff and a dead-letter queue when an external
call or workflow step fails, a checkpoint that lets a retry resume instead
of restarting, idempotent mutating endpoints, an append-only audit trail,
and per-run status/duration tracking, all exposed through the API and a
second frontend dashboard.

---

## 🌟 What this demonstrates

- **Async request handling + background workers**: `POST /close/{id}`
  enqueues a Celery task onto RabbitMQ and returns immediately; the actual
  multi-step workflow runs in a separate `worker` process, never on the
  request thread. RabbitMQ carries the queue (durable delivery/ack
  semantics — a dropped step shouldn't be silent); Redis stays on as the
  result backend plus everything below that was already using it.
- **Real-time updates without polling**: the worker publishes progress
  events over Redis pub/sub; a relay thread in the API process forwards them
  to connected WebSocket clients.
- **Concurrent, dependency-ordered execution**: a small DAG scheduler
  (`DependencyGraph`, Kahn's algorithm) runs independent workflow steps in
  parallel and gates dependent ones until their inputs are settled —
  covered directly by unit tests (`tests/test_dependency_graph.py`)..
- **Rate limiting**: per-route limits (Redis-backed, in-memory fallback for
  local dev) via `slowapi`, with 429s returned in the same structured error
  shape as every other error.
- **Structured logging**: every log line is a single JSON object tagged
  with a request ID that's threaded through the whole request lifecycle —
  queryable by field in CloudWatch/any log aggregator, not grepped as text.
- **Centralized error handling**: domain errors, validation errors, DB
  errors, and unhandled exceptions all normalize to one JSON envelope
  (`{"error": {"code", "message"}, "request_id"}`); internals are never
  leaked to the client.
- **API test suite**: 75 pytest tests covering endpoints, error handling,
  rate limiting, the DAG scheduler, the AWS/S3 and FX-rate integrations'
  graceful-degradation paths, webhooks, idempotency, retry/DLQ, workflow
  status, audit logging, and an end-to-end integration path — running
  against SQLite + an in-memory Redis fallback and Celery's eager-execution
  mode, so CI needs no external services at all.
- **CI/CD**: GitHub Actions runs the backend test suite, frontend
  lint/build, and a Docker Compose build validation on every push; a
  separate tag-triggered workflow builds/pushes to ECR and deploys to ECS
  Fargate (see `deploy/aws/`).
- **AWS integration**: completed closes are archived as immutable JSON
  reports to S3 for audit trail purposes (`app/core/aws_client.py`) — with
  the same fallback-if-unavailable pattern used for Redis, so it never
  blocks local dev.
- **External market-data integration**: a close-workflow FX Rate Agent and
  `GET /api/fx-rates/{base}/{quote}` call open.er-api.com — a free, keyless
  REST API — for intercompany revaluation (`app/core/market_data_client.py`).
  A bounded timeout and a documented static fallback table mean a provider
  outage degrades the quote rather than failing the step; genuinely callable
  out of the box, no API key required.
- **Enterprise data source integration (OAuth 2.0)**: a vendor-master-data
  connector (`app/core/erp_client.py`) authenticates to an enterprise
  ERP/Salesforce-style REST API with an OAuth 2.0 client-credentials flow
  (token acquisition + expiry-driven refresh via `authlib`), feeding vendor
  records into the close workflow's new `VendorMasterDataAgent` for
  intercompany cross-checking. Unconfigured, it's a no-op (same fallback
  pattern as S3/FX above); configured and genuinely failing, the error
  propagates into the *existing* Celery retry/dead-letter handling rather
  than inventing new error handling — see `tests/test_erp_client.py`
  (token acquisition, refresh/expiry, a successful fetch, and the
  failure/retry path, all against a mocked OAuth2 token + data endpoint).
- **Apache Airflow (additional orchestration entrypoint)**: `airflow/dags/finance_workflow_dag.py`
  runs the same month-end close business logic as the Celery-based
  scheduler above — each Airflow task calls the same agent classes directly
  — for teams that standardize on Airflow for scheduling/observability.
  This sits *alongside* the Celery/RabbitMQ path, which remains how the API
  triggers and tracks closes in production; see `airflow/README.md`.
- **Webhook ingestion**: `POST /api/webhooks/financial-events` accepts
  inbound "payment settled" / "transaction reconciled" events, verifies an
  HMAC-SHA256 signature over the raw body, and dispatches them onto the
  Celery queue — `transaction_reconciled` events re-run the existing
  `IntercompanyEliminationAgent` for that company rather than just being
  logged (`app/api/webhooks.py`).
- **Idempotency**: an `Idempotency-Key` header + DB-backed dedup table
  (`app/core/idempotency.py`) on the close endpoint and the webhook
  endpoint — a retried request with the same key replays the original
  response instead of double-applying the mutation; the same key reused
  with a different body is rejected as a conflict.
- **Bounded retries, backoff, and a dead-letter queue**: both Celery tasks
  (the close workflow and webhook processing) retry a transient failure
  with capped exponential backoff up to a configurable limit, then land in
  a `dead_letter_tasks` table instead of failing silently —
  inspectable/requeueable via `GET /api/dead-letter` and
  `POST /api/dead-letter/{id}/requeue`. The task queues are also wired with
  a RabbitMQ dead-letter exchange at the broker level
  (`app/core/celery_app.py`).
- **Integration-failure recovery**: the close workflow checkpoints the last
  completed DAG level on its `WorkflowRun` row after each one succeeds, so
  when a step fails (an external API call or any other step) and the task
  retries, execution resumes after the checkpoint instead of redoing
  already-completed work — covered directly by
  `tests/test_workflow_status.py`.
- **Audit log**: every financial mutation (close requested, webhook
  received, transaction booked, dead-letter task requeued, idempotent
  replay) and every agent action is written to an append-only `audit_logs`
  table (`app/core/audit.py`), queryable via `GET /api/audit-logs`.
- **Workflow execution status tracking**: every workflow run (a close, a
  webhook-triggered reconciliation) is persisted as a `WorkflowRun` —
  pending → running → (retrying →)\* succeeded|failed — queryable via
  `GET /api/workflow-runs` and `GET /api/workflow-runs/{id}`.
- **Processing-time measurement**: each run's wall-clock duration is
  recorded and compared against a configurable manual-baseline estimate via
  `GET /api/metrics/processing-time` — minutes saved and percent-faster per
  run, backing the analytics dashboard's "time saved" stat tile.
- **Analytics dashboard**: a second frontend page (`/analytics`) showing
  completion/failure rate trends and daily run volume by outcome, backed by
  `GET /api/analytics/workflow-stats`.

---

## 🏗️ Architecture

```
Client (Next.js: portfolio dashboard + /analytics)
   │  REST + WebSocket
   ▼
External webhook sender ──HMAC-signed──► POST /api/webhooks/financial-events
                                                │
FastAPI (backend)                              │
   │  request middleware: structured logging → rate limiting → error handling
   │
   ├─ PostgreSQL     — companies, issues, action/audit logs, workflow runs,
   │                   idempotency keys, financial transactions, dead-letter
   │                   tasks (system of record)
   ├─ RabbitMQ       — Celery task queues (close_workflow, webhook_events),
   │                   each with a dead-letter-exchange binding
   ├─ Redis          — Celery result backend, agent shared memory,
   │                   rate-limit counters, close-event pub/sub
   ├─ open.er-api.com — external FX reference-rate API (keyless), with a
   │                     static fallback table if unreachable
   ├─ Enterprise ERP system — OAuth 2.0 client-credentials vendor-master
   │                           data connector (app/core/erp_client.py),
   │                           no-op if unconfigured
   ├─ POST /close/{id}  → idempotent, creates a WorkflowRun, enqueues onto
   │                      RabbitMQ, returns immediately
   ├─ GET  /workflow-runs, /audit-logs, /dead-letter, /fx-rates/{b}/{q},
   │       /metrics/processing-time, /analytics/workflow-stats
   └─ WebSocket /ws     ← relayed close-event broadcasts (see below)

Celery worker (separate process/container)
   │  consumes close_workflow / webhook_events queues off RabbitMQ
   ├─ runs the dependency-ordered workflow steps (concurrent where safe),
   │   checkpointing progress onto the WorkflowRun row for resume-on-retry
   ├─ retries a failure with capped backoff, then dead-letters it
   ├─ publishes progress events to Redis pub/sub  ──► relayed to WebSocket
   └─ archives the completed report to S3

Airflow (optional, separate process — see airflow/README.md)
   └─ finance_workflow_dag runs the same agent classes as an additional,
      alternative orchestration entrypoint (not wired into the API above)
```

### Tech Stack
- **Backend**: Python, FastAPI, SQLAlchemy (ORM), Celery (background workers).
- **Data/cache**: PostgreSQL (primary state), RabbitMQ (Celery task queues +
  dead-letter exchange), Redis (result backend, agent shared memory, rate
  limiting, pub/sub).
- **External integrations**: open.er-api.com (FX reference rates, keyless),
  an enterprise ERP/Salesforce-style vendor-master-data API (OAuth 2.0
  client-credentials via `authlib`), HMAC-SHA256-verified inbound webhooks.
- **Infra**: Docker & Docker Compose (local), AWS ECS Fargate + ECR + S3 +
  Secrets Manager (production — see `deploy/aws/README.md`); Apache Airflow
  as an optional, separate orchestration entrypoint (see `airflow/README.md`).
- **CI/CD**: GitHub Actions (`.github/workflows/`).
- **Testing**: pytest, FastAPI `TestClient`, Celery's eager-execution mode
  (exercises real task/retry/DLQ logic with no broker needed).
- **Frontend**: Next.js 15 (App Router), React, Tailwind CSS, Recharts.

---

## 🚀 Quick Setup (Docker)

### Prerequisites
- [Docker & Docker Compose](https://docs.docker.com/get-docker/)
- An API key from OpenAI (or Anthropic/Gemini) for the workflow's reasoning steps

### Steps
```bash
git clone https://github.com/Nikanwar3/finance-agent-platform.git
cd finance-agent-platform
cp .env.example .env   # set OPENAI_API_KEY, optionally AWS_*/WEBHOOK_SECRET
docker-compose up -d --build
```

This starts six services: `backend` (API), `worker` (Celery consumer),
`frontend`, `postgres`, `redis`, `rabbitmq`. The backend seeds Postgres with
three months of sample financial data across 8 mock portfolio companies on
first boot.

- **Dashboard**: [http://localhost:3000](http://localhost:3000) (portfolio
  overview + [`/analytics`](http://localhost:3000/analytics))
- **API docs**: [http://localhost:8000/docs](http://localhost:8000/docs)
- **Health check**: [http://localhost:8000/health](http://localhost:8000/health)

## 🧪 Running tests locally (without Docker)

```bash
cd backend
pip install -r ../requirements.txt
pytest -v
```

Tests run against SQLite and an in-memory Redis/rate-limiter fallback, so no
external services are required — the same setup GitHub Actions uses in CI.
The real FX API (`app/core/market_data_client.py`) is mocked at the
`requests` boundary in tests, and every Celery task is exercised through
Celery's eager-execution mode (`task_always_eager`) rather than a real
RabbitMQ broker — both the standard, no-external-service way to test these.
(Running the worker for real against RabbitMQ still needs a broker — set
`RABBITMQ_URL`, or run `docker-compose up rabbitmq redis`.)

### Verified

84 tests passing (up from 29). New coverage: the FX-rate client's live/
fallback/error paths; webhook signature verification and idempotent
dispatch; the idempotency dedup module and its use on `POST /close`; the
retry/backoff/dead-letter decision logic and a real task run through to
dead-lettering (Celery eager mode, no broker); workflow-run status
persistence and two integration-failure-recovery scenarios (an external
FX-API failure, and a later-DAG-level failure) proving a retry resumes from
the checkpointed step instead of restarting; the audit log and its query
endpoint; the processing-time and workflow-stats analytics endpoints; an
end-to-end webhook → idempotency → agent workflow → audit-log test; and the
ERP OAuth 2.0 connector's token acquisition, cache, expiry-driven refresh,
a 401-triggered re-auth, successful/malformed/failed data fetches against a
mocked OAuth2 token + data endpoint (`responses`), and a failure-recovery
test proving an ERP outage is handled by the *existing* Celery retry path,
not new error handling.

The Airflow DAG (`airflow/dags/finance_workflow_dag.py`) is syntax-checked
(`python -m py_compile`) but not run live in this suite — see
`airflow/README.md` for why and how to run it locally.

**Not measured** — the actual close-workflow execution (`OrchestratorAgent`,
instantiated with a real `OpenAIChat` client at module import) needs a live
OpenAI key and would incur real cost per workflow run, so the 1,000-workflow
throughput test and the mid-run worker-kill recovery test from the original
benchmark plan aren't included in this pass. (The mock agent logic itself —
including the new FX Rate Agent and the resume/retry/DLQ paths around it —
is exercised directly, since none of it calls OpenAI; see
`tests/test_workflow_status.py`.)

---

## 📂 Repository Structure

```text
finance-agent-platform/
├── backend/
│   ├── app/
│   │   ├── agents/          # Workflow step implementations + DAG scheduler
│   │   ├── api/             # FastAPI REST routes, webhook endpoint, WebSocket
│   │   ├── core/            # Config, logging, rate limiting, error handling,
│   │   │                     Celery app config, AWS/S3 client, FX-rate client,
│   │   │                     ERP/OAuth2 client, audit log, idempotency dedup
│   │   ├── services/        # Redis pub/sub → WebSocket relay
│   │   ├── workers/         # Celery tasks (close workflow + webhook processing)
│   │   ├── models/          # SQLAlchemy models
│   │   └── schemas/         # Pydantic response schemas
│   ├── tests/                # pytest suite (API, errors, rate limits, DAG, AWS,
│   │                           logging, FX client, ERP/OAuth2 client, webhooks,
│   │                           idempotency, DLQ, workflow status, audit log,
│   │                           processing-time, e2e)
│   ├── data/                  # Generated sample financial datasets
│   ├── generate_data.py
│   ├── requirements.txt      # (repo root)
│   └── Dockerfile             # Shared image for `backend` and `worker`
├── airflow/                    # Optional Apache Airflow orchestration entrypoint
│   ├── dags/finance_workflow_dag.py
│   └── README.md
├── requirements-airflow.txt    # Airflow's own deps (kept out of requirements.txt)
├── deploy/aws/                # ECS task definition + deployment architecture doc
├── .github/workflows/         # CI (test/lint/build) + CD (deploy to AWS)
├── frontend/                   # Next.js dashboard (portfolio overview + /analytics)
└── docker-compose.yml          # backend, worker, frontend, postgres, redis, rabbitmq
```

---

## 🧠 Design Notes

- **Task queue over `BackgroundTasks`**: FastAPI's built-in `BackgroundTasks`
  runs in the same process as the request — fine for an email, wrong for a
  multi-minute workflow. A Celery worker in its own process/container means
  the API stays responsive under load and the workflow can be retried,
  scaled, or monitored independently.
- **Pub/sub over polling**: the frontend previously polled every few
  seconds; progress events are now pushed to WebSocket clients the moment
  the worker publishes them, with polling kept only as a disconnect-safe
  fallback.
- **Graceful degradation, consistently applied**: Redis, the rate limiter,
  and S3 archival all fall back to a safe no-op/in-memory mode when their
  backing service isn't configured, rather than crashing local/CI runs that
  don't have every piece of infra wired up.
- **One error shape, everywhere**: whether a request 404s, 409s, 429s, or
  500s, the client parses the same `{"error": {"code", "message"}}`
  envelope — no branching on status code to figure out what happened.
- **Application-level DLQ over broker-only**: RabbitMQ's dead-letter
  exchange (`app/core/celery_app.py`) is the backstop for a message
  RabbitMQ itself drops, but the primary retry/DLQ path lives in
  `app/workers/tasks.py` as a DB-backed `dead_letter_tasks` table — it's
  queryable/requeueable through a normal API endpoint without a broker
  management connection, and the retry/DLQ *decision* itself
  (`_classify_failure`/`_backoff_seconds`) is a plain function, unit-tested
  with no Celery state at all.
- **Checkpoint, don't snapshot**: workflow-run recovery stores just the last
  completed DAG level (`WorkflowRun.current_step`), not a full execution
  snapshot — cheap to write after every level, and resuming is "skip levels
  already done," not a custom replay mechanism.
- **Idempotency-Key is opt-in, not required**: omitting the header just
  means no dedup, rather than rejecting the request — callers that don't
  need replay-safety (or don't control retries) aren't forced into it.

---

Developed by Nidhi Kanwar.
