"""Server-rendered admin portal (``/admin``).

Framework choice (brief Section 11.2) is still open, so this deliberately picks
the option with no build step and no lock-in: Jinja2 templates + a little
vanilla JS. Every screen is a thin wrapper over ``app.admin.queries`` and the
same service functions ``app.admin.api`` calls, so a React frontend can replace
this package without touching anything below it.

Mutating posts carry a CSRF token bound to the session.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.admin import queries
from app.admin.api import endpoint_json
from app.admin.auth import (
    SESSION_COOKIE,
    AdminAuthError,
    AdminForbidden,
    AdminPrincipal,
    csrf_token,
    get_provider,
    issue_session,
    resolve_principal,
    verify_csrf,
)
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
from app.endpoints_admin import ConfigError, create_endpoint, set_endpoint_status, update_endpoint
from app.models import User
from app.query.executor import BigQueryExecutor
from app.query.validation import VALID_OPERATORS
from app.source_checks import run_freshness_probe, run_pruning_check, run_schema_drift_check

router = APIRouter(prefix="/admin", tags=["admin-ui"])

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _bytes_human(value: int | None) -> str:
    if not value:
        return "0 B"
    step = 1024.0
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if amount < step or unit == "PB":
            return f"{amount:,.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= step
    return f"{amount:.1f} PB"


templates.env.filters["bytes_human"] = _bytes_human
templates.env.filters["pretty_json"] = lambda v: json.dumps(v, indent=2, default=str) if v else ""


class Redirect(Exception):
    """Raised to bounce an unauthenticated browser to the login screen."""

    def __init__(self, location: str):
        self.location = location


def ui_admin(request: Request, db: Session = Depends(get_db)) -> AdminPrincipal:
    """Like ``require_admin`` but redirects browsers instead of returning JSON."""
    try:
        return resolve_principal(request, db, get_settings())
    except AdminAuthError:
        raise Redirect("/admin/login") from None
    except AdminForbidden:
        raise Redirect("/admin/forbidden") from None


def render(
    request: Request,
    template: str,
    principal: AdminPrincipal | None,
    **context: Any,
) -> HTMLResponse:
    settings = get_settings()
    base = {
        "request": request,
        "principal": principal,
        "csrf": csrf_token(settings, principal.email) if principal else "",
        "environment": settings.environment,
        "flash": request.query_params.get("flash"),
        "error": request.query_params.get("error"),
    }
    base.update(context)
    return templates.TemplateResponse(request=request, name=template, context=base)


def _check_csrf(settings: Settings, principal: AdminPrincipal, token: str | None) -> None:
    if not verify_csrf(settings, principal.email, token):
        raise ConfigError("CSRF token missing or invalid — reload the page and retry.")


def _back(path: str, flash: str = "", error: str = "") -> RedirectResponse:
    from urllib.parse import urlencode

    params = {k: v for k, v in (("flash", flash), ("error", error)) if v}
    suffix = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(f"{path}{suffix}", status_code=303)


# --------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, db: Session = Depends(get_db)) -> Response:
    settings = get_settings()
    provider = get_provider(settings)
    if not provider.interactive_login:
        # IAP terminates the SSO flow upstream; landing here means the header
        # never arrived, which is a deployment problem, not a user one.
        return render(request, "login.html", None, provider=provider.name, proxy_login=True)
    return render(request, "login.html", None, provider=provider.name, proxy_login=False)


@router.post("/login")
def login_submit(
    request: Request, email: str = Form(...), db: Session = Depends(get_db)
) -> Response:
    settings = get_settings()
    provider = get_provider(settings)
    if not provider.interactive_login:
        return _back("/admin/login", error="This deployment signs in through the identity proxy.")
    user = db.scalar(select(User).where(User.email == email.strip().lower()))
    if user is None or user.status != "active" or user.role != "admin":
        return _back("/admin/login", error="Unknown user, or the user is not an active admin.")
    response = RedirectResponse("/admin", status_code=303)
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
    response = RedirectResponse("/admin/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@router.get("/forbidden", response_class=HTMLResponse)
def forbidden(request: Request) -> Response:
    return render(request, "forbidden.html", None)


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    return render(request, "dashboard.html", principal, data=queries.dashboard(db))


# --------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------


@router.get("/endpoints", response_class=HTMLResponse)
def endpoints_index(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    return render(request, "endpoints.html", principal, endpoints=queries.list_endpoints(db))


@router.get("/endpoints/new", response_class=HTMLResponse)
def endpoint_new(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    return render(
        request, "endpoint_form.html", principal,
        endpoint=None, spec=None, operators=sorted(VALID_OPERATORS),
    )


@router.get("/endpoints/{slug}", response_class=HTMLResponse)
def endpoint_detail(
    request: Request,
    slug: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    endpoint = queries.get_endpoint(db, slug)
    if endpoint is None:
        return _back("/admin/endpoints", error=f"No endpoint {slug!r}.")
    return render(
        request, "endpoint_detail.html", principal,
        endpoint=endpoint,
        grants=queries.grants_for_endpoint(db, endpoint.id),
        usage=queries.recent_usage(db, limit=20, endpoint_id=endpoint.id),
    )


@router.get("/endpoints/{slug}/edit", response_class=HTMLResponse)
def endpoint_edit(
    request: Request,
    slug: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    endpoint = queries.get_endpoint(db, slug)
    if endpoint is None:
        return _back("/admin/endpoints", error=f"No endpoint {slug!r}.")
    return render(
        request, "endpoint_form.html", principal,
        endpoint=endpoint, spec=endpoint_json(endpoint), operators=sorted(VALID_OPERATORS),
    )


def _spec_from_form(form) -> dict[str, Any]:
    """Rebuild an endpoint spec from the column-table form fields.

    The column rows arrive as parallel lists; blank rows (no column name) are
    dropped so the "add row" button can leave spares behind.
    """

    def text(name: str) -> str | None:
        value = (form.get(name) or "").strip()
        return value or None

    def integer(name: str) -> int | None:
        value = text(name)
        if value is None:
            return None
        try:
            return int(value)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a whole number.") from exc

    names = form.getlist("column_name")
    columns = []
    for index, raw_name in enumerate(names):
        name = (raw_name or "").strip()
        if not name:
            continue

        def field(prefix: str) -> str | None:
            values = form.getlist(prefix)
            value = (values[index] if index < len(values) else "").strip()
            return value or None

        operators = field("column_operators")
        columns.append(
            {
                "column_name": name,
                "role": field("column_role"),
                "display_name": field("column_display_name"),
                "description": field("column_description"),
                "data_type": field("column_data_type"),
                "aggregation": field("column_aggregation"),
                "is_calculated": field("column_is_calculated") == "yes",
                "calculation_expression": field("column_expression"),
                "allowed_operators": (
                    [op.strip() for op in operators.split(",") if op.strip()]
                    if operators
                    else None
                ),
            }
        )

    default_filters_raw = text("default_filters")
    if default_filters_raw:
        try:
            default_filters = json.loads(default_filters_raw)
        except ValueError as exc:
            raise ConfigError(f"default_filters is not valid JSON: {exc}") from exc
        if not isinstance(default_filters, list):
            raise ConfigError("default_filters must be a JSON list of filter objects.")
    else:
        default_filters = None

    spec: dict[str, Any] = {
        "name": text("name"),
        "slug": text("slug"),
        "description": text("description"),
        "source_ref": text("source_ref"),
        "source_type": text("source_type") or "view",
        "date_column": text("date_column"),
        "date_column_type": text("date_column_type"),
        "timezone": text("timezone") or "Europe/Amsterdam",
        "no_date_column": (form.get("no_date_column") == "yes"),
        "freshness_base_table": text("freshness_base_table"),
        "default_filters": default_filters,
        "columns": columns,
    }
    for field_name in (
        "default_lookback_days", "max_date_span_days", "default_limit", "max_limit",
        "bytes_ceiling_override",
    ):
        value = integer(field_name)
        if value is not None:
            spec[field_name] = value
    return spec


@router.post("/endpoints")
async def endpoint_create(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    form = await request.form()
    try:
        _check_csrf(get_settings(), principal, form.get("csrf"))
        spec = _spec_from_form(form)
        endpoint = create_endpoint(db, spec, actor_user_id=principal.user_id)
    except ConfigError as exc:
        db.rollback()
        return _back("/admin/endpoints/new", error=str(exc))
    return _back(f"/admin/endpoints/{endpoint.slug}", flash="Endpoint created as a draft.")


@router.post("/endpoints/{slug}")
async def endpoint_update(
    request: Request,
    slug: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    form = await request.form()
    try:
        _check_csrf(get_settings(), principal, form.get("csrf"))
        spec = _spec_from_form(form)
        update_endpoint(db, slug, spec, actor_user_id=principal.user_id)
    except ConfigError as exc:
        db.rollback()
        return _back(f"/admin/endpoints/{slug}/edit", error=str(exc))
    return _back(f"/admin/endpoints/{spec['slug']}", flash="Endpoint saved.")


@router.post("/endpoints/{slug}/status")
async def endpoint_status(
    request: Request,
    slug: str,
    status: str = Form(...),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
    executor: BigQueryExecutor = Depends(get_executor),
) -> Response:
    settings = get_settings()
    try:
        _check_csrf(settings, principal, csrf)
        endpoint = queries.get_endpoint(db, slug)
        if endpoint is None:
            return _back("/admin/endpoints", error=f"No endpoint {slug!r}.")
        note = ""
        if status == "published":
            result = run_pruning_check(db, endpoint, executor)
            if result and result.warning:
                note = (
                    " Pruning warning: the 7-day filter barely reduced scanned bytes, "
                    "so the date predicate is probably not pushing through the view."
                )
        set_endpoint_status(db, slug, status, actor_user_id=principal.user_id)
    except ConfigError as exc:
        db.rollback()
        return _back(f"/admin/endpoints/{slug}", error=str(exc))
    except Exception as exc:  # a failing dry run must not 500 the portal
        db.rollback()
        return _back(f"/admin/endpoints/{slug}", error=f"Publish check failed: {exc}")
    return _back(f"/admin/endpoints/{slug}", flash=f"Status set to {status}.{note}")


@router.post("/endpoints/{slug}/checks/{check}")
async def endpoint_check(
    request: Request,
    slug: str,
    check: str,
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
    executor: BigQueryExecutor = Depends(get_executor),
) -> Response:
    try:
        _check_csrf(get_settings(), principal, csrf)
    except ConfigError as exc:
        return _back(f"/admin/endpoints/{slug}", error=str(exc))
    endpoint = queries.get_endpoint(db, slug)
    if endpoint is None:
        return _back("/admin/endpoints", error=f"No endpoint {slug!r}.")
    try:
        if check == "pruning":
            result = run_pruning_check(db, endpoint, executor)
            if result is None:
                message = "Pruning check does not apply to a no_date_column endpoint."
            else:
                message = (
                    f"Pruning check: {_bytes_human(result.bytes_filtered)} filtered vs "
                    f"{_bytes_human(result.bytes_unfiltered)} unfiltered"
                    + (" — WARNING, no material reduction." if result.warning else " — ok.")
                )
        elif check == "freshness":
            run_freshness_probe(db, endpoint, executor)
            message = f"Freshness probe: data as of {endpoint.freshness_as_of or 'unknown'}."
        elif check == "drift":
            report = run_schema_drift_check(db, endpoint, executor)
            message = (
                f"Schema drift: missing {report.missing_columns}, changed "
                f"{list(report.type_changes)} — endpoint is now {endpoint.status}."
                if report.degraded
                else f"Schema drift: none — endpoint is {endpoint.status}."
            )
        else:
            return _back(f"/admin/endpoints/{slug}", error=f"Unknown check {check!r}.")
    except Exception as exc:
        db.rollback()
        return _back(f"/admin/endpoints/{slug}", error=f"{check} check failed: {exc}")
    return _back(f"/admin/endpoints/{slug}", flash=message)


# --------------------------------------------------------------------------
# Users & keys
# --------------------------------------------------------------------------


@router.get("/users", response_class=HTMLResponse)
def users_index(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    return render(request, "users.html", principal, users=queries.list_users(db))


@router.post("/users")
def users_create(
    request: Request,
    email: str = Form(...),
    name: str = Form(""),
    role: str = Form("user"),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    try:
        _check_csrf(get_settings(), principal, csrf)
        create_user(db, email.strip().lower(), name.strip() or None, role)
    except (ConfigError, ValueError) as exc:
        db.rollback()
        return _back("/admin/users", error=str(exc))
    return _back("/admin/users", flash=f"User {email} created.")


@router.get("/keys", response_class=HTMLResponse)
def keys_index(
    request: Request,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    keys = queries.list_keys(db)
    return render(
        request, "keys.html", principal,
        keys=[
            {
                "key": k,
                "quota": queries.quota_for_key(db, k.id),
                "today": queries.today_usage(db, k.id),
            }
            for k in keys
        ],
        users=queries.list_users(db),
    )


@router.post("/keys")
def keys_create(
    request: Request,
    user_email: str = Form(...),
    label: str = Form(""),
    env: str = Form("live"),
    expires_days: str = Form(""),
    is_sandbox: str = Form(""),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    try:
        _check_csrf(settings, principal, csrf)
        days = int(expires_days) if expires_days.strip() else None
        _key, full_key = create_api_key(
            db, settings, user_email, label.strip() or None, env, days, is_sandbox == "yes"
        )
    except (ConfigError, ValueError) as exc:
        db.rollback()
        return _back("/admin/keys", error=str(exc))
    # The plaintext is echoed back once via the redirect and never stored.
    return _back("/admin/keys", flash=f"new_key:{full_key}")


@router.get("/keys/{key_id}", response_class=HTMLResponse)
def key_detail(
    request: Request,
    key_id: str,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    key = queries.key_by_key_id(db, key_id)
    if key is None:
        return _back("/admin/keys", error=f"No key {key_id!r}.")
    return render(
        request, "key_detail.html", principal,
        key=key,
        quota=queries.quota_for_key(db, key.id),
        today=queries.today_usage(db, key.id),
        grants=queries.grants_for_key(db, key.id),
        endpoints=queries.list_endpoints(db),
        usage=queries.recent_usage(db, limit=20, api_key_id=key.id),
    )


@router.post("/keys/{key_id}/revoke")
def key_revoke(
    key_id: str,
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    try:
        _check_csrf(get_settings(), principal, csrf)
        revoke_api_key(db, key_id, actor_user_id=principal.user_id)
    except (ConfigError, ValueError) as exc:
        db.rollback()
        return _back(f"/admin/keys/{key_id}", error=str(exc))
    return _back(f"/admin/keys/{key_id}", flash="Key revoked.")


@router.post("/keys/{key_id}/quota")
def key_quota(
    key_id: str,
    max_calls_per_day: str = Form(""),
    max_bytes_scanned_per_day: str = Form(""),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    try:
        _check_csrf(settings, principal, csrf)
        set_quota(
            db, settings, key_id,
            int(max_calls_per_day) if max_calls_per_day.strip() else None,
            int(max_bytes_scanned_per_day) if max_bytes_scanned_per_day.strip() else None,
            actor_user_id=principal.user_id,
        )
    except (ConfigError, ValueError) as exc:
        db.rollback()
        return _back(f"/admin/keys/{key_id}", error=str(exc))
    return _back(f"/admin/keys/{key_id}", flash="Quota updated.")


@router.post("/keys/{key_id}/grants")
def key_grant(
    key_id: str,
    endpoint_slug: str = Form(...),
    mandatory_filters: str = Form(""),
    bytes_ceiling_override: str = Form(""),
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    try:
        _check_csrf(get_settings(), principal, csrf)
        filters = json.loads(mandatory_filters) if mandatory_filters.strip() else None
        if filters is not None and not isinstance(filters, list):
            raise ConfigError("mandatory_filters must be a JSON list of filter objects.")
        grant_endpoint(
            db, key_id, endpoint_slug, filters,
            int(bytes_ceiling_override) if bytes_ceiling_override.strip() else None,
            actor_user_id=principal.user_id,
        )
    except (ConfigError, ValueError) as exc:
        db.rollback()
        return _back(f"/admin/keys/{key_id}", error=f"Grant rejected: {exc}")
    return _back(f"/admin/keys/{key_id}", flash=f"Granted access to {endpoint_slug}.")


@router.post("/keys/{key_id}/grants/{endpoint_slug}/revoke")
def key_grant_revoke(
    key_id: str,
    endpoint_slug: str,
    csrf: str = Form(""),
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    try:
        _check_csrf(get_settings(), principal, csrf)
        revoke_grant(db, key_id, endpoint_slug, actor_user_id=principal.user_id)
    except (ConfigError, ValueError) as exc:
        db.rollback()
        return _back(f"/admin/keys/{key_id}", error=str(exc))
    return _back(f"/admin/keys/{key_id}", flash=f"Revoked access to {endpoint_slug}.")


# --------------------------------------------------------------------------
# Observability
# --------------------------------------------------------------------------


@router.get("/audit", response_class=HTMLResponse)
def audit_index(
    request: Request,
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    limit = max(1, min(limit, 500))
    return render(
        request, "audit.html", principal,
        entries=queries.recent_audit(db, limit, max(0, offset)),
        limit=limit, offset=max(0, offset),
    )


@router.get("/usage", response_class=HTMLResponse)
def usage_index(
    request: Request,
    days: int = 7,
    errors_only: bool = False,
    db: Session = Depends(get_db),
    principal: AdminPrincipal = Depends(ui_admin),
) -> Response:
    days = max(1, min(days, 90))
    return render(
        request, "usage.html", principal,
        summary=queries.usage_summary(db, days),
        entries=queries.recent_usage(db, limit=200, errors_only=errors_only),
        days=days, errors_only=errors_only,
    )
