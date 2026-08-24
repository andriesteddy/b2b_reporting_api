"""Admin JSON API (``/admin/api``).

Every screen in the HTML portal is backed by one of these; if the frontend
question (brief Section 11.2) resolves to React, this is the whole contract and
``app.admin.views`` can be dropped.

All mutations go through the existing Phase 2/3 service functions, so save-time
validation and audit diffs are identical to the CLI path. Save-time validation
failures come back as the standard ``invalid_request`` envelope with the
admin-facing message in ``details.reason``.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.admin import queries
from app.admin.auth import AdminPrincipal, require_admin
from app.admin.tasks import run_daily_checks, run_weekly_checks, verify_scheduler_token
from app.auth.service import (
    create_api_key,
    create_user,
    grant_endpoint,
    revoke_api_key,
    revoke_grant,
    set_quota,
)
from app.config import Settings, get_settings
from app.db import get_db
from app.deps import get_executor
from app.endpoints_admin import (
    ConfigError,
    create_endpoint,
    set_endpoint_status,
    update_endpoint,
)
from app.errors import ApiError, ErrorCode
from app.models import Endpoint
from app.query.executor import BigQueryExecutor
from app.source_checks import run_freshness_probe, run_pruning_check, run_schema_drift_check

router = APIRouter(prefix="/admin/api", tags=["admin"])


def _bad_request(message: str) -> ApiError:
    return ApiError(ErrorCode.INVALID_REQUEST, "The change was rejected.", {"reason": message})


def _not_found(message: str) -> ApiError:
    return ApiError(ErrorCode.ENDPOINT_NOT_FOUND, message)


def _require_endpoint(db: Session, slug: str) -> Endpoint:
    endpoint = queries.get_endpoint(db, slug)
    if endpoint is None:
        raise _not_found(f"No endpoint {slug!r}.")
    return endpoint


def endpoint_json(endpoint: Endpoint) -> dict[str, Any]:
    return {
        "name": endpoint.name,
        "slug": endpoint.slug,
        "description": endpoint.description,
        "source_ref": endpoint.source_ref,
        "source_type": endpoint.source_type,
        "date_column": endpoint.date_column,
        "date_column_type": endpoint.date_column_type,
        "timezone": endpoint.timezone,
        "no_date_column": endpoint.no_date_column,
        "default_lookback_days": endpoint.default_lookback_days,
        "max_date_span_days": endpoint.max_date_span_days,
        "default_limit": endpoint.default_limit,
        "max_limit": endpoint.max_limit,
        "default_filters": endpoint.default_filters,
        "bytes_ceiling_override": endpoint.bytes_ceiling_override,
        "freshness_base_table": endpoint.freshness_base_table,
        "freshness_as_of": endpoint.freshness_as_of,
        "status": endpoint.status,
        "version": endpoint.version,
        "pruning": {
            "warning": endpoint.pruning_warning,
            "bytes_filtered": endpoint.pruning_check_bytes_filtered,
            "bytes_unfiltered": endpoint.pruning_check_bytes_unfiltered,
            "checked_at": endpoint.pruning_check_at,
        },
        "columns": [
            {
                "column_name": c.column_name,
                "role": c.role,
                "display_name": c.display_name,
                "description": c.description,
                "data_type": c.data_type,
                "aggregation": c.aggregation,
                "is_calculated": c.is_calculated,
                "calculation_expression": c.calculation_expression,
                "allowed_operators": c.allowed_operators,
            }
            for c in sorted(endpoint.columns, key=lambda c: c.column_name)
        ],
    }


def key_json(key, quota=None, usage=None) -> dict[str, Any]:
    payload = {
        "key_id": key.key_id,
        "label": key.label,
        "user": key.user.email if key.user else None,
        "is_sandbox": key.is_sandbox,
        "created_at": key.created_at,
        "expires_at": key.expires_at,
        "revoked_at": key.revoked_at,
        "last_used_at": key.last_used_at,
        "active": key.revoked_at is None,
    }
    if quota is not None:
        payload["quota"] = {
            "max_calls_per_day": quota.max_calls_per_day,
            "max_bytes_scanned_per_day": quota.max_bytes_scanned_per_day,
        }
    if usage is not None:
        payload["today"] = {"calls": usage.calls, "bytes_scanned": usage.bytes_scanned}
    return payload


# --------------------------------------------------------------------------
# Session / dashboard
# --------------------------------------------------------------------------


@router.get("/me")
def me(principal: AdminPrincipal = Depends(require_admin)) -> dict[str, Any]:
    return {"email": principal.email, "name": principal.name, "role": principal.role}


@router.get("/dashboard")
def get_dashboard(
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    return queries.dashboard(db, days)


# --------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------


@router.get("/endpoints")
def get_endpoints(
    status: str | None = None,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    return {"endpoints": [endpoint_json(e) for e in queries.list_endpoints(db, status)]}


@router.post("/endpoints", status_code=201)
def post_endpoint(
    spec: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    try:
        endpoint = create_endpoint(db, spec, actor_user_id=principal.user_id)
    except ConfigError as exc:
        raise _bad_request(str(exc)) from exc
    return endpoint_json(endpoint)


@router.get("/endpoints/{slug}")
def get_one_endpoint(
    slug: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    endpoint = _require_endpoint(db, slug)
    payload = endpoint_json(endpoint)
    payload["grants"] = [
        {"key_id": k.key_id, "user": u.email, "mandatory_filters": g.mandatory_filters,
         "bytes_ceiling_override": g.bytes_ceiling_override}
        for g, k, u in queries.grants_for_endpoint(db, endpoint.id)
    ]
    return payload


@router.put("/endpoints/{slug}")
def put_endpoint(
    slug: str,
    spec: dict[str, Any] = Body(...),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    try:
        endpoint = update_endpoint(db, slug, spec, actor_user_id=principal.user_id)
    except ConfigError as exc:
        raise _bad_request(str(exc)) from exc
    return endpoint_json(endpoint)


class StatusBody(BaseModel):
    status: str = Field(pattern="^(draft|published|archived|degraded)$")


@router.post("/endpoints/{slug}/status")
def post_endpoint_status(
    slug: str,
    body: StatusBody,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
    executor: BigQueryExecutor = Depends(get_executor),
) -> dict[str, Any]:
    endpoint = _require_endpoint(db, slug)
    pruning: dict[str, Any] | None = None
    if body.status == "published":
        # Publishing runs the pruning check first (Section 3.3) so the admin
        # sees the cost warning at the moment it becomes consumer-visible.
        result = run_pruning_check(db, endpoint, executor)
        if result is not None:
            pruning = {
                "warning": result.warning,
                "bytes_filtered": result.bytes_filtered,
                "bytes_unfiltered": result.bytes_unfiltered,
            }
    try:
        endpoint = set_endpoint_status(db, slug, body.status, actor_user_id=principal.user_id)
    except ConfigError as exc:
        raise _bad_request(str(exc)) from exc
    return {"slug": slug, "status": endpoint.status, "pruning": pruning}


@router.post("/endpoints/{slug}/checks/{check}")
def post_endpoint_check(
    slug: str,
    check: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
    executor: BigQueryExecutor = Depends(get_executor),
) -> dict[str, Any]:
    """Run one source check on demand (the same bodies the schedulers call)."""
    endpoint = _require_endpoint(db, slug)
    if check == "pruning":
        result = run_pruning_check(db, endpoint, executor)
        if result is None:
            raise _bad_request("Pruning check does not apply to a no_date_column endpoint.")
        return {
            "check": "pruning",
            "warning": result.warning,
            "bytes_filtered": result.bytes_filtered,
            "bytes_unfiltered": result.bytes_unfiltered,
        }
    if check == "freshness":
        run_freshness_probe(db, endpoint, executor)
        return {"check": "freshness", "freshness_as_of": endpoint.freshness_as_of}
    if check == "drift":
        report = run_schema_drift_check(db, endpoint, executor)
        return {
            "check": "drift",
            "degraded": report.degraded,
            "missing_columns": report.missing_columns,
            "type_changes": report.type_changes,
            "status": endpoint.status,
        }
    raise _bad_request(f"Unknown check {check!r}; expected pruning, freshness or drift.")


# --------------------------------------------------------------------------
# Users, keys, grants, quotas
# --------------------------------------------------------------------------


@router.get("/users")
def get_users(
    db: Session = Depends(get_db), principal: AdminPrincipal = Depends(require_admin)
) -> dict[str, Any]:
    return {
        "users": [
            {"email": u.email, "name": u.name, "role": u.role, "status": u.status,
             "created_at": u.created_at}
            for u in queries.list_users(db)
        ]
    }


class UserBody(BaseModel):
    email: str
    name: str | None = None
    role: str = Field(default="user", pattern="^(admin|user)$")


@router.post("/users", status_code=201)
def post_user(
    body: UserBody,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    try:
        user = create_user(db, body.email, body.name, body.role)
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    return {"email": user.email, "name": user.name, "role": user.role, "status": user.status}


@router.get("/keys")
def get_keys(
    db: Session = Depends(get_db), principal: AdminPrincipal = Depends(require_admin)
) -> dict[str, Any]:
    return {
        "keys": [
            key_json(k, queries.quota_for_key(db, k.id), queries.today_usage(db, k.id))
            for k in queries.list_keys(db)
        ]
    }


class KeyBody(BaseModel):
    user_email: str
    label: str | None = None
    env: str = Field(default="live", pattern="^(live|test|sbx)$")
    expires_days: int | None = Field(default=None, ge=1)
    is_sandbox: bool = False


@router.post("/keys", status_code=201)
def post_key(
    body: KeyBody,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    """The plaintext key is returned exactly once and never stored (Section 2.3)."""
    try:
        key, full_key = create_api_key(
            db, settings, body.user_email, body.label, body.env, body.expires_days,
            body.is_sandbox,
        )
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    payload = key_json(key, queries.quota_for_key(db, key.id))
    payload["api_key"] = full_key
    payload["warning"] = "Copy this key now — it is hashed on save and cannot be shown again."
    return payload


@router.get("/keys/{key_id}")
def get_key(
    key_id: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    key = queries.key_by_key_id(db, key_id)
    if key is None:
        raise _not_found(f"No key {key_id!r}.")
    payload = key_json(key, queries.quota_for_key(db, key.id), queries.today_usage(db, key.id))
    payload["grants"] = [
        {"endpoint": e.slug, "mandatory_filters": g.mandatory_filters,
         "bytes_ceiling_override": g.bytes_ceiling_override}
        for g, e in queries.grants_for_key(db, key.id)
    ]
    return payload


@router.post("/keys/{key_id}/revoke")
def post_revoke_key(
    key_id: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    try:
        key = revoke_api_key(db, key_id, actor_user_id=principal.user_id)
    except ValueError as exc:
        raise _not_found(str(exc)) from exc
    return {"key_id": key.key_id, "revoked_at": key.revoked_at}


class QuotaBody(BaseModel):
    max_calls_per_day: int | None = Field(default=None, ge=1)
    max_bytes_scanned_per_day: int | None = Field(default=None, ge=1)


@router.put("/keys/{key_id}/quota")
def put_quota(
    key_id: str,
    body: QuotaBody,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    try:
        quota = set_quota(
            db, settings, key_id, body.max_calls_per_day, body.max_bytes_scanned_per_day,
            actor_user_id=principal.user_id,
        )
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    return {
        "key_id": key_id,
        "max_calls_per_day": quota.max_calls_per_day,
        "max_bytes_scanned_per_day": quota.max_bytes_scanned_per_day,
    }


class GrantBody(BaseModel):
    endpoint_slug: str
    mandatory_filters: list[dict[str, Any]] | None = None
    bytes_ceiling_override: int | None = Field(default=None, ge=1)


@router.post("/keys/{key_id}/grants", status_code=201)
def post_grant(
    key_id: str,
    body: GrantBody,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    try:
        grant_endpoint(
            db, key_id, body.endpoint_slug, body.mandatory_filters,
            body.bytes_ceiling_override, actor_user_id=principal.user_id,
        )
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    return {"key_id": key_id, "endpoint": body.endpoint_slug,
            "mandatory_filters": body.mandatory_filters,
            "bytes_ceiling_override": body.bytes_ceiling_override}


@router.delete("/keys/{key_id}/grants/{endpoint_slug}")
def delete_grant(
    key_id: str,
    endpoint_slug: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    try:
        revoke_grant(db, key_id, endpoint_slug, actor_user_id=principal.user_id)
    except ValueError as exc:
        raise _bad_request(str(exc)) from exc
    return {"key_id": key_id, "endpoint": endpoint_slug, "revoked": True}


# --------------------------------------------------------------------------
# Observability
# --------------------------------------------------------------------------


@router.get("/audit")
def get_audit(
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    return {"entries": queries.recent_audit(db, limit, offset)}


@router.get("/usage")
def get_usage(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    endpoint_slug: str | None = None,
    key_id: str | None = None,
    errors_only: bool = False,
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_admin),
) -> dict[str, Any]:
    endpoint_id = None
    if endpoint_slug:
        endpoint_id = _require_endpoint(db, endpoint_slug).id
    api_key_id = None
    if key_id:
        key = queries.key_by_key_id(db, key_id)
        if key is None:
            raise _not_found(f"No key {key_id!r}.")
        api_key_id = key.id
    return {
        "summary": queries.usage_summary(db, days),
        "entries": queries.recent_usage(db, limit, offset, endpoint_id, api_key_id, errors_only),
    }


# --------------------------------------------------------------------------
# Scheduled jobs (Cloud Scheduler)
# --------------------------------------------------------------------------

tasks_router = APIRouter(prefix="/admin/tasks", tags=["admin-tasks"])


def _authorise_scheduler(request: Request, db: Session, settings: Settings) -> None:
    """Cloud Scheduler shared-secret token, or a signed-in admin (manual run)."""
    header = request.headers.get("authorization", "")
    presented = header[7:].strip() if header.lower().startswith("bearer ") else None
    if verify_scheduler_token(settings.scheduler_token, presented):
        return
    from app.admin.auth import AdminAuthError, AdminForbidden, resolve_principal

    try:
        resolve_principal(request, db, settings)
        return
    except (AdminAuthError, AdminForbidden):
        pass
    raise ApiError(ErrorCode.INVALID_KEY, "Scheduler token or admin session required.")


@tasks_router.post("/daily")
def post_daily(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    executor: BigQueryExecutor = Depends(get_executor),
) -> dict[str, Any]:
    _authorise_scheduler(request, db, settings)
    return run_daily_checks(db, executor)


@tasks_router.post("/weekly")
def post_weekly(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    executor: BigQueryExecutor = Depends(get_executor),
) -> dict[str, Any]:
    _authorise_scheduler(request, db, settings)
    return run_weekly_checks(db, executor)
