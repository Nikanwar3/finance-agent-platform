# Airflow orchestration (additional entrypoint)

`dags/finance_workflow_dag.py` orchestrates the exact same month-end close
business logic (`app.agents.agent_workflows`) that the Celery-based
`OrchestratorAgent`/`DependencyGraph` scheduler already runs via
`POST /api/close/{company_id}` — each Airflow task calls the corresponding
agent class's `.run()` method directly, nothing is reimplemented.

This is an **additional** orchestration entrypoint for teams that
standardize on Airflow for scheduling/observability, not a replacement for
the existing Celery/RabbitMQ path, which remains how the FastAPI backend
triggers and tracks closes in production — `WorkflowRun` rows, the
retry/backoff/dead-letter machinery, WebSocket progress streaming, etc. are
all still Celery-only and are not duplicated here.

## Local setup

Airflow needs its own dependency set (`../requirements-airflow.txt`),
intentionally kept out of `requirements.txt` so the FastAPI/Celery app and
its test suite never require it. Apache Airflow 2.10.x supports Python
3.9-3.12, so use a separate virtualenv if your main one (this repo's
default is 3.13) is newer:

```bash
python3.12 -m venv .venv-airflow
source .venv-airflow/bin/activate
pip install -r ../requirements-airflow.txt

export AIRFLOW_HOME="$(pwd)/.airflow_home"
export AIRFLOW__CORE__DAGS_FOLDER="$(pwd)/dags"
export AIRFLOW__CORE__LOAD_EXAMPLES=False

# Same env vars the FastAPI app/Celery worker read (see backend/app/core/config.py)
export DATABASE_URL="sqlite:///$(pwd)/../backend/finance.db"
export PYTHONPATH="$(pwd)/../backend:$PYTHONPATH"

airflow standalone
```

`airflow standalone` prints an auto-generated admin username/password on
first run; the webserver comes up at http://localhost:8080. The DAG appears
as `finance_workflow_dag`.

(Running against Postgres instead of SQLite: set `DATABASE_URL` to the same
value `docker-compose.yml`'s `backend`/`worker` services use.)

## Triggering a close

```bash
airflow dags trigger finance_workflow_dag --conf '{"company_id": "acme_corp"}'
```

or from the UI: **Trigger DAG w/ config** → `{"company_id": "<id>"}`.
`company_id` defaults to `acme_corp` if omitted.

## What it runs

Same DAG shape as `OrchestratorAgent.graph`
(`backend/app/agents/agent_workflows.py`):

```
trial_balance_validation ───────┐
variance_analysis ───────────────┤
fx_rate_lookup ───────────────────┼──► intercompany_elimination ──► archive_close_report
vendor_master_data ───────────────┘
        │
        └──► accrual_verification ──► (feeds intercompany_elimination too)
```

Retries use Airflow's own `retries`/`retry_delay` `default_args` (mirroring
`settings.TASK_MAX_RETRIES`/`TASK_RETRY_BACKOFF_CAP_SECONDS`) rather than
the Celery task's `_classify_failure`/dead-letter path — a failed close
triggered through Airflow is retried/inspected through Airflow's own UI and
retry history, not the `/api/dead-letter` endpoint.

## Not executed in CI

Apache Airflow isn't installed in this repo's default/test environment (see
the Python-version note above), so the DAG isn't run live as part of the
test suite — only syntax-checked:

```bash
python -m py_compile dags/finance_workflow_dag.py
```
