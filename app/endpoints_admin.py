"""Endpoint config management with save-time validation (brief 2.2, 2.9, 3.1).

Phase 2 exposes this via CLI/scripts; the Phase 4 admin portal will call the
same functions. Every change is audit-logged with a before/after diff
(Section 2.5).
"""
from __future__ import annotations

import re
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.audit import record_audit
from app.errors import ApiError, ErrorCode
from app.models import Endpoint, EndpointColumn
from app.query.expressions import ExpressionError, validate_expression
from app.query.schemas import FilterSpec
from app.query.validation import IDENT_RE, SOURCE_REF_RE, VALID_OPERATORS, validate_filter

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-_]{1,98}$")
ROLES = {"dimension", "metric", "filter", "date"}
AGGREGATIONS = {"sum", "avg", "count", "count_distinct", "min", "max"}

_ENDPOINT_FIELDS = (
    "name", "slug", "description", "source_ref", "source_type", "date_column",
    "date_column_type", "timezone", "no_date_column", "default_lookback_days",
    "max_date_span_days", "default_limit", "max_limit", "default_filters",
    "bytes_ceiling_override", "freshness_base_table", "status",
)


class ConfigError(ValueError):
    """Save-time validation failure; message is shown to the admin."""


def validate_endpoint_spec(spec: dict[str, Any]) -> None:
    if not SLUG_RE.match(spec.get("slug") or ""):
        raise ConfigError("slug must be lowercase alphanumeric with - or _ (2-99 chars).")
    if not SOURCE_REF_RE.match(spec.get("source_ref") or ""):
        raise ConfigError("source_ref must be a fully-qualified project.dataset.table_or_view.")
    if spec.get("source_type", "view") not in ("table", "view"):
        raise ConfigError("source_type must be 'table' or 'view'.")

    columns = spec.get("columns") or []
    if not columns:
        raise ConfigError("At least one column is required.")
    names = set()
    metric_aggs: dict[str, str] = {}
    for col in columns:
        name = col.get("column_name") or ""
        if not IDENT_RE.match(name):
            raise ConfigError(f"Invalid column name {name!r}.")
        if name in names:
            raise ConfigError(f"Duplicate column {name!r}.")
        names.add(name)
        role = col.get("role")
        if role not in ROLES:
            raise ConfigError(f"Column {name!r}: role must be one of {sorted(ROLES)}.")
        agg = col.get("aggregation")
        if agg is not None and agg not in AGGREGATIONS:
            raise ConfigError(f"Column {name!r}: invalid aggregation {agg!r}.")
        for op in col.get("allowed_operators") or []:
            if op not in VALID_OPERATORS:
                raise ConfigError(f"Column {name!r}: invalid operator {op!r}.")
        if role == "metric" and not col.get("is_calculated"):
            if not agg:
                raise ConfigError(f"Metric column {name!r} requires an aggregation.")
            metric_aggs[name] = agg
        if role != "metric" and (col.get("is_calculated") or col.get("calculation_expression")):
            raise ConfigError(f"Only metric columns can be calculated ({name!r}).")

    # Calculated metrics: controlled expression language, validated at save time
    # with the parse error surfaced (Section 2.2).
    for col in columns:
        if col.get("role") == "metric" and col.get("is_calculated"):
            expr = col.get("calculation_expression") or ""
            try:
                validate_expression(expr, metric_aggs)
            except ExpressionError as exc:
                raise ConfigError(
                    f"Calculated metric {col['column_name']!r}: {exc}"
                ) from exc

    # Date config (Section 3.1)
    no_date = bool(spec.get("no_date_column"))
    date_column = spec.get("date_column")
    if no_date:
        if date_column:
            raise ConfigError("no_date_column endpoints must not set date_column.")
    else:
        if not date_column:
            raise ConfigError(
                "date_column is required (or explicitly set no_date_column=true, "
                "which applies a stricter bytes ceiling)."
            )
        date_cols = [c for c in columns if c.get("role") == "date"]
        if len(date_cols) != 1 or date_cols[0]["column_name"] != date_column:
            raise ConfigError("Exactly one column with role 'date' matching date_column is required.")
        if spec.get("date_column_type") not in ("date", "timestamp"):
            raise ConfigError("date_column_type must be 'date' or 'timestamp'.")
        try:
            ZoneInfo(spec.get("timezone") or "Europe/Amsterdam")
        except Exception:
            raise ConfigError(f"Unknown timezone {spec.get('timezone')!r}.")

    for field, minimum in (
        ("default_lookback_days", 1), ("max_date_span_days", 1),
        ("default_limit", 1), ("max_limit", 1),
    ):
        value = spec.get(field)
        if value is not None and (not isinstance(value, int) or value < minimum):
            raise ConfigError(f"{field} must be a positive integer.")

    # Default filters (Section 2.9): validated exactly like caller input.
    defaults = spec.get("default_filters") or []
    fake_cols = {
        c["column_name"]: EndpointColumn(
            column_name=c["column_name"], role=c["role"],
            data_type=c.get("data_type"), allowed_operators=c.get("allowed_operators"),
        )
        for c in columns
    }
    seen_default_cols = set()
    for f in defaults:
        try:
            validate_filter(
                FilterSpec(column=f["column"], operator=f["operator"], value=f.get("value")),
                fake_cols, origin="default",
            )
        except ApiError as exc:
            raise ConfigError(f"default_filters: {exc.message}") from exc
        except KeyError as exc:
            raise ConfigError(f"default_filters entries need column/operator/value ({exc}).") from exc
        if f["column"] in seen_default_cols:
            raise ConfigError(f"default_filters: only one default per column ({f['column']!r}).")
        seen_default_cols.add(f["column"])


def _endpoint_snapshot(endpoint: Endpoint) -> dict[str, Any]:
    snap = {f: getattr(endpoint, f) for f in _ENDPOINT_FIELDS}
    snap["columns"] = [
        {
            "column_name": c.column_name, "role": c.role, "data_type": c.data_type,
            "aggregation": c.aggregation, "is_calculated": c.is_calculated,
            "calculation_expression": c.calculation_expression,
            "allowed_operators": c.allowed_operators,
        }
        for c in sorted(endpoint.columns, key=lambda c: c.column_name)
    ]
    return snap


def _diff(before: dict | None, after: dict | None) -> dict[str, Any]:
    before, after = before or {}, after or {}
    changed = {}
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            changed[key] = {"before": before.get(key), "after": after.get(key)}
    return changed


def create_endpoint(db: Session, spec: dict[str, Any], actor_user_id: int | None = None) -> Endpoint:
    validate_endpoint_spec(spec)
    if db.scalar(select(Endpoint).where(Endpoint.slug == spec["slug"])):
        raise ConfigError(f"An endpoint with slug {spec['slug']!r} already exists.")
    endpoint = Endpoint(
        **{f: spec[f] for f in _ENDPOINT_FIELDS if f in spec and f != "status"},
        status="draft",
    )
    endpoint.columns = [
        EndpointColumn(
            column_name=c["column_name"], role=c["role"],
            display_name=c.get("display_name"), description=c.get("description"),
            data_type=c.get("data_type"), aggregation=c.get("aggregation"),
            is_calculated=bool(c.get("is_calculated")),
            calculation_expression=c.get("calculation_expression"),
            allowed_operators=c.get("allowed_operators"),
        )
        for c in spec["columns"]
    ]
    db.add(endpoint)
    db.flush()
    record_audit(db, actor_user_id, "endpoint.create", "endpoint", endpoint.id,
                 _diff(None, _endpoint_snapshot(endpoint)))
    db.commit()
    return endpoint


def update_endpoint(
    db: Session, slug: str, spec: dict[str, Any], actor_user_id: int | None = None
) -> Endpoint:
    endpoint = db.scalar(
        select(Endpoint).options(selectinload(Endpoint.columns)).where(Endpoint.slug == slug)
    )
    if endpoint is None:
        raise ConfigError(f"No endpoint {slug!r}.")
    validate_endpoint_spec(spec)
    before = _endpoint_snapshot(endpoint)
    for f in _ENDPOINT_FIELDS:
        if f in spec and f != "status":
            setattr(endpoint, f, spec[f])
    endpoint.columns.clear()
    db.flush()
    for c in spec["columns"]:
        endpoint.columns.append(
            EndpointColumn(
                column_name=c["column_name"], role=c["role"],
                display_name=c.get("display_name"), description=c.get("description"),
                data_type=c.get("data_type"), aggregation=c.get("aggregation"),
                is_calculated=bool(c.get("is_calculated")),
                calculation_expression=c.get("calculation_expression"),
                allowed_operators=c.get("allowed_operators"),
            )
        )
    endpoint.version += 1  # no compat semantics; useful in logs/support (2.5)
    record_audit(db, actor_user_id, "endpoint.update", "endpoint", endpoint.id,
                 _diff(before, _endpoint_snapshot(endpoint)))
    db.commit()
    return endpoint


def set_endpoint_status(
    db: Session, slug: str, status: str, actor_user_id: int | None = None
) -> Endpoint:
    if status not in ("draft", "published", "archived", "degraded"):
        raise ConfigError(f"Invalid status {status!r}.")
    endpoint = db.scalar(select(Endpoint).where(Endpoint.slug == slug))
    if endpoint is None:
        raise ConfigError(f"No endpoint {slug!r}.")
    old = endpoint.status
    endpoint.status = status
    record_audit(db, actor_user_id, "endpoint.status", "endpoint", endpoint.id,
                 {"status": {"before": old, "after": status}})
    db.commit()
    return endpoint
