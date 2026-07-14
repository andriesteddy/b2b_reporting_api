"""Safe-by-construction SQL generation (brief 2.2).

- Filter values are always BigQuery query parameters, never concatenated.
- Identifiers (columns, source ref) come exclusively from stored config and are
  regex-checked before quoting (belt and braces on top of save-time checks).
- Calculated metrics are expanded through the controlled expression compiler.
- The date predicate is a bare-column comparison so pruning can push down
  through views (Section 3).
"""
from __future__ import annotations

from dataclasses import dataclass

from app.errors import ApiError, ErrorCode
from app.models import Endpoint, EndpointColumn
from app.query.dates import CompiledDateRange
from app.query.executor import QueryParam
from app.query.expressions import ExpressionError, compile_expression
from app.query.validation import (
    IDENT_RE,
    SOURCE_REF_RE,
    ValidatedFilter,
    ValidatedRequest,
    bq_param_type,
)

_AGG_SQL = {
    "sum": "SUM({col})",
    "avg": "AVG({col})",
    "count": "COUNT({col})",
    "count_distinct": "COUNT(DISTINCT {col})",
    "min": "MIN({col})",
    "max": "MAX({col})",
}

_FILTER_SQL = {
    "eq": "{col} = @{p}",
    "neq": "{col} != @{p}",
    "gt": "{col} > @{p}",
    "gte": "{col} >= @{p}",
    "lt": "{col} < @{p}",
    "lte": "{col} <= @{p}",
    "like": "{col} LIKE @{p}",
}


@dataclass
class BuiltQuery:
    sql: str
    params: list[QueryParam]


def _quote_ident(name: str) -> str:
    if not IDENT_RE.match(name):
        raise ApiError(ErrorCode.INTERNAL_ERROR, "Invalid identifier in endpoint configuration.")
    return f"`{name}`"


def _quote_source_ref(source_ref: str) -> str:
    if not SOURCE_REF_RE.match(source_ref):
        raise ApiError(ErrorCode.INTERNAL_ERROR, "Invalid source reference in endpoint configuration.")
    return f"`{source_ref}`"


def _metric_sql(col: EndpointColumn, metric_aggregations: dict[str, str]) -> str:
    if col.is_calculated:
        try:
            expr = compile_expression(col.calculation_expression or "", metric_aggregations)
        except ExpressionError as exc:
            # Config went bad after save-time validation (drift); never leak SQL.
            raise ApiError(
                ErrorCode.INTERNAL_ERROR,
                f"Calculated metric {col.column_name!r} failed to compile.",
                {"column": col.column_name},
            ) from exc
        return f"{expr} AS {_quote_ident(col.column_name)}"
    if not col.aggregation or col.aggregation not in _AGG_SQL:
        raise ApiError(
            ErrorCode.INTERNAL_ERROR,
            f"Metric {col.column_name!r} has no valid aggregation configured.",
            {"column": col.column_name},
        )
    agg = _AGG_SQL[col.aggregation].format(col=_quote_ident(col.column_name))
    return f"{agg} AS {_quote_ident(col.column_name)}"


def _compile_filter(f: ValidatedFilter, idx: int) -> tuple[str, list[QueryParam]]:
    col_sql = _quote_ident(f.column.column_name)
    bq_type = bq_param_type(f.column.data_type)
    pname = f"f{idx}"
    if f.operator == "in":
        return f"{col_sql} IN UNNEST(@{pname})", [QueryParam(pname, bq_type, f.value, array=True)]
    if f.operator == "between":
        lo, hi = f.value  # validated as two-element list
        return (
            f"{col_sql} BETWEEN @{pname}_lo AND @{pname}_hi",
            [QueryParam(f"{pname}_lo", bq_type, lo), QueryParam(f"{pname}_hi", bq_type, hi)],
        )
    template = _FILTER_SQL[f.operator]
    return template.format(col=col_sql, p=pname), [QueryParam(pname, bq_type, f.value)]


def build_query(
    endpoint: Endpoint,
    validated: ValidatedRequest,
    date_predicate: CompiledDateRange | None,
) -> BuiltQuery:
    metric_aggregations = {
        c.column_name: (c.aggregation or "")
        for c in endpoint.columns
        if c.role == "metric" and not c.is_calculated
    }

    select_parts = [_quote_ident(d.column_name) for d in validated.dimensions]
    select_parts += [_metric_sql(m, metric_aggregations) for m in validated.metrics]

    where_parts: list[str] = []
    params: list[QueryParam] = []
    if date_predicate is not None:
        where_parts.append(date_predicate.sql)
        params.extend(date_predicate.params)

    # Precedence (2.8/2.9): mandatory > caller > default — all are ANDed, and
    # the ordering below is cosmetic (mandatory last so it reads as the outer
    # constraint); a mandatory filter is never dropped.
    ordered = sorted(
        validated.filters, key=lambda f: {"default": 0, "caller": 1, "mandatory": 2}[f.origin]
    )
    for i, f in enumerate(ordered):
        frag, fparams = _compile_filter(f, i)
        where_parts.append(frag)
        params.extend(fparams)

    sql = f"SELECT {', '.join(select_parts)}\nFROM {_quote_source_ref(endpoint.source_ref)}"
    if where_parts:
        sql += "\nWHERE " + "\n  AND ".join(where_parts)
    if validated.dimensions:
        sql += "\nGROUP BY " + ", ".join(_quote_ident(d.column_name) for d in validated.dimensions)
    if validated.order_by:
        clauses = []
        for ob in validated.order_by:
            direction = "DESC" if ob.direction == "desc" else "ASC"
            clauses.append(f"{_quote_ident(ob.column)} {direction}")
        sql += "\nORDER BY " + ", ".join(clauses)
    sql += f"\nLIMIT {int(validated.limit)}"
    return BuiltQuery(sql=sql, params=params)
