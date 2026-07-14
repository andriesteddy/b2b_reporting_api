import copy

import pytest
from sqlalchemy import select

from app.endpoints_admin import ConfigError, create_endpoint, update_endpoint
from app.models import AuditLog
from app.source_checks import run_pruning_check, run_schema_drift_check
from tests.conftest import ENDPOINT_SPEC, FakeExecutor


def _spec(**overrides):
    spec = copy.deepcopy(ENDPOINT_SPEC)
    spec.update(overrides)
    return spec


def test_create_endpoint_writes_audit_diff(db):
    endpoint = create_endpoint(db, _spec())
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "endpoint.create"))
    assert entry is not None
    assert entry.diff["slug"]["after"] == "web-analytics"
    assert endpoint.status == "draft"


def test_update_bumps_version_and_diffs(db):
    create_endpoint(db, _spec())
    spec = _spec(name="Web Analytics v2")
    endpoint = update_endpoint(db, "web-analytics", spec)
    assert endpoint.version == 2
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "endpoint.update"))
    assert entry.diff["name"] == {"before": "Web Analytics", "after": "Web Analytics v2"}


def test_bad_calculated_expression_rejected_at_save(db):
    spec = _spec()
    spec["columns"][-1]["calculation_expression"] = "pageviews / nonexistent"
    with pytest.raises(ConfigError, match="nonexistent"):
        create_endpoint(db, spec)


def test_missing_date_column_requires_explicit_flag(db):
    spec = _spec(date_column=None)
    with pytest.raises(ConfigError, match="no_date_column"):
        create_endpoint(db, spec)


def test_default_filter_on_unknown_column_rejected(db):
    spec = _spec(default_filters=[{"column": "ghost", "operator": "eq", "value": "x"}])
    with pytest.raises(ConfigError, match="default_filters"):
        create_endpoint(db, spec)


def test_bad_source_ref_rejected(db):
    with pytest.raises(ConfigError, match="source_ref"):
        create_endpoint(db, _spec(source_ref="analytics.web; DROP--"))


def test_metric_without_aggregation_rejected(db):
    spec = _spec()
    spec["columns"][4] = {"column_name": "sessions", "role": "metric", "data_type": "int64"}
    with pytest.raises(ConfigError, match="aggregation"):
        create_endpoint(db, spec)


def test_pruning_check_flags_non_pruning_view(db, endpoint):
    executor = FakeExecutor(dry_run_bytes=[100 * 1024**3, 99 * 1024**3])  # unfiltered, filtered
    result = run_pruning_check(db, endpoint, executor)
    assert result.warning is True
    assert endpoint.pruning_warning is True
    assert endpoint.pruning_check_bytes_unfiltered == 100 * 1024**3


def test_pruning_check_passes_when_bytes_drop(db, endpoint):
    executor = FakeExecutor(dry_run_bytes=[100 * 1024**3, 2 * 1024**3])
    result = run_pruning_check(db, endpoint, executor)
    assert result.warning is False
    sql_filtered, params = executor.dry_run_calls[1]
    assert "WHERE `event_date` >= @dr_start" in sql_filtered
    assert len(params) == 2


def test_schema_drift_marks_degraded_and_recovers(db, endpoint):
    live_columns = [
        {"column_name": c.column_name, "data_type": (c.data_type or "string").upper()}
        for c in endpoint.columns if not c.is_calculated
    ]
    # Missing column -> degraded
    executor = FakeExecutor(rows=[r for r in live_columns if r["column_name"] != "sessions"])
    report = run_schema_drift_check(db, endpoint, executor)
    assert report.missing_columns == ["sessions"]
    assert endpoint.status == "degraded"
    # Column comes back -> published again
    executor = FakeExecutor(rows=live_columns)
    report = run_schema_drift_check(db, endpoint, executor)
    assert not report.degraded
    assert endpoint.status == "published"


def test_schema_drift_detects_type_change(db, endpoint):
    live_columns = [
        {"column_name": c.column_name, "data_type": (c.data_type or "string").upper()}
        for c in endpoint.columns if not c.is_calculated
    ]
    for row in live_columns:
        if row["column_name"] == "sessions":
            row["data_type"] = "STRING"
    report = run_schema_drift_check(db, endpoint, FakeExecutor(rows=live_columns))
    assert report.type_changes["sessions"] == {"configured": "INT64", "live": "STRING"}
