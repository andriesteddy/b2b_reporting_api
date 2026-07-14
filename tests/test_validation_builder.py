import datetime as dt

import pytest

from app.errors import ApiError, ErrorCode
from app.query.builder import build_query
from app.query.dates import compile_date_predicate
from app.query.schemas import DateRange, FilterSpec, OrderBy, QueryRequest
from app.query.validation import apply_default_and_mandatory_filters, validate_request


def _validated(endpoint, req, mandatory=None):
    v = validate_request(endpoint, req)
    return apply_default_and_mandatory_filters(endpoint, v, mandatory)


def test_unknown_metric_names_offending_column(endpoint):
    with pytest.raises(ApiError) as exc:
        validate_request(endpoint, QueryRequest(metrics=["revenue"]))
    assert exc.value.code == ErrorCode.INVALID_COLUMN
    assert "revenue" in exc.value.message


def test_missing_metrics_rejected(endpoint):
    with pytest.raises(ApiError) as exc:
        validate_request(endpoint, QueryRequest(dimensions=["country"]))
    assert exc.value.code == ErrorCode.MISSING_METRICS


def test_filter_on_metric_rejected_as_having(endpoint):
    with pytest.raises(ApiError) as exc:
        validate_request(endpoint, QueryRequest(
            metrics=["sessions"],
            filters=[FilterSpec(column="sessions", operator="gt", value=10)],
        ))
    assert "HAVING" in exc.value.message


def test_operator_not_in_allowlist(endpoint):
    with pytest.raises(ApiError) as exc:
        validate_request(endpoint, QueryRequest(
            metrics=["sessions"],
            filters=[FilterSpec(column="country", operator="like", value="N%")],
        ))
    assert exc.value.code == ErrorCode.INVALID_OPERATOR


def test_limit_above_max_rejected(endpoint):
    with pytest.raises(ApiError) as exc:
        validate_request(endpoint, QueryRequest(metrics=["sessions"], limit=999999))
    assert exc.value.code == ErrorCode.LIMIT_EXCEEDED


def test_default_limit_applied(endpoint):
    v = validate_request(endpoint, QueryRequest(metrics=["sessions"]))
    assert v.limit == endpoint.default_limit


def test_order_by_must_be_selected(endpoint):
    with pytest.raises(ApiError):
        validate_request(endpoint, QueryRequest(
            metrics=["sessions"], order_by=[OrderBy(column="country", direction="desc")]
        ))


def test_in_operator_requires_nonempty_list(endpoint):
    with pytest.raises(ApiError):
        validate_request(endpoint, QueryRequest(
            metrics=["sessions"],
            filters=[FilterSpec(column="country", operator="in", value=[])],
        ))


def test_default_filter_applied_when_column_untouched(endpoint):
    v = _validated(endpoint, QueryRequest(metrics=["sessions"]))
    assert v.applied_default_filters == [
        {"column": "device_type", "operator": "eq", "value": "desktop"}
    ]
    assert any(f.origin == "default" for f in v.filters)


def test_caller_filter_replaces_default_entirely(endpoint):
    v = _validated(endpoint, QueryRequest(
        metrics=["sessions"],
        filters=[FilterSpec(column="device_type", operator="eq", value="mobile")],
    ))
    assert v.applied_default_filters == []
    assert [f for f in v.filters if f.origin == "default"] == []


def test_mandatory_filter_always_applied_even_with_caller_filter_on_same_column(endpoint):
    v = _validated(
        endpoint,
        QueryRequest(metrics=["sessions"],
                     filters=[FilterSpec(column="brand", operator="eq", value="nrc")]),
        mandatory=[{"column": "brand", "operator": "eq", "value": "metro"}],
    )
    brand_filters = [f for f in v.filters if f.column.column_name == "brand"]
    assert {f.origin for f in brand_filters} == {"caller", "mandatory"}


def _build(endpoint, req, mandatory=None):
    v = _validated(endpoint, req, mandatory)
    predicate = compile_date_predicate(
        endpoint.date_column, endpoint.date_column_type, endpoint.timezone,
        dt.date(2026, 6, 1), dt.date(2026, 6, 30),
    )
    return build_query(endpoint, v, predicate)


def test_sql_is_fully_parameterized(endpoint):
    built = _build(endpoint, QueryRequest(
        dimensions=["country"], metrics=["sessions", "pages_per_session"],
        filters=[FilterSpec(column="country", operator="in", value=["NL", "BE"])],
        order_by=[OrderBy(column="sessions", direction="desc")],
        limit=100,
    ))
    assert "NL" not in built.sql and "BE" not in built.sql  # values only as params
    assert "IN UNNEST(@" in built.sql
    assert "SAFE_DIVIDE(SUM(`pageviews`), SUM(`sessions`))" in built.sql
    assert "FROM `mh-project.analytics.web_stats_view`" in built.sql
    assert "GROUP BY `country`" in built.sql
    assert "ORDER BY `sessions` DESC" in built.sql
    assert built.sql.endswith("LIMIT 100")
    in_param = [p for p in built.params if p.array]
    assert in_param and in_param[0].value == ["NL", "BE"]


def test_metrics_only_query_has_no_group_by(endpoint):
    built = _build(endpoint, QueryRequest(metrics=["sessions"]))
    assert "GROUP BY" not in built.sql


def test_mandatory_filter_present_in_sql(endpoint):
    built = _build(endpoint, QueryRequest(metrics=["sessions"]),
                   mandatory=[{"column": "brand", "operator": "eq", "value": "metro"}])
    assert "`brand` = @" in built.sql
    assert "metro" not in built.sql
    assert any(p.value == "metro" for p in built.params)


def test_date_predicate_included(endpoint):
    built = _build(endpoint, QueryRequest(metrics=["sessions"],
                                          date_range=DateRange(start=dt.date(2026, 6, 1),
                                                               end=dt.date(2026, 6, 30))))
    assert "`event_date` >= @dr_start AND `event_date` <= @dr_end" in built.sql
