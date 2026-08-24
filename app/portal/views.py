"""Server-rendered user portal (``/portal``).

Same shape as the admin portal — Jinja2, no build step, the whole contract also
available as JSON at ``/portal/api`` — so the pending frontend decision
(brief Section 11.2) can be answered later without touching anything below.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.service import create_api_key, revoke_api_key
from app.config import Settings, get_settings
from app.db import get_db
from app.deps import get_executor
from app.errors import ApiError
from app.models import User
from app.portal import queries
from app.portal.api import MAX_SELF_SERVICE_KEYS, _playground_key
from app.portal.docs import build_docs, error_reference
from app.query.executor import BigQueryExecutor
from app.query.pipeline import run_query
from app.query.schemas import QueryRequest
from app.templating import (
    CsrfError,
    Redirect,
    back,
    build_templates,
    check_csrf,
    render as _render,
)
from app.webauth import (
    SESSION_COOKIE,
    AdminAuthError,
    AdminPrincipal,
    get_provider,
    issue_session,
    resolve_user,
)

router = APIRouter(prefix="/portal", tags=["portal-ui"])

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = build_templates(TEMPLATES_DIR)


def ui_user(request: Request, db: Session = Depends(get_db)) -> AdminPrincipal:
    """Any signed-in active user; browsers get the sign-in page, not a 401."""
    try:
        return resolve_user(request, db, get_settings())
    except AdminAuthError:
        raise Redirect("/portal/login") from None


def render(
    request: Request, template: str, principal: AdminPrincipal | None, **context: Any
) -> HTMLResponse:
    return _render(templates, request, template, principal, **context)


# --------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request) -> Response:
    provider = get_provider(get_settings())
    return render(
        request, "login.html", None,
        provider=provider.name, proxy_login=not provider.interactive_login,
    )


@router.post("/login")
def login_submit(
    request: Request, email: str = Form(...), db: Session = Depends(get_db)
) -> Response:
    settings = get_settings()
    provider = get_provider(settings)
    if not provider.interactive_login:
        return back("/portal/login", error="This deployment signs in through the identity proxy.")
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or user.status != "active":
        return back("/portal/login", error="Unknown or inactive account.")
    response = back("/portal")
    response.set_cookie(
        SESSION_COOKIE,
        issue_session(settings, user.email),
        httponly=True,
        samesite="lax",
        secure=settings.environment != "dev",
        max_age=settings.admin_session_ttl_seconds,
    )
    return response


@router.post("/logout")
def logout() -> Response:
    response = back("/portal/login")
    response.delete_cookie(SESSION_COOKIE)
    return response


# --------------------------------------------------------------------------
# Catalogue & docs
# --------------------------------------------------------------------------


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_user),
) -> Response:
    return render(
        request, "index.html", principal,
        entries=queries.my_endpoints(db, principal.user_id),
        keys=queries.my_keys(db, principal.user_id, include_revoked=False),
        usage=queries.my_usage(db, principal.user_id, limit=10),
    )


@router.get("/docs/{slug}", response_class=HTMLResponse)
def docs(
    request: Request,
    slug: str,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(ui_user),
) -> Response:
    match = queries.grant_for(db, principal.user_id, slug)
    if match is None:
        return back("/portal", error=f"No endpoint {slug!r} is available to your keys.")
    grant, endpoint, key = match
    return render(
        request, "docs.html", principal,
        doc=build_docs(
            endpoint, settings, grant,
            base_url=str(request.base_url).rstrip("/"), is_sandbox=key.is_sandbox,
        ),
        via_key=key,
    )


@router.get("/errors", response_class=HTMLResponse)
def errors_page(
    request: Request, principal: AdminPrincipal = Depends(ui_user)
) -> Response:
    return render(request, "errors.html", principal, errors=error_reference())


# --------------------------------------------------------------------------
# Try it
# --------------------------------------------------------------------------


@router.get("/try/{slug}", response_class=HTMLResponse)
def playground_form(
    request: Request,
    slug: str,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(ui_user),
) -> Response:
    match = queries.grant_for(db, principal.user_id, slug)
    if match is None:
        return back("/portal", error=f"No endpoint {slug!r} is available to your keys.")
    grant, endpoint, key = match
    doc = build_docs(
        endpoint, settings, grant,
        base_url=str(request.base_url).rstrip("/"), is_sandbox=key.is_sandbox,
    )
    return render(
        request, "playground.html", principal,
        doc=doc,
        body=json.dumps(doc["example_request"], indent=2),
        keys=[k for k in queries.my_keys(db, principal.user_id, include_revoked=False)],
        selected_key=None, result=None, failure=None,
    )


@router.post("/try/{slug}", response_class=HTMLResponse)
def playground_run(
    request: Request,
    slug: str,
    body: str = Form(""),
    key_id: str = Form(""),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(ui_user),
    executor: BigQueryExecutor = Depends(get_executor),
) -> Response:
    match = queries.grant_for(db, principal.user_id, slug)
    if match is None:
        return back("/portal", error=f"No endpoint {slug!r} is available to your keys.")
    grant, endpoint, doc_key = match
    doc = build_docs(
        endpoint, settings, grant,
        base_url=str(request.base_url).rstrip("/"), is_sandbox=doc_key.is_sandbox,
    )
    result: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None
    try:
        check_csrf(principal, csrf)
        try:
            payload = json.loads(body or "{}")
        except ValueError as exc:
            raise CsrfError(f"That is not valid JSON: {exc}") from exc
        key = _playground_key(db, principal, key_id or None)
        response = run_query(
            db, settings, executor, key, slug, QueryRequest(**payload),
            correlation_id=getattr(request.state, "correlation_id", None),
        )
        result = json.loads(response.model_dump_json())
        result["ran_as"] = key.key_id
    except CsrfError as exc:
        failure = {"code": "invalid_request", "message": str(exc), "details": {}}
    except ApiError as exc:
        # The consumer sees exactly the envelope a real call would have returned —
        # that is the point of the playground.
        failure = {"code": exc.code, "message": exc.message, "details": exc.details}
    except Exception as exc:  # pydantic validation of the pasted body, mostly
        failure = {"code": "invalid_request", "message": str(exc), "details": {}}

    return render(
        request, "playground.html", principal,
        doc=doc, body=body,
        keys=[k for k in queries.my_keys(db, principal.user_id, include_revoked=False)],
        selected_key=key_id or None, result=result, failure=failure,
    )


# --------------------------------------------------------------------------
# Own keys
# --------------------------------------------------------------------------


@router.get("/keys", response_class=HTMLResponse)
def keys_page(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_user),
) -> Response:
    rows = []
    for key in queries.my_keys(db, principal.user_id):
        quota, counter = queries.quota_and_usage(db, key.id)
        rows.append({
            "key": key, "quota": quota, "today": counter,
            "endpoints": [
                e.slug for g, e, k in queries.my_grants(db, principal.user_id) if k.id == key.id
            ],
        })
    return render(
        request, "keys.html", principal,
        rows=rows, max_keys=MAX_SELF_SERVICE_KEYS,
        usage=queries.my_usage(db, principal.user_id, limit=25),
    )


@router.post("/keys")
def keys_create(
    label: str = Form(""),
    expires_days: str = Form(""),
    is_sandbox: str = Form(""),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(ui_user),
) -> Response:
    try:
        check_csrf(principal, csrf)
        live = queries.my_keys(db, principal.user_id, include_revoked=False)
        if len(live) >= MAX_SELF_SERVICE_KEYS:
            raise ValueError(
                f"You already hold {len(live)} active keys (limit {MAX_SELF_SERVICE_KEYS}). "
                "Revoke one first."
            )
        sandbox = is_sandbox == "yes"
        _key, full_key = create_api_key(
            db, settings, principal.email,
            label=label.strip() or None,
            env="sbx" if sandbox else "live",
            expires_days=int(expires_days) if expires_days.strip() else None,
            is_sandbox=sandbox,
        )
    except (CsrfError, ValueError) as exc:
        db.rollback()
        return back("/portal/keys", error=str(exc))
    return back("/portal/keys", flash=f"new_key:{full_key}")


@router.post("/keys/{key_id}/revoke")
def keys_revoke(
    key_id: str,
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_user),
) -> Response:
    try:
        check_csrf(principal, csrf)
        if queries.my_key(db, principal.user_id, key_id) is None:
            raise ValueError(f"You do not own a key {key_id!r}.")
        revoke_api_key(db, key_id, actor_user_id=principal.user_id)
    except (CsrfError, ValueError) as exc:
        db.rollback()
        return back("/portal/keys", error=str(exc))
    return back("/portal/keys", flash=f"Key {key_id} revoked.")
