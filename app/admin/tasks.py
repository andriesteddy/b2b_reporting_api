"""Scheduled maintenance jobs (brief Sections 3.3-3.5).

Phase 2 left the three source checks callable but unscheduled. These are the
job bodies plus the HTTP entrypoints Cloud Scheduler hits:

    daily   -> POST /admin/tasks/daily     (schema drift + freshness + cleanup)
    weekly  -> POST /admin/tasks/weekly    (pruning re-check)

Production shape is Cloud Scheduler with an OIDC token and the service
restricted to that service account; ``APP_SCHEDULER_TOKEN`` is the shared-secret
fallback and the dev path. Each job is defensive per endpoint: one failing
source must not stop the sweep, so failures are collected and reported.
"""
from __future__ import annotations

import hmac
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.models import Endpoint
from app.query.executor import BigQueryExecutor
from app.quotas import cleanup_rate_counters
from app.source_checks import run_freshness_probe, run_pruning_check, run_schema_drift_check
from app.admin.queries import list_endpoints

logger = logging.getLogger("analytics_api.tasks")


def verify_scheduler_token(configured: str, presented: str | None) -> bool:
    """Constant-time compare; an unset token disables the shared-secret path."""
    if not configured:
        return False
    return bool(presented) and hmac.compare_digest(configured, presented)


def _sweep(db: Session, endpoints: list[Endpoint], fn, label: str) -> dict[str, Any]:
    checked, failures, details = 0, [], {}
    for endpoint in endpoints:
        try:
            details[endpoint.slug] = fn(endpoint)
            checked += 1
        except Exception as exc:  # one bad source must not stop the sweep
            db.rollback()
            logger.exception("%s failed for endpoint %s", label, endpoint.slug)
            failures.append({"slug": endpoint.slug, "error": str(exc)})
    return {"checked": checked, "failed": failures, "details": details}


def run_daily_checks(db: Session, executor: BigQueryExecutor) -> dict[str, Any]:
    """Schema drift (flips published <-> degraded) then a freshness probe."""
    endpoints = [
        e for e in list_endpoints(db) if e.status in ("published", "degraded")
    ]

    def drift(endpoint: Endpoint) -> dict[str, Any]:
        report = run_schema_drift_check(db, endpoint, executor)
        return {
            "degraded": report.degraded,
            "missing_columns": report.missing_columns,
            "type_changes": report.type_changes,
        }

    def freshness(endpoint: Endpoint) -> dict[str, Any]:
        run_freshness_probe(db, endpoint, executor)
        return {"freshness_as_of": endpoint.freshness_as_of}

    result = {
        "schema_drift": _sweep(db, endpoints, drift, "schema drift check"),
        "freshness": _sweep(db, endpoints, freshness, "freshness probe"),
        "rate_counters_deleted": cleanup_rate_counters(db),
    }
    db.commit()
    return result


def run_weekly_checks(db: Session, executor: BigQueryExecutor) -> dict[str, Any]:
    """Re-run the pruning check; a view that stopped pruning is a cost incident."""
    endpoints = [
        e
        for e in list_endpoints(db)
        if e.status in ("published", "degraded") and e.date_column and not e.no_date_column
    ]

    def pruning(endpoint: Endpoint) -> dict[str, Any]:
        result = run_pruning_check(db, endpoint, executor)
        return {
            "warning": result.warning if result else None,
            "bytes_filtered": result.bytes_filtered if result else None,
            "bytes_unfiltered": result.bytes_unfiltered if result else None,
        }

    return {"pruning": _sweep(db, endpoints, pruning, "pruning check")}
