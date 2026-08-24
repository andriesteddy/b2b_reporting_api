"""Read models for the admin portal.

Plain SQLAlchemy aggregates over the operational tables — no BigQuery involved.
Kept apart from the routers so both the HTML views and the JSON API return the
same numbers.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, selectinload

from app.models import (
    ApiKey,
    AuditLog,
    Endpoint,
    EndpointGrant,
    Quota,
    QuotaCounter,
    UsageLog,
    User,
    utcnow,
)


def _page(stmt: Select, db: Session, limit: int, offset: int) -> list[Any]:
    return list(db.scalars(stmt.limit(limit).offset(offset)))


def list_endpoints(db: Session, status: str | None = None) -> list[Endpoint]:
    stmt = select(Endpoint).options(selectinload(Endpoint.columns)).order_by(Endpoint.slug)
    if status:
        stmt = stmt.where(Endpoint.status == status)
    return list(db.scalars(stmt))


def get_endpoint(db: Session, slug: str) -> Endpoint | None:
    return db.scalar(
        select(Endpoint).options(selectinload(Endpoint.columns)).where(Endpoint.slug == slug)
    )


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.email)))


def list_keys(db: Session, user_id: int | None = None) -> list[ApiKey]:
    stmt = select(ApiKey).options(selectinload(ApiKey.user)).order_by(ApiKey.created_at.desc())
    if user_id is not None:
        stmt = stmt.where(ApiKey.user_id == user_id)
    return list(db.scalars(stmt))


def key_by_key_id(db: Session, key_id: str) -> ApiKey | None:
    return db.scalar(
        select(ApiKey).options(selectinload(ApiKey.user)).where(ApiKey.key_id == key_id)
    )


def grants_for_key(db: Session, api_key_id: int) -> list[tuple[EndpointGrant, Endpoint]]:
    rows = db.execute(
        select(EndpointGrant, Endpoint)
        .join(Endpoint, Endpoint.id == EndpointGrant.endpoint_id)
        .where(EndpointGrant.api_key_id == api_key_id)
        .order_by(Endpoint.slug)
    ).all()
    return [(g, e) for g, e in rows]


def grants_for_endpoint(db: Session, endpoint_id: int) -> list[tuple[EndpointGrant, ApiKey, User]]:
    rows = db.execute(
        select(EndpointGrant, ApiKey, User)
        .join(ApiKey, ApiKey.id == EndpointGrant.api_key_id)
        .join(User, User.id == ApiKey.user_id)
        .where(EndpointGrant.endpoint_id == endpoint_id)
        .order_by(User.email)
    ).all()
    return [(g, k, u) for g, k, u in rows]


def quota_for_key(db: Session, api_key_id: int) -> Quota | None:
    return db.scalar(select(Quota).where(Quota.api_key_id == api_key_id))


def today_usage(db: Session, api_key_id: int) -> QuotaCounter | None:
    return db.scalar(
        select(QuotaCounter).where(
            QuotaCounter.api_key_id == api_key_id, QuotaCounter.day == utcnow().date()
        )
    )


def recent_audit(db: Session, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    rows = db.execute(
        select(AuditLog, User.email)
        .outerjoin(User, User.id == AuditLog.actor_user_id)
        .order_by(AuditLog.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        {
            "id": entry.id,
            "created_at": entry.created_at,
            "actor": actor_email or "system/cli",
            "action": entry.action,
            "target_type": entry.target_type,
            "target_id": entry.target_id,
            "diff": entry.diff,
        }
        for entry, actor_email in rows
    ]


def recent_usage(
    db: Session,
    limit: int = 100,
    offset: int = 0,
    endpoint_id: int | None = None,
    api_key_id: int | None = None,
    errors_only: bool = False,
) -> list[dict[str, Any]]:
    stmt = (
        select(UsageLog, Endpoint.slug, ApiKey.key_id)
        .outerjoin(Endpoint, Endpoint.id == UsageLog.endpoint_id)
        .outerjoin(ApiKey, ApiKey.id == UsageLog.api_key_id)
        .order_by(UsageLog.id.desc())
    )
    if endpoint_id is not None:
        stmt = stmt.where(UsageLog.endpoint_id == endpoint_id)
    if api_key_id is not None:
        stmt = stmt.where(UsageLog.api_key_id == api_key_id)
    if errors_only:
        stmt = stmt.where(UsageLog.status_code >= 400)
    rows = db.execute(stmt.limit(limit).offset(offset)).all()
    return [
        {
            "id": log.id,
            "requested_at": log.requested_at,
            "endpoint": slug,
            "key_id": key_id,
            "status_code": log.status_code,
            "latency_ms": log.latency_ms,
            "bytes_estimated": log.bytes_estimated,
            "bytes_scanned": log.bytes_scanned,
            "row_count_returned": log.row_count_returned,
            "error_code": log.error_code,
            "correlation_id": log.correlation_id,
        }
        for log, slug, key_id in rows
    ]


def usage_summary(db: Session, days: int = 7) -> dict[str, Any]:
    """Headline numbers for the dashboard, over the trailing `days` window."""
    since = utcnow() - dt.timedelta(days=days)
    totals = db.execute(
        select(
            func.count(UsageLog.id),
            func.sum(func.coalesce(UsageLog.bytes_scanned, 0)),
            func.avg(UsageLog.latency_ms),
        ).where(UsageLog.requested_at >= since)
    ).one()
    errors = db.scalar(
        select(func.count(UsageLog.id)).where(
            UsageLog.requested_at >= since, UsageLog.status_code >= 400
        )
    )
    by_endpoint = db.execute(
        select(
            Endpoint.slug,
            func.count(UsageLog.id).label("calls"),
            func.sum(func.coalesce(UsageLog.bytes_scanned, 0)).label("bytes_scanned"),
        )
        .join(Endpoint, Endpoint.id == UsageLog.endpoint_id)
        .where(UsageLog.requested_at >= since)
        .group_by(Endpoint.slug)
        .order_by(func.count(UsageLog.id).desc())
        .limit(10)
    ).all()
    by_error = db.execute(
        select(UsageLog.error_code, func.count(UsageLog.id))
        .where(UsageLog.requested_at >= since, UsageLog.error_code.is_not(None))
        .group_by(UsageLog.error_code)
        .order_by(func.count(UsageLog.id).desc())
    ).all()
    calls = int(totals[0] or 0)
    return {
        "window_days": days,
        "calls": calls,
        "errors": int(errors or 0),
        "error_rate": (int(errors or 0) / calls) if calls else 0.0,
        "bytes_scanned": int(totals[1] or 0),
        "avg_latency_ms": round(float(totals[2]), 1) if totals[2] is not None else None,
        "by_endpoint": [
            {"slug": slug, "calls": int(c), "bytes_scanned": int(b or 0)}
            for slug, c, b in by_endpoint
        ],
        "by_error_code": [{"code": code, "count": int(c)} for code, c in by_error],
    }


def dashboard(db: Session, days: int = 7) -> dict[str, Any]:
    endpoints = list_endpoints(db)
    keys = list(db.scalars(select(ApiKey)))
    active_keys = [k for k in keys if k.revoked_at is None]
    return {
        "endpoints": {
            "total": len(endpoints),
            "published": sum(1 for e in endpoints if e.status == "published"),
            "draft": sum(1 for e in endpoints if e.status == "draft"),
            "degraded": sum(1 for e in endpoints if e.status == "degraded"),
            "archived": sum(1 for e in endpoints if e.status == "archived"),
            "pruning_warnings": sum(1 for e in endpoints if e.pruning_warning),
        },
        "keys": {"total": len(keys), "active": len(active_keys)},
        "users": db.scalar(select(func.count(User.id))) or 0,
        "usage": usage_summary(db, days),
        "attention": [
            {
                "slug": e.slug,
                "status": e.status,
                "pruning_warning": e.pruning_warning,
                "freshness_as_of": e.freshness_as_of,
            }
            for e in endpoints
            if e.status == "degraded" or e.pruning_warning
        ],
    }
