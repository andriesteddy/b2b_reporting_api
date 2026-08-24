"""Read models for the user portal — everything scoped to one user.

Every function here takes the caller's user id and filters by it. Scoping lives
in one place so no screen can accidentally widen it.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models import ApiKey, Endpoint, EndpointGrant, Quota, QuotaCounter, UsageLog, utcnow


def my_keys(db: Session, user_id: int, include_revoked: bool = True) -> list[ApiKey]:
    stmt = select(ApiKey).where(ApiKey.user_id == user_id).order_by(ApiKey.created_at.desc())
    if not include_revoked:
        stmt = stmt.where(ApiKey.revoked_at.is_(None))
    return list(db.scalars(stmt))


def my_key(db: Session, user_id: int, key_id: str) -> ApiKey | None:
    """Ownership check and lookup in one step — never look a key up without it."""
    return db.scalar(
        select(ApiKey).where(ApiKey.key_id == key_id, ApiKey.user_id == user_id)
    )


def my_grants(db: Session, user_id: int) -> list[tuple[EndpointGrant, Endpoint, ApiKey]]:
    rows = db.execute(
        select(EndpointGrant, Endpoint, ApiKey)
        .join(ApiKey, ApiKey.id == EndpointGrant.api_key_id)
        .join(Endpoint, Endpoint.id == EndpointGrant.endpoint_id)
        .options(selectinload(Endpoint.columns))
        .where(ApiKey.user_id == user_id, ApiKey.revoked_at.is_(None))
        .order_by(Endpoint.slug)
    ).all()
    return [(g, e, k) for g, e, k in rows]


def my_endpoints(db: Session, user_id: int) -> list[dict[str, Any]]:
    """One entry per endpoint the user can reach, with the keys that reach it."""
    by_slug: dict[str, dict[str, Any]] = {}
    for grant, endpoint, key in my_grants(db, user_id):
        entry = by_slug.setdefault(
            endpoint.slug,
            # Not "keys": Jinja resolves `entry.keys` to the dict method.
            {"endpoint": endpoint, "api_keys": [], "grants": [], "sandbox_only": True},
        )
        entry["api_keys"].append(key)
        entry["grants"].append(grant)
        if not key.is_sandbox:
            entry["sandbox_only"] = False
    return list(by_slug.values())


def grant_for(db: Session, user_id: int, slug: str) -> tuple[EndpointGrant, Endpoint, ApiKey] | None:
    """The user's grant on one endpoint, preferring a non-sandbox key.

    Docs are rendered against a specific grant, and a live key's limits are the
    ones the reader cares about.
    """
    matches = [row for row in my_grants(db, user_id) if row[1].slug == slug]
    if not matches:
        return None
    matches.sort(key=lambda row: row[2].is_sandbox)
    return matches[0]


def quota_and_usage(db: Session, api_key_id: int) -> tuple[Quota | None, QuotaCounter | None]:
    quota = db.scalar(select(Quota).where(Quota.api_key_id == api_key_id))
    counter = db.scalar(
        select(QuotaCounter).where(
            QuotaCounter.api_key_id == api_key_id, QuotaCounter.day == utcnow().date()
        )
    )
    return quota, counter


def my_usage(db: Session, user_id: int, limit: int = 50) -> list[dict[str, Any]]:
    rows = db.execute(
        select(UsageLog, Endpoint.slug, ApiKey.key_id)
        .join(ApiKey, ApiKey.id == UsageLog.api_key_id)
        .outerjoin(Endpoint, Endpoint.id == UsageLog.endpoint_id)
        .where(ApiKey.user_id == user_id)
        .order_by(UsageLog.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "requested_at": log.requested_at,
            "endpoint": slug,
            "key_id": key_id,
            "status_code": log.status_code,
            "latency_ms": log.latency_ms,
            "bytes_scanned": log.bytes_scanned,
            "row_count_returned": log.row_count_returned,
            "error_code": log.error_code,
            "correlation_id": log.correlation_id,
        }
        for log, slug, key_id in rows
    ]
