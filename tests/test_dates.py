import datetime as dt

import pytest

from app.errors import ApiError, ErrorCode
from app.query.dates import compile_date_predicate, resolve_date_range
from app.query.schemas import DateRange

COMMON = dict(no_date_column=False, default_lookback_days=30, max_date_span_days=366,
              timezone="Europe/Amsterdam")


def test_default_lookback_is_exactly_n_inclusive_days():
    result = resolve_date_range(None, **COMMON, today=dt.date(2026, 7, 14))
    start, end = result
    assert end == dt.date(2026, 7, 14)
    assert (end - start).days + 1 == 30


def test_explicit_range_passes_through():
    result = resolve_date_range(
        DateRange(start=dt.date(2026, 6, 1), end=dt.date(2026, 6, 30)), **COMMON
    )
    assert result == (dt.date(2026, 6, 1), dt.date(2026, 6, 30))


def test_span_exceeded():
    with pytest.raises(ApiError) as exc:
        resolve_date_range(
            DateRange(start=dt.date(2024, 1, 1), end=dt.date(2026, 1, 1)), **COMMON
        )
    assert exc.value.code == ErrorCode.DATE_SPAN_EXCEEDED


def test_start_after_end_rejected():
    with pytest.raises(ApiError):
        resolve_date_range(
            DateRange(start=dt.date(2026, 6, 30), end=dt.date(2026, 6, 1)), **COMMON
        )


def test_no_date_column_rejects_date_range():
    with pytest.raises(ApiError):
        resolve_date_range(
            DateRange(start=dt.date(2026, 6, 1), end=dt.date(2026, 6, 2)),
            no_date_column=True, default_lookback_days=30, max_date_span_days=366,
            timezone="Europe/Amsterdam",
        )


def test_no_date_column_returns_none():
    assert resolve_date_range(None, no_date_column=True, default_lookback_days=30,
                              max_date_span_days=366, timezone="Europe/Amsterdam") is None


def test_date_column_predicate_is_bare_and_inclusive():
    compiled = compile_date_predicate("event_date", "date", "Europe/Amsterdam",
                                      dt.date(2026, 6, 1), dt.date(2026, 6, 30))
    assert compiled.sql == "`event_date` >= @dr_start AND `event_date` <= @dr_end"
    assert compiled.params[0].value == dt.date(2026, 6, 1)
    assert compiled.params[1].value == dt.date(2026, 6, 30)


def test_timestamp_predicate_compiles_to_half_open_utc_bounds():
    # June in Europe/Amsterdam is UTC+2 (CEST).
    compiled = compile_date_predicate("event_ts", "timestamp", "Europe/Amsterdam",
                                      dt.date(2026, 6, 1), dt.date(2026, 6, 30))
    assert compiled.sql == "`event_ts` >= @dr_start AND `event_ts` < @dr_end"
    start, end = compiled.params[0].value, compiled.params[1].value
    assert start == dt.datetime(2026, 5, 31, 22, 0, tzinfo=dt.timezone.utc)
    assert end == dt.datetime(2026, 6, 30, 22, 0, tzinfo=dt.timezone.utc)
