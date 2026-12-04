"""Processing-time (automated vs. manual-baseline) reporting and the
dashboard analytics endpoint (completion/failure rates over time)."""
from datetime import datetime, timedelta

from app.models.database import SessionLocal
from app.models.domain import Company, WorkflowRun


def _seed_runs(runs):
    db = SessionLocal()
    db.add(Company(id="acme_corp", name="Acme Corp", industry="Tech", revenue_annual=1_000_000, employees=50))
    for started_at, status_value, duration_ms in runs:
        db.add(WorkflowRun(
            workflow_type="month_end_close", company_id="acme_corp", status=status_value,
            started_at=started_at, duration_ms=duration_ms, trigger="api",
        ))
    db.commit()
    db.close()


def test_processing_time_report_with_no_data_returns_nulls(client):
    response = client.get("/api/metrics/processing-time")

    assert response.status_code == 200
    body = response.json()
    assert body["sample_size"] == 0
    assert body["avg_automated_minutes"] is None
    assert body["manual_baseline_minutes"] > 0


def test_processing_time_report_computes_savings_vs_manual_baseline(client, monkeypatch):
    monkeypatch.setattr("app.api.routes.settings.MANUAL_CLOSE_BASELINE_MINUTES", 240.0)

    now = datetime.utcnow()
    # Two succeeded runs: 1 minute and 3 minutes (60_000ms / 180_000ms).
    _seed_runs([
        (now, "succeeded", 60_000.0),
        (now, "succeeded", 180_000.0),
        (now, "failed", 999_000.0),  # failed runs excluded from the average
    ])

    response = client.get("/api/metrics/processing-time?workflow_type=month_end_close")

    assert response.status_code == 200
    body = response.json()
    assert body["sample_size"] == 2
    assert body["avg_automated_minutes"] == 2.0
    assert body["manual_baseline_minutes"] == 240.0
    assert body["minutes_saved_per_run"] == 238.0
    assert body["percent_faster"] > 99


def test_workflow_stats_buckets_by_day_and_status(client):
    today = datetime.utcnow()
    yesterday = today - timedelta(days=1)

    _seed_runs([
        (today, "succeeded", 1000.0),
        (today, "succeeded", 1000.0),
        (today, "failed", 1000.0),
        (yesterday, "succeeded", 1000.0),
    ])

    response = client.get("/api/analytics/workflow-stats?workflow_type=month_end_close&days=7")

    assert response.status_code == 200
    body = response.json()
    assert len(body["buckets"]) == 2
    today_bucket = next(b for b in body["buckets"] if b["date"] == today.date().isoformat())
    assert today_bucket["succeeded"] == 2
    assert today_bucket["failed"] == 1
    assert today_bucket["total"] == 3
    assert body["totals"]["succeeded"] == 3
    assert body["totals"]["failed"] == 1
    assert body["totals"]["total"] == 4


def test_workflow_stats_excludes_runs_outside_the_window(client):
    long_ago = datetime.utcnow() - timedelta(days=90)
    _seed_runs([(long_ago, "succeeded", 1000.0)])

    response = client.get("/api/analytics/workflow-stats?days=7")

    assert response.status_code == 200
    assert response.json()["totals"]["total"] == 0
