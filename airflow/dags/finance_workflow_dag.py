"""Airflow orchestration of the month-end close workflow.

This DAG is an **additional** orchestration entrypoint alongside the
existing Celery/RabbitMQ path (``app/workers/tasks.py`` ->
``app.agents.agent_workflows.OrchestratorAgent``) that
``POST /api/close/{company_id}`` already uses in production — it is not a
replacement. See ``airflow/README.md`` for how to stand up a local Airflow
instance and trigger this DAG, and the main ``README.md``'s Airflow section
for the framing.

Every task below is a thin ``PythonOperator`` wrapper around the *same*
agent classes the custom ``DependencyGraph``/Celery scheduler already runs
(``app/agents/agent_workflows.py``) — no business logic is reimplemented
here. The task dependency shape mirrors ``OrchestratorAgent.graph`` exactly:
trial-balance validation, variance analysis, the FX-rate fetch, and the ERP
vendor-master-data fetch are independent and can run in parallel; accrual
verification needs a settled trial balance; intercompany elimination needs
accruals, variance analysis, a current FX rate, and vendor master data all
settled first; archival (to S3, best-effort) runs last.
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

from airflow import DAG
from airflow.operators.python import PythonOperator

# Make the FastAPI backend's `app.*` package importable the same way the
# Celery worker imports it — see airflow/README.md for the
# AIRFLOW__CORE__DAGS_FOLDER / PYTHONPATH wiring this assumes.
BACKEND_DIR = Path(__file__).resolve().parents[2] / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

DEFAULT_COMPANY_ID = "acme_corp"


def _company_id_from_context(**context) -> str:
    """``company_id`` is passed as DAG run config, e.g.
    ``airflow dags trigger finance_workflow_dag --conf '{"company_id": "acme_corp"}'``
    — defaults to a demo company if omitted, mirroring how
    ``POST /api/close/{company_id}`` takes it as a path parameter."""
    dag_run = context.get("dag_run")
    conf = getattr(dag_run, "conf", None) or {}
    return conf.get("company_id", DEFAULT_COMPANY_ID)


def _run_agent_step(agent_factory, **context):
    """Shared glue: open a real DB session (the same ``SessionLocal`` the
    Celery worker uses), instantiate the given agent class, and run it.
    Mirrors ``OrchestratorAgent._run_level`` (app/agents/agent_workflows.py)
    but driven by Airflow's scheduler/dependencies instead of the custom
    ``DependencyGraph``."""
    from app.models.database import SessionLocal

    company_id = _company_id_from_context(**context)
    db = SessionLocal()
    try:
        agent = agent_factory()
        return agent.run(company_id, db)
    finally:
        db.close()


def run_trial_balance_validation(**context):
    from app.agents.agent_workflows import TrialBalanceValidator
    return _run_agent_step(TrialBalanceValidator, **context)


def run_variance_analysis(**context):
    from app.agents.agent_workflows import VarianceAnalysisAgent
    return _run_agent_step(VarianceAnalysisAgent, **context)


def run_fx_rate_lookup(**context):
    from app.agents.agent_workflows import FXRateAgent
    return _run_agent_step(FXRateAgent, **context)


def run_vendor_master_data(**context):
    from app.agents.agent_workflows import VendorMasterDataAgent
    return _run_agent_step(VendorMasterDataAgent, **context)


def run_accrual_verification(**context):
    from app.agents.agent_workflows import AccrualVerificationAgent
    return _run_agent_step(AccrualVerificationAgent, **context)


def run_intercompany_elimination(**context):
    from app.agents.agent_workflows import IntercompanyEliminationAgent
    return _run_agent_step(IntercompanyEliminationAgent, **context)


def archive_close_report(**context):
    """Mirrors ``OrchestratorAgent._archive_close_report``
    (app/agents/agent_workflows.py): archive this run's issues to S3
    (best-effort/no-op if ``AWS_S3_BUCKET`` isn't configured — see
    app/core/aws_client.py) and mark the company's close as completed."""
    from app.core.aws_client import upload_close_report
    from app.models.database import SessionLocal
    from app.models.domain import Company, Issue

    company_id = _company_id_from_context(**context)
    db = SessionLocal()
    try:
        issues = db.query(Issue).filter(Issue.company_id == company_id).all()
        report = {
            "company_id": company_id,
            "generated_at": datetime.utcnow().isoformat(),
            "issue_count": len(issues),
            "issues": [
                {"category": i.category, "description": i.description, "severity": i.severity}
                for i in issues
            ],
        }
        report_uri = upload_close_report(company_id, report)

        company = db.query(Company).filter(Company.id == company_id).first()
        if company is not None:
            company.status = "completed"
            company.progress = 100
            db.commit()

        return {"report_uri": report_uri}
    finally:
        db.close()


# Mirrors settings.TASK_MAX_RETRIES / TASK_RETRY_BACKOFF_CAP_SECONDS
# (app/core/config.py) -- Airflow's own retry/backoff instead of the Celery
# task's _classify_failure/dead-letter path (app/workers/tasks.py), since
# this DAG is a separate orchestration entrypoint with its own run history.
default_args = {
    "owner": "finance-agent-platform",
    "retries": 3,
    "retry_delay": timedelta(seconds=2),
    "retry_exponential_backoff": True,
    "max_retry_delay": timedelta(seconds=60),
}

with DAG(
    dag_id="finance_workflow_dag",
    description=(
        "Airflow orchestration of the same month-end close business "
        "workflow the Celery/DependencyGraph scheduler already runs "
        "(app/agents/agent_workflows.py) -- an additional entrypoint, not "
        "a replacement."
    ),
    default_args=default_args,
    schedule_interval=None,  # triggered manually/via API, same as POST /api/close/{id}
    start_date=datetime(2026, 1, 1),
    catchup=False,
    tags=["finance", "month-end-close"],
) as dag:

    trial_balance = PythonOperator(
        task_id="trial_balance_validation", python_callable=run_trial_balance_validation,
    )
    variance = PythonOperator(
        task_id="variance_analysis", python_callable=run_variance_analysis,
    )
    fx_rate = PythonOperator(
        task_id="fx_rate_lookup", python_callable=run_fx_rate_lookup,
    )
    vendor_master = PythonOperator(
        task_id="vendor_master_data", python_callable=run_vendor_master_data,
    )
    accrual = PythonOperator(
        task_id="accrual_verification", python_callable=run_accrual_verification,
    )
    intercompany = PythonOperator(
        task_id="intercompany_elimination", python_callable=run_intercompany_elimination,
    )
    archive = PythonOperator(
        task_id="archive_close_report", python_callable=archive_close_report,
    )

    # Same dependency shape as OrchestratorAgent.graph
    # (app/agents/agent_workflows.py): trial_balance / variance / fx_rate /
    # vendor_master run independently; accrual needs a settled trial
    # balance; intercompany needs accrual, variance, fx_rate, and vendor
    # master data all settled first; archival runs last.
    trial_balance >> accrual
    [accrual, variance, fx_rate, vendor_master] >> intercompany
    intercompany >> archive
