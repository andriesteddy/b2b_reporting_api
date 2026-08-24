"""Jinja setup shared by the admin and user portals.

Both portals render server-side with the same filters and the same flash/CSRF
conventions; only the templates and the navigation differ.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.webauth import AdminPrincipal, csrf_token, verify_csrf


class CsrfError(ValueError):
    """A mutating form post arrived without a valid token."""


class Redirect(Exception):
    """Raised to bounce a browser somewhere else (sign-in, mostly)."""

    def __init__(self, location: str):
        self.location = location


def bytes_human(value: int | None) -> str:
    if not value:
        return "0 B"
    step = 1024.0
    amount = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if amount < step or unit == "PB":
            return f"{amount:,.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= step
    return f"{amount:.1f} PB"


def build_templates(directory: Path) -> Jinja2Templates:
    templates = Jinja2Templates(directory=str(directory))
    templates.env.filters["bytes_human"] = bytes_human
    templates.env.filters["pretty_json"] = (
        lambda v: json.dumps(v, indent=2, default=str) if v else ""
    )
    return templates


def render(
    templates: Jinja2Templates,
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


def check_csrf(principal: AdminPrincipal, token: str | None) -> None:
    if not verify_csrf(get_settings(), principal.email, token):
        raise CsrfError("CSRF token missing or invalid — reload the page and retry.")


def back(path: str, flash: str = "", error: str = "") -> RedirectResponse:
    params = {k: v for k, v in (("flash", flash), ("error", error)) if v}
    suffix = f"?{urlencode(params)}" if params else ""
    return RedirectResponse(f"{path}{suffix}", status_code=303)
