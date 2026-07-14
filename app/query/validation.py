"""Request validation against the endpoint's stored config (brief 2.2, Section 6
steps 3, 4, 8). Every identifier that ends up in SQL comes from
endpoint_columns, never from the raw request body."""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from app.errors import ApiError, ErrorCode
from app.models import Endpoint, EndpointColumn
from app.query.schemas import FilterSpec, OrderBy, QueryRequest

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SOURCE_REF_RE = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9_$]+\.[A-Za-z0-9_$]+$")

VALID_OPERATORS = {"eq", "neq", "in", "between", "gt", "lt", "gte", "lte", "like"}
_SCALAR_OPERATORS = VALID_OPERATORS - {"in", "between"}

_BQ_TYPE_MAP = {
    "string": "STRING",
    "int64": "INT64",
    "integer": "INT64",
    "int": "INT64",
    "float": "FLOAT64",
    "float64": "FLOAT64",
    "numeric": "NUMERIC",
    "bool": "BOOL",
    "boolean": "BOOL",
    "date": "DATE",
    "timestamp": "TIMESTAMP",
    "datetime": "DATETIME",
}


def bq_param_type(data_type: str | None) -> str:
    return _BQ_TYPE_MAP.get((data_type or "").lower(), "STRING")


def coerce_value(value, bq_type: str):
    if bq_type == "DATE" and isinstance(value, str):
        try:
            return dt.date.fromisoformat(value)
        except ValueError:
            raise ApiError(ErrorCode.INVALID_REQUEST, f"Invalid date value {value!r} (expected YYYY-MM-DD).")
    if not isinstance(value, (str, int, float, bool)) and value is not None:
        raise ApiError(ErrorCode.INVALID_REQUEST, f"Filter value {value!r} must be a scalar.")
    return value


@dataclass
class ValidatedFilter:
    column: EndpointColumn
    operator: str
    value: object
    origin: str  # caller | default | mandatory


@dataclass
class ValidatedRequest:
    dimensions: list[EndpointColumn]
    metrics: list[EndpointColumn]
    filters: list[ValidatedFilter]
    order_by: list[OrderBy]
    limit: int
    applied_default_filters: list[dict] = field(default_factory=list)


def _column_index(endpoint: Endpoint) -> dict[str, EndpointColumn]:
    return {c.column_name: c for c in endpoint.columns}


def validate_filter(
    spec: FilterSpec, columns: dict[str, EndpointColumn], origin: str
) -> ValidatedFilter:
    col = columns.get(spec.column)
    if col is None:
        raise ApiError(
            ErrorCode.INVALID_COLUMN,
            f"Unknown filter column {spec.column!r} for this endpoint.",
            {"column": spec.column},
        )
    if col.role == "metric":
        raise ApiError(
            ErrorCode.INVALID_COLUMN,
            f"Column {spec.column!r} is a metric; filtering on aggregated metric "
            "values (HAVING) is not supported in v1.",
            {"column": spec.column},
        )
    if col.role == "date":
        raise ApiError(
            ErrorCode.INVALID_COLUMN,
            f"Column {spec.column!r} is the date column; use date_range instead of a filter.",
            {"column": spec.column},
        )
    if spec.operator not in VALID_OPERATORS:
        raise ApiError(
            ErrorCode.INVALID_OPERATOR,
            f"Unknown operator {spec.operator!r}.",
            {"column": spec.column, "operator": spec.operator},
        )
    allowed = col.allowed_operators or []
    if spec.operator not in allowed:
        raise ApiError(
            ErrorCode.INVALID_OPERATOR,
            f"Operator {spec.operator!r} is not allowed on column {spec.column!r}. "
            f"Allowed: {', '.join(allowed) or 'none'}.",
            {"column": spec.column, "operator": spec.operator},
        )
    bq_type = bq_param_type(col.data_type)
    value = spec.value
    if spec.operator == "in":
        if not isinstance(value, list) or not value:
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"Operator 'in' on {spec.column!r} requires a non-empty list value.",
            )
        value = [coerce_value(v, bq_type) for v in value]
    elif spec.operator == "between":
        if not isinstance(value, list) or len(value) != 2:
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"Operator 'between' on {spec.column!r} requires a two-element list value.",
            )
        value = [coerce_value(v, bq_type) for v in value]
    else:
        if isinstance(value, list):
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"Operator {spec.operator!r} on {spec.column!r} requires a scalar value.",
            )
        value = coerce_value(value, bq_type)
    return ValidatedFilter(column=col, operator=spec.operator, value=value, origin=origin)


def validate_request(endpoint: Endpoint, req: QueryRequest) -> ValidatedRequest:
    columns = _column_index(endpoint)
    for col in columns.values():
        # Belt and braces: identifiers were validated at save time too.
        if not IDENT_RE.match(col.column_name):
            raise ApiError(ErrorCode.INTERNAL_ERROR, "Endpoint configuration contains an invalid column name.")

    # Metrics (at least one; dimensions-only rejected in v1)
    if not req.metrics:
        raise ApiError(ErrorCode.MISSING_METRICS, "At least one metric is required.")
    metrics: list[EndpointColumn] = []
    for name in req.metrics:
        col = columns.get(name)
        if col is None or col.role != "metric":
            raise ApiError(
                ErrorCode.INVALID_COLUMN,
                f"Unknown metric {name!r} for this endpoint.",
                {"column": name},
            )
        metrics.append(col)

    dimensions: list[EndpointColumn] = []
    for name in req.dimensions:
        col = columns.get(name)
        if col is None or col.role != "dimension":
            raise ApiError(
                ErrorCode.INVALID_COLUMN,
                f"Unknown dimension {name!r} for this endpoint.",
                {"column": name},
            )
        dimensions.append(col)

    filters = [validate_filter(f, columns, origin="caller") for f in req.filters]

    # order_by columns must be among the requested dimensions/metrics
    selectable = {c.column_name for c in dimensions} | {c.column_name for c in metrics}
    for ob in req.order_by:
        if ob.column not in selectable:
            raise ApiError(
                ErrorCode.INVALID_COLUMN,
                f"order_by column {ob.column!r} must be among the requested dimensions/metrics.",
                {"column": ob.column},
            )

    # Limit (Section 3.2): default if absent, hard-capped at max_limit.
    limit = req.limit if req.limit is not None else endpoint.default_limit
    if limit > endpoint.max_limit:
        raise ApiError(
            ErrorCode.LIMIT_EXCEEDED,
            f"limit {limit} exceeds this endpoint's maximum of {endpoint.max_limit}.",
            {"limit": limit, "max_limit": endpoint.max_limit},
        )

    return ValidatedRequest(
        dimensions=dimensions, metrics=metrics, filters=filters, order_by=list(req.order_by), limit=limit
    )


def apply_default_and_mandatory_filters(
    endpoint: Endpoint,
    validated: ValidatedRequest,
    mandatory_filters: list[dict] | None,
) -> ValidatedRequest:
    """Sections 2.8/2.9. Default filters apply only for columns the caller did
    not filter on; mandatory (grant) filters ALWAYS apply, ANDed after caller
    filters, never dropped."""
    columns = _column_index(endpoint)
    caller_filtered = {f.column.column_name for f in validated.filters if f.origin == "caller"}

    applied_defaults: list[dict] = []
    for spec in endpoint.default_filters or []:
        if spec["column"] in caller_filtered:
            continue  # caller's filter replaces the default entirely
        vf = validate_filter(
            FilterSpec(column=spec["column"], operator=spec["operator"], value=spec.get("value")),
            columns,
            origin="default",
        )
        validated.filters.append(vf)
        applied_defaults.append(
            {"column": spec["column"], "operator": spec["operator"], "value": spec.get("value")}
        )

    for spec in mandatory_filters or []:
        vf = validate_filter(
            FilterSpec(column=spec["column"], operator=spec["operator"], value=spec.get("value")),
            columns,
            origin="mandatory",
        )
        validated.filters.append(vf)

    validated.applied_default_filters = applied_defaults
    return validated
