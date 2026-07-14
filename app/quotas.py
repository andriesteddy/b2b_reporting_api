"""Quotas and burst rate limiting without Redis (brief Section 6a).

Cloud Run autoscales, so counters live in Postgres:
- Daily quota: atomic UPSERT on quota_counters (PK api_key_id, day), checked in
  the same transaction before the BigQuery dry run.
- Burst limit: fixed-window per-minute counter in rate_counters.

Everything is behind this module's functions so counters can move to
Memorystore in Phase 6 without touching the pipeline.
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import ApiError, ErrorCode
from app.models import Quota, QuotaCounter, RateCounter, utcnow


def _upsert_increment(db: Session, model, key_values: dict, counter: str, amount: int) -> int:
    """Atomically increment a counter column, returning the new value.

    Uses ON CONFLICT DO UPDATE (supported by both Postgres and SQLite, which
    the tests run on).
    """
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert

    table = model.__table__
    stmt = insert(table).values(**key_values, **{counter: amount})
    stmt = stmt.on_conflict_do_update(
        index_elements=[c.name for c in table.primary_key.columns],
        set_={counter: getattr(table.c, counter) + amount},
    ).returning(getattr(table.c, counter))
    return int(db.execute(stmt).scalar_one())


def get_or_create_quota(db: Session, api_key_id: int, settings: Settings) -> Quota:
    quota = db.scalar(select(Quota).where(Quota.api_key_id == api_key_id))
    if quota is None:
        quota = Quota(
            api_key_id=api_key_id,
            max_calls_per_day=settings.default_max_calls_per_day,
            max_bytes_scanned_per_day=settings.default_max_bytes_scanned_per_day,
        )
        db.add(quota)
        db.flush()
    return quota


def check_and_count_call(db: Session, api_key_id: int, settings: Settings) -> None:
    """Burst rate limit + daily call quota, counted before the dry run.

    Raises rate_limited / quota_exceeded. The increment itself is kept even on
    rejection (a rejected call is still a call)."""
    now = utcnow()
    window = now.replace(second=0, microsecond=0)
    burst_calls = _upsert_increment(
        db, RateCounter, {"api_key_id": api_key_id, "window_start": window}, "calls", 1
    )
    quota = get_or_create_quota(db, api_key_id, settings)
    day = now.date()  # window resets at UTC midnight (Section 4)
    calls = _upsert_increment(
        db, QuotaCounter, {"api_key_id": api_key_id, "day": day}, "calls", 1
    )
    bytes_so_far = db.scalar(
        select(QuotaCounter.bytes_scanned).where(
            QuotaCounter.api_key_id == api_key_id, QuotaCounter.day == day
        )
    )
    # Commit the increments now so a rejection below (which triggers a rollback
    # upstream) still counts the call.
    db.commit()

    if burst_calls > settings.burst_calls_per_minute:
        raise ApiError(
            ErrorCode.RATE_LIMITED,
            f"Rate limit of {settings.burst_calls_per_minute} calls/minute exceeded.",
            {"retry_after_seconds": 60 - now.second},
        )
    if calls > quota.max_calls_per_day:
        raise ApiError(
            ErrorCode.QUOTA_EXCEEDED,
            f"Daily quota of {quota.max_calls_per_day} calls exceeded.",
            {"quota": "calls_per_day", "limit": quota.max_calls_per_day},
        )
    if bytes_so_far is not None and bytes_so_far >= quota.max_bytes_scanned_per_day:
        raise ApiError(
            ErrorCode.QUOTA_EXCEEDED,
            "Daily bytes-scanned quota exceeded.",
            {"quota": "bytes_scanned_per_day", "limit": quota.max_bytes_scanned_per_day},
        )


def add_bytes_scanned(db: Session, api_key_id: int, amount: int) -> None:
    if amount <= 0:
        return
    day = utcnow().date()
    _upsert_increment(
        db, QuotaCounter, {"api_key_id": api_key_id, "day": day}, "bytes_scanned", amount
    )


def cleanup_rate_counters(db: Session, older_than_minutes: int = 60) -> int:
    """Housekeeping for the per-minute rows; call from the scheduled jobs."""
    cutoff = utcnow() - dt.timedelta(minutes=older_than_minutes)
    result = db.query(RateCounter).filter(RateCounter.window_start < cutoff).delete()
    return int(result)
