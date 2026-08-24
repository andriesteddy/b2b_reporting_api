"""User / API key / grant management (Phase 3). Used by CLI now, portals later."""
from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_audit
from app.auth.keys import generate_key
from app.config import Settings
from app.errors import ApiError, ErrorCode
from app.models import ApiKey, Endpoint, EndpointGrant, Quota, User, utcnow
from app.query.schemas import FilterSpec
from app.query.validation import validate_filter
from app.quotas import get_or_create_quota


def create_user(db: Session, email: str, name: str | None = None, role: str = "user") -> User:
    if role not in ("admin", "user"):
        raise ValueError("role must be 'admin' or 'user'")
    existing = db.scalar(select(User).where(User.email == email))
    if existing:
        raise ValueError(f"User {email!r} already exists.")
    user = User(email=email, name=name, role=role)
    db.add(user)
    db.flush()
    record_audit(db, None, "user.create", "user", user.id, {"email": email, "role": role})
    db.commit()
    return user


def create_api_key(
    db: Session,
    settings: Settings,
    user_email: str,
    label: str | None = None,
    env: str = "live",
    expires_days: int | None = None,
    is_sandbox: bool = False,
) -> tuple[ApiKey, str]:
    """Returns (key row, full plaintext key). The plaintext is shown exactly
    once and never stored (Section 2.3)."""
    user = db.scalar(select(User).where(User.email == user_email))
    if user is None:
        raise ValueError(f"No user {user_email!r}.")
    full_key, key_id, key_hash = generate_key(env)
    key = ApiKey(
        user_id=user.id,
        key_id=key_id,
        key_hash=key_hash,
        label=label,
        is_sandbox=is_sandbox,
        expires_at=(utcnow() + dt.timedelta(days=expires_days)) if expires_days else None,
    )
    db.add(key)
    db.flush()
    get_or_create_quota(db, key.id, settings)
    record_audit(db, None, "api_key.create", "api_key", key.id,
                 {"key_id": key_id, "user": user_email, "label": label})
    db.commit()
    return key, full_key


def revoke_api_key(db: Session, key_id: str, actor_user_id: int | None = None) -> ApiKey:
    key = db.scalar(select(ApiKey).where(ApiKey.key_id == key_id))
    if key is None:
        raise ValueError(f"No key with id {key_id!r}.")
    key.revoked_at = utcnow()
    record_audit(db, actor_user_id, "api_key.revoke", "api_key", key.id, {"key_id": key_id})
    db.commit()
    return key


def grant_endpoint(
    db: Session,
    key_id: str,
    endpoint_slug: str,
    mandatory_filters: list[dict[str, Any]] | None = None,
    bytes_ceiling_override: int | None = None,
    actor_user_id: int | None = None,
) -> EndpointGrant:
    key = db.scalar(select(ApiKey).where(ApiKey.key_id == key_id))
    if key is None:
        raise ValueError(f"No key with id {key_id!r}.")
    endpoint = db.scalar(select(Endpoint).where(Endpoint.slug == endpoint_slug))
    if endpoint is None:
        raise ValueError(f"No endpoint {endpoint_slug!r}.")
    # Mandatory filters are validated at save time like any filter (2.8).
    columns = {c.column_name: c for c in endpoint.columns}
    for f in mandatory_filters or []:
        try:
            validate_filter(
                FilterSpec(column=f["column"], operator=f["operator"], value=f.get("value")),
                columns, origin="mandatory",
            )
        except ApiError as exc:
            raise ValueError(f"mandatory_filters: {exc.message}") from exc
    existing = db.scalar(
        select(EndpointGrant).where(
            EndpointGrant.api_key_id == key.id, EndpointGrant.endpoint_id == endpoint.id
        )
    )
    if existing:
        existing.mandatory_filters = mandatory_filters
        existing.bytes_ceiling_override = bytes_ceiling_override
        grant = existing
        action = "grant.update"
    else:
        grant = EndpointGrant(
            api_key_id=key.id,
            endpoint_id=endpoint.id,
            mandatory_filters=mandatory_filters,
            bytes_ceiling_override=bytes_ceiling_override,
        )
        db.add(grant)
        action = "grant.create"
    db.flush()
    record_audit(db, actor_user_id, action, "endpoint_grant", grant.id,
                 {"key_id": key_id, "endpoint": endpoint_slug,
                  "mandatory_filters": mandatory_filters,
                  "bytes_ceiling_override": bytes_ceiling_override})
    db.commit()
    return grant


def revoke_grant(
    db: Session, key_id: str, endpoint_slug: str, actor_user_id: int | None = None
) -> None:
    key = db.scalar(select(ApiKey).where(ApiKey.key_id == key_id))
    endpoint = db.scalar(select(Endpoint).where(Endpoint.slug == endpoint_slug))
    if key is None or endpoint is None:
        raise ValueError("Unknown key or endpoint.")
    grant = db.scalar(
        select(EndpointGrant).where(
            EndpointGrant.api_key_id == key.id, EndpointGrant.endpoint_id == endpoint.id
        )
    )
    if grant is None:
        raise ValueError(f"Key {key_id!r} has no grant on {endpoint_slug!r}.")
    grant_id = grant.id
    db.delete(grant)
    record_audit(db, actor_user_id, "grant.revoke", "endpoint_grant", grant_id,
                 {"key_id": key_id, "endpoint": endpoint_slug})
    db.commit()


def set_quota(
    db: Session,
    settings: Settings,
    key_id: str,
    max_calls_per_day: int | None = None,
    max_bytes_scanned_per_day: int | None = None,
    actor_user_id: int | None = None,
) -> Quota:
    """Per-key quota override (Section 2.6). Unset fields keep their value."""
    key = db.scalar(select(ApiKey).where(ApiKey.key_id == key_id))
    if key is None:
        raise ValueError(f"No key with id {key_id!r}.")
    quota = get_or_create_quota(db, key.id, settings)
    before = {
        "max_calls_per_day": quota.max_calls_per_day,
        "max_bytes_scanned_per_day": quota.max_bytes_scanned_per_day,
    }
    if max_calls_per_day is not None:
        if max_calls_per_day < 1:
            raise ValueError("max_calls_per_day must be a positive integer.")
        quota.max_calls_per_day = max_calls_per_day
    if max_bytes_scanned_per_day is not None:
        if max_bytes_scanned_per_day < 1:
            raise ValueError("max_bytes_scanned_per_day must be a positive integer.")
        quota.max_bytes_scanned_per_day = max_bytes_scanned_per_day
    after = {
        "max_calls_per_day": quota.max_calls_per_day,
        "max_bytes_scanned_per_day": quota.max_bytes_scanned_per_day,
    }
    record_audit(db, actor_user_id, "quota.update", "api_key", key.id,
                 {"key_id": key_id, "before": before, "after": after})
    db.commit()
    return quota
