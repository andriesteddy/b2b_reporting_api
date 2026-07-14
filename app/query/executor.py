"""BigQuery execution behind a small interface so the pipeline is testable
without GCP and swappable later (brief Section 5 timeout policy)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from app.errors import ApiError, ErrorCode


@dataclass
class QueryParam:
    """A named BigQuery query parameter. array=True means ARRAY<bq_type>."""

    name: str
    bq_type: str  # STRING | INT64 | FLOAT64 | NUMERIC | BOOL | DATE | TIMESTAMP
    value: Any
    array: bool = False


@dataclass
class QueryResult:
    rows: list[dict[str, Any]]
    total_bytes_processed: int | None = None
    total_bytes_billed: int | None = None
    slot_millis: int | None = None
    job_id: str | None = None
    stats: dict[str, Any] = field(default_factory=dict)


class BigQueryExecutor(Protocol):
    def dry_run(self, sql: str, params: list[QueryParam]) -> int:
        """Return estimated bytes processed without running the query."""
        ...

    def execute(self, sql: str, params: list[QueryParam], timeout_seconds: float) -> QueryResult:
        ...


def _to_bq_parameters(params: list[QueryParam]):
    from google.cloud import bigquery

    out = []
    for p in params:
        if p.array:
            out.append(bigquery.ArrayQueryParameter(p.name, p.bq_type, p.value))
        else:
            out.append(bigquery.ScalarQueryParameter(p.name, p.bq_type, p.value))
    return out


class GoogleBigQueryExecutor:
    """Real implementation. The client uses the Cloud Run service account
    (least-privilege per-dataset read IAM); no JSON key files."""

    def __init__(self, project: str | None = None, location: str | None = None):
        from google.cloud import bigquery

        self._bigquery = bigquery
        self.client = bigquery.Client(project=project or None, location=location or None)

    def dry_run(self, sql: str, params: list[QueryParam]) -> int:
        config = self._bigquery.QueryJobConfig(
            dry_run=True, use_query_cache=False, query_parameters=_to_bq_parameters(params)
        )
        job = self.client.query(sql, job_config=config)
        return int(job.total_bytes_processed or 0)

    def execute(self, sql: str, params: list[QueryParam], timeout_seconds: float) -> QueryResult:
        import concurrent.futures

        config = self._bigquery.QueryJobConfig(query_parameters=_to_bq_parameters(params))
        job = self.client.query(sql, job_config=config)
        try:
            # Result pages of a completed job do not re-bill the query
            # (Section 6 pagination design).
            iterator = job.result(timeout=timeout_seconds)
        except (concurrent.futures.TimeoutError, TimeoutError):
            job.cancel()
            raise ApiError(
                ErrorCode.QUERY_TIMEOUT,
                f"Query exceeded the {timeout_seconds:.0f}s execution timeout and was cancelled.",
            )
        rows = [dict(row.items()) for row in iterator]
        return QueryResult(
            rows=rows,
            total_bytes_processed=job.total_bytes_processed,
            total_bytes_billed=job.total_bytes_billed,
            slot_millis=job.slot_millis,
            job_id=job.job_id,
        )
