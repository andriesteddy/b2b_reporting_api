"""Date range enforcement and compilation (brief Sections 2.4, 3.2).

- start/end are inclusive calendar dates.
- DATE columns compile to `col >= @start AND col <= @end` (DATE params).
- TIMESTAMP columns compile to half-open UTC instants computed in the
  endpoint's configured timezone: `col >= @start_ts AND col < @end_ts`.
- The predicate is ALWAYS a bare-column comparison (no function wrapped around
  the column) so partition pruning can push down through views.
- If the caller omits the range, the endpoint default lookback applies:
  end = today in the endpoint timezone, start = end - (lookback_days - 1),
  i.e. exactly lookback_days inclusive calendar days.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from app.errors import ApiError, ErrorCode
from app.query.executor import QueryParam
from app.query.schemas import DateRange


@dataclass
class CompiledDateRange:
    sql: str  # predicate fragment
    params: list[QueryParam]
    start: dt.date
    end: dt.date


def resolve_date_range(
    requested: DateRange | None,
    *,
    no_date_column: bool,
    default_lookback_days: int,
    max_date_span_days: int,
    timezone: str,
    today: dt.date | None = None,
) -> tuple[dt.date, dt.date] | None:
    if no_date_column:
        if requested is not None:
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                "This endpoint has no date column; date_range is not accepted.",
            )
        return None
    if requested is None:
        end = today or dt.datetime.now(ZoneInfo(timezone)).date()
        start = end - dt.timedelta(days=default_lookback_days - 1)
    else:
        start, end = requested.start, requested.end
    if start > end:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            "date_range.start must be on or before date_range.end.",
            {"start": start.isoformat(), "end": end.isoformat()},
        )
    span = (end - start).days + 1
    if span > max_date_span_days:
        raise ApiError(
            ErrorCode.DATE_SPAN_EXCEEDED,
            f"Requested span of {span} days exceeds this endpoint's maximum of "
            f"{max_date_span_days} days.",
            {"span_days": span, "max_date_span_days": max_date_span_days},
        )
    return start, end


def compile_date_predicate(
    date_column: str,
    date_column_type: str,
    timezone: str,
    start: dt.date,
    end: dt.date,
) -> CompiledDateRange:
    col = f"`{date_column}`"
    if date_column_type == "timestamp":
        tz = ZoneInfo(timezone)
        start_ts = dt.datetime.combine(start, dt.time.min, tzinfo=tz).astimezone(dt.timezone.utc)
        end_ts = dt.datetime.combine(end + dt.timedelta(days=1), dt.time.min, tzinfo=tz).astimezone(
            dt.timezone.utc
        )
        return CompiledDateRange(
            sql=f"{col} >= @dr_start AND {col} < @dr_end",
            params=[
                QueryParam("dr_start", "TIMESTAMP", start_ts),
                QueryParam("dr_end", "TIMESTAMP", end_ts),
            ],
            start=start,
            end=end,
        )
    return CompiledDateRange(
        sql=f"{col} >= @dr_start AND {col} <= @dr_end",
        params=[QueryParam("dr_start", "DATE", start), QueryParam("dr_end", "DATE", end)],
        start=start,
        end=end,
    )
