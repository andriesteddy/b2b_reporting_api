"""Source health checks — brief Sections 3.3 (pruning), 3.4 (freshness),
3.5 (schema drift).

All three are callable functions (Phase 2); Phase 4 wires them to scheduled
jobs (daily drift + freshness, weekly pruning re-check).
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from app.models import Endpoint, utcnow
from app.query.builder import _quote_source_ref
from app.query.dates import compile_date_predicate
from app.query.executor import BigQueryExecutor, QueryParam

PRUNING_RATIO_THRESHOLD = 0.90  # filtered >= 90% of unfiltered => warning


@dataclass
class PruningResult:
    bytes_filtered: int
    bytes_unfiltered: int
    warning: bool


def run_pruning_check(
    db: Session, endpoint: Endpoint, executor: BigQueryExecutor
) -> PruningResult | None:
    """Two dry runs: one with a 7-day date filter, one without. If bytes do not
    materially decrease, the date predicate is not pruning through the view
    (Section 3.3). Result is stored on the endpoint and shown in the admin UI.
    """
    if endpoint.no_date_column or not endpoint.date_column:
        return None
    source = _quote_source_ref(endpoint.source_ref)
    today = dt.datetime.now(dt.timezone.utc).date()
    predicate = compile_date_predicate(
        endpoint.date_column,
        endpoint.date_column_type or "date",
        endpoint.timezone,
        today - dt.timedelta(days=6),
        today,
    )
    bytes_unfiltered = executor.dry_run(f"SELECT * FROM {source}", [])
    bytes_filtered = executor.dry_run(
        f"SELECT * FROM {source} WHERE {predicate.sql}", predicate.params
    )
    warning = (
        bytes_unfiltered > 0 and bytes_filtered >= PRUNING_RATIO_THRESHOLD * bytes_unfiltered
    )
    endpoint.pruning_check_bytes_filtered = bytes_filtered
    endpoint.pruning_check_bytes_unfiltered = bytes_unfiltered
    endpoint.pruning_check_at = utcnow()
    endpoint.pruning_warning = warning
    db.commit()
    return PruningResult(bytes_filtered, bytes_unfiltered, warning)


def run_freshness_probe(db: Session, endpoint: Endpoint, executor: BigQueryExecutor) -> None:
    """Section 3.4: view metadata is useless for freshness. Either the admin
    named an authoritative base table (its last_modified_time wins), or we run
    SELECT MAX(date_column) (logged like any other query)."""
    if endpoint.freshness_base_table:
        project, dataset, table = endpoint.freshness_base_table.split(".")
        # __TABLES__ carries last_modified_time (epoch millis) and works in
        # standard SQL without table-level introspection APIs.
        sql = (
            f"SELECT last_modified_time FROM `{project}.{dataset}.__TABLES__` "
            "WHERE table_id = @table_id"
        )
        result = executor.execute(sql, [QueryParam("table_id", "STRING", table)], 30.0)
        if result.rows:
            millis = int(result.rows[0]["last_modified_time"])
            endpoint.freshness_as_of = dt.datetime.fromtimestamp(millis / 1000, dt.timezone.utc)
    elif endpoint.date_column and not endpoint.no_date_column:
        source = _quote_source_ref(endpoint.source_ref)
        sql = f"SELECT MAX(`{endpoint.date_column}`) AS max_value FROM {source}"
        result = executor.execute(sql, [], 60.0)
        value = result.rows[0]["max_value"] if result.rows else None
        if value is not None:
            if isinstance(value, dt.datetime):
                endpoint.freshness_as_of = value
            elif isinstance(value, dt.date):
                endpoint.freshness_as_of = dt.datetime.combine(
                    value, dt.time.min, tzinfo=dt.timezone.utc
                )
    # no_date_column endpoints: docs simply omit freshness.
    db.commit()


@dataclass
class DriftReport:
    missing_columns: list[str] = field(default_factory=list)
    type_changes: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def degraded(self) -> bool:
        return bool(self.missing_columns or self.type_changes)


def run_schema_drift_check(
    db: Session, endpoint: Endpoint, executor: BigQueryExecutor
) -> DriftReport:
    """Section 3.5: compare endpoint_columns against INFORMATION_SCHEMA.COLUMNS
    (works for views). Marks the endpoint degraded on drift; request-time the
    pipeline returns the endpoint_degraded envelope, never a raw BQ error."""
    project, dataset, table = endpoint.source_ref.split(".")
    sql = (
        f"SELECT column_name, data_type FROM `{project}.{dataset}`.INFORMATION_SCHEMA.COLUMNS "
        "WHERE table_name = @table_name"
    )
    result = executor.execute(sql, [QueryParam("table_name", "STRING", table)], 30.0)
    live: dict[str, str] = {
        row["column_name"]: str(row["data_type"]).upper() for row in result.rows
    }
    report = DriftReport()
    for col in endpoint.columns:
        if col.is_calculated:
            continue
        if col.column_name not in live:
            report.missing_columns.append(col.column_name)
        elif col.data_type and live[col.column_name] != col.data_type.upper():
            report.type_changes[col.column_name] = {
                "configured": col.data_type.upper(),
                "live": live[col.column_name],
            }
    if report.degraded and endpoint.status == "published":
        endpoint.status = "degraded"
    elif not report.degraded and endpoint.status == "degraded":
        endpoint.status = "published"
    db.commit()
    return report
