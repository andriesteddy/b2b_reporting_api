"""User-portal JSON API (``/portal/api``).

Scoped to the caller throughout: endpoints come from their own keys' grants,
keys are looked up with the owner in the WHERE clause, and the playground runs
the ordinary query pipeline with one of their own keys, so grants, mandatory
filters, quotas, the dry-run ceiling and the sandbox caps all apply exactly as
they do to a real call.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth.service import create_api_key, revoke_api_key
from app.config import Settings, get_settings
from app.db import get_db
from app.deps import get_executor
from app.errors import ApiError, ErrorCode
from app.models import ApiKey
from app.portal import queries
from app.portal.docs import build_docs, error_reference
from app.query.executor import BigQueryExecutor
from app.query.pipeline import run_query
from app.query.schemas import QueryRequest, QueryResponse
from app.webauth import AdminPrincipal, require_user

router = APIRouter(prefix="/portal/api", tags=["portal"])

MAX_SELF_SERVICE_KEYS = 10


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _key_json(key: ApiKey, quota=None, counter=None) -> dict[str, Any]:
    payload = {
        "key_id": key.key_id,
        "label": key.label,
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
    payload["today"] = {
        "calls": counter.calls if counter else 0,
        "bytes_scanned": counter.bytes_scanned if counter else 0,
    }
    return payload


@router.get("/me")
def me(
    db: Session = Depends(get_db), principal: AdminPrincipal = Depends(require_user)
) -> dict[str, Any]:
    return {
        "email": principal.email,
        "name": principal.name,
        "role": principal.role,
        "endpoint_count": len(queries.my_endpoints(db, principal.user_id)),
        "key_count": len(queries.my_keys(db, principal.user_id, include_revoked=False)),
    }


@router.get("/endpoints")
def my_endpoints(
    db: Session = Depends(get_db), principal: AdminPrincipal = Depends(require_user)
) -> dict[str, Any]:
    """Only endpoints one of the caller's live keys is granted."""
    return {
        "endpoints": [
            {
                "slug": entry["endpoint"].slug,
                "name": entry["endpoint"].name,
                "description": entry["endpoint"].description,
                "status": entry["endpoint"].status,
                "data_through": (
                    entry["endpoint"].freshness_as_of.isoformat()
                    if entry["endpoint"].freshness_as_of
                    else None
                ),
                "keys": [k.key_id for k in entry["api_keys"]],
                "sandbox_only": entry["sandbox_only"],
            }
            for entry in queries.my_endpoints(db, principal.user_id)
        ]
    }


def _docs_for(
    db: Session, settings: Settings, principal: AdminPrincipal, slug: str, request: Request
) -> dict[str, Any]:
    match = queries.grant_for(db, principal.user_id, slug)
    if match is None:
        # Deliberately the same answer as an endpoint that does not exist: the
        # portal must not confirm the existence of endpoints you cannot reach.
        raise ApiError(
            ErrorCode.ENDPOINT_NOT_FOUND,
            f"No endpoint {slug!r} is available to your keys.",
        )
    grant, endpoint, key = match
    return build_docs(
        endpoint, settings, grant, base_url=_base_url(request), is_sandbox=key.is_sandbox
    )


@router.get("/endpoints/{slug}/docs")
def endpoint_docs(
    slug: str,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(require_user),
) -> dict[str, Any]:
    return _docs_for(db, settings, principal, slug, request)


@router.get("/errors")
def errors() -> dict[str, Any]:
    """The error-code reference, readable without a grant."""
    return {"errors": error_reference()}


# ------------------------------------------------------------- own keys ----


@router.get("/keys")
def list_my_keys(
    db: Session = Depends(get_db), principal: AdminPrincipal = Depends(require_user)
) -> dict[str, Any]:
    out = []
    for key in queries.my_keys(db, principal.user_id):
        quota, counter = queries.quota_and_usage(db, key.id)
        payload = _key_json(key, quota, counter)
        payload["endpoints"] = [
            e.slug for g, e, k in queries.my_grants(db, principal.user_id) if k.id == key.id
        ]
        out.append(payload)
    return {"keys": out}


class SelfKeyBody(BaseModel):
    label: str | None = Field(default=None, max_length=200)
    expires_days: int | None = Field(default=None, ge=1, le=730)
    is_sandbox: bool = False


@router.post("/keys", status_code=201)
def create_my_key(
    body: SelfKeyBody,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(require_user),
) -> dict[str, Any]:
    """Self-service key issuance for the caller only.

    A new key carries no grants — issuing one cannot widen access; an admin
    still decides which endpoints it may reach.
    """
    live = queries.my_keys(db, principal.user_id, include_revoked=False)
    if len(live) >= MAX_SELF_SERVICE_KEYS:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            f"You already hold {len(live)} active keys (limit {MAX_SELF_SERVICE_KEYS}). "
            "Revoke one first.",
        )
    key, full_key = create_api_key(
        db,
        settings,
        principal.email,
        label=body.label,
        env="sbx" if body.is_sandbox else "live",
        expires_days=body.expires_days,
        is_sandbox=body.is_sandbox,
    )
    payload = _key_json(key, *queries.quota_and_usage(db, key.id))
    payload["api_key"] = full_key
    payload["warning"] = (
        "Copy this key now — only its SHA-256 hash is stored, so it cannot be shown again."
    )
    payload["next_step"] = "Ask a platform admin to grant it the endpoints you need."
    return payload


@router.post("/keys/{key_id}/revoke")
def revoke_my_key(
    key_id: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_user),
) -> dict[str, Any]:
    if queries.my_key(db, principal.user_id, key_id) is None:
        raise ApiError(ErrorCode.ENDPOINT_NOT_FOUND, f"You do not own a key {key_id!r}.")
    key = revoke_api_key(db, key_id, actor_user_id=principal.user_id)
    return {"key_id": key.key_id, "revoked_at": key.revoked_at}


@router.get("/usage")
def my_usage(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(require_user),
) -> dict[str, Any]:
    return {"entries": queries.my_usage(db, principal.user_id, limit)}


# ----------------------------------------------------------- playground ----


class PlaygroundBody(BaseModel):
    key_id: str | None = None  # defaults to a sandbox key, else any live key
    query: QueryRequest


def _playground_key(db: Session, principal: AdminPrincipal, key_id: str | None) -> ApiKey:
    keys = [k for k in queries.my_keys(db, principal.user_id, include_revoked=False)]
    if key_id is not None:
        chosen = next((k for k in keys if k.key_id == key_id), None)
        if chosen is None:
            raise ApiError(ErrorCode.INVALID_KEY, f"You do not own an active key {key_id!r}.")
        return chosen
    if not keys:
        raise ApiError(
            ErrorCode.INVALID_KEY,
            "You have no active API key. Create one first — a sandbox key is enough to explore.",
        )
    # Prefer a sandbox key so exploring costs the least and cannot burn a
    # production key's daily quota.
    keys.sort(key=lambda k: not k.is_sandbox)
    return keys[0]


@router.post("/playground/{slug}", response_model=QueryResponse)
def playground(
    slug: str,
    body: PlaygroundBody,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(require_user),
    executor: BigQueryExecutor = Depends(get_executor),
) -> QueryResponse:
    """Run a real query as one of the caller's own keys (Section 7 try-it).

    This is the same ``run_query`` the public endpoint calls — not a
    reimplementation — so quotas are charged, usage is logged and the sandbox
    caps bite. The key's secret is never involved: the portal already knows who
    the caller is, and the key row is what the pipeline needs.
    """
    key = _playground_key(db, principal, body.key_id)
    return run_query(
        db,
        settings,
        executor,
        key,
        slug,
        body.query,
        correlation_id=getattr(request.state, "correlation_id", None),
    )
