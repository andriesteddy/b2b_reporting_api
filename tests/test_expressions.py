import pytest

from app.query.expressions import (
    ExpressionError,
    compile_expression,
    parse_expression,
    validate_expression,
)

AGGS = {"clicks": "sum", "impressions": "sum", "sessions": "sum", "users": "count_distinct"}


def test_division_becomes_safe_divide():
    sql = compile_expression("clicks / impressions", AGGS)
    assert sql == "SAFE_DIVIDE(SUM(`clicks`), SUM(`impressions`))"


def test_nested_arithmetic_and_precedence():
    sql = compile_expression("(clicks + sessions) * 2", AGGS)
    assert sql == "((SUM(`clicks`) + SUM(`sessions`)) * 2)"


def test_aggregation_wrapping_respects_column_config():
    sql = compile_expression("users", AGGS)
    assert sql == "COUNT(DISTINCT `users`)"


def test_case_when_with_comparison():
    sql = compile_expression("CASE WHEN sessions > 0 THEN clicks / sessions ELSE 0 END", AGGS)
    assert sql == (
        "CASE WHEN (SUM(`sessions`) > 0) "
        "THEN SAFE_DIVIDE(SUM(`clicks`), SUM(`sessions`)) ELSE 0 END"
    )


def test_allowed_functions():
    sql = compile_expression("COALESCE(NULLIF(clicks, 0), 1)", AGGS)
    assert sql == "COALESCE(NULLIF(SUM(`clicks`), 0), 1)"


def test_safe_divide_function_direct():
    sql = compile_expression("SAFE_DIVIDE(clicks, impressions)", AGGS)
    assert sql == "SAFE_DIVIDE(SUM(`clicks`), SUM(`impressions`))"


def test_unknown_identifier_rejected():
    with pytest.raises(ExpressionError, match="does not resolve"):
        validate_expression("revenue / clicks", AGGS)


def test_disallowed_function_rejected():
    with pytest.raises(ExpressionError, match="not allowed"):
        validate_expression("CONCAT(clicks, impressions)", AGGS)


def test_free_sql_rejected():
    with pytest.raises(ExpressionError):
        parse_expression("clicks; DROP TABLE users")
    with pytest.raises(ExpressionError):
        parse_expression("(SELECT 1)")


def test_empty_expression_rejected():
    with pytest.raises(ExpressionError, match="empty"):
        parse_expression("   ")


def test_trailing_garbage_rejected():
    with pytest.raises(ExpressionError, match="trailing"):
        parse_expression("clicks impressions")


def test_string_literal_quotes_stay_doubled():
    sql = compile_expression("CASE WHEN clicks > 0 THEN 'a''b' ELSE 'x' END", {"clicks": "sum"})
    assert "'a''b'" in sql
