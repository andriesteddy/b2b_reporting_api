"""Shared FastAPI dependencies.

``get_executor`` lives here rather than in ``app.main`` so routers (and tests)
can depend on it without importing the application module.
"""
from __future__ import annotations

from app.config import get_settings
from app.query.executor import BigQueryExecutor

_executor: BigQueryExecutor | None = None


def get_executor() -> BigQueryExecutor:
    """Process-wide BigQuery client. Overridden in tests via dependency_overrides."""
    global _executor
    if _executor is None:
        from app.query.executor import GoogleBigQueryExecutor

        settings = get_settings()
        _executor = GoogleBigQueryExecutor(
            project=settings.gcp_project or None, location=settings.region
        )
    return _executor


def reset_executor_for_tests() -> None:
    global _executor
    _executor = None
