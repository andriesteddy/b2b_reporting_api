"""Browser authentication for both portals (brief Section 11.1 pending).

Shared by the admin portal (``/admin``, admins only) and the user portal
(``/portal``, any active user).

The SSO decision (Mediahuis IdP vs Google Identity Platform) is still open, so
identity resolution sits behind ``IdentityProvider``. Everything downstream —
routes, templates, audit actor ids — only sees an ``AdminPrincipal``, so
swapping the provider is a one-file change.

Providers:

- ``dev``    — a local login form; any known active user may sign in. Refuses
               to load unless ``APP_ENVIRONMENT`` is ``dev``.
- ``header`` — a trusted, proxy-verified email header. This is the Cloud Run +
               IAP shape (``X-Goog-Authenticated-User-Email``): IAP terminates
               the SSO flow and the header is only trustworthy because the
               service is not reachable except through the load balancer.
- ``oidc``   — placeholder that raises on use; the code-flow implementation
               lands once the IdP is chosen.

Sessions are signed cookies (HMAC-SHA256 over ``email|issued_at``) — no server
side session table, and no third-party dependency. CSRF is a per-session token
derived from the same secret and required on every mutating form post.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Protocol

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.models import User

SESSION_COOKIE = "mh_admin_session"
IAP_EMAIL_HEADER = "x-goog-authenticated-user-email"


class AdminAuthError(Exception):
    """No valid operator identity; the caller decides redirect vs 401."""


class AdminForbidden(Exception):
    """Authenticated, but lacking the required role."""


@dataclass(frozen=True)
class AdminPrincipal:
    user_id: int
    email: str
    name: str | None
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _secret(settings: Settings) -> bytes:
    if settings.admin_session_secret:
        return settings.admin_session_secret.encode()
    if settings.environment != "dev":
        raise RuntimeError(
            "APP_ADMIN_SESSION_SECRET must be set outside dev; sessions would "
            "otherwise be signed with an ephemeral per-process key."
        )
    # Dev convenience: a per-process key. Restarting logs everyone out.
    return _dev_secret()


_DEV_SECRET: bytes | None = None


def _dev_secret() -> bytes:
    global _DEV_SECRET
    if _DEV_SECRET is None:
        import secrets as _s

        _DEV_SECRET = _s.token_bytes(32)
    return _DEV_SECRET


def _sign(secret: bytes, payload: bytes) -> str:
    return _b64e(hmac.new(secret, payload, hashlib.sha256).digest())


def issue_session(settings: Settings, email: str) -> str:
    payload = json.dumps({"email": email, "iat": int(time.time())}, separators=(",", ":")).encode()
    return f"{_b64e(payload)}.{_sign(_secret(settings), payload)}"


def read_session(settings: Settings, cookie: str | None) -> str | None:
    """Return the signed-in email, or None if absent/tampered/expired."""
    if not cookie or "." not in cookie:
        return None
    encoded, signature = cookie.rsplit(".", 1)
    try:
        payload = _b64d(encoded)
    except Exception:
        return None
    if not hmac.compare_digest(_sign(_secret(settings), payload), signature):
        return None
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    if int(time.time()) - int(data.get("iat", 0)) > settings.admin_session_ttl_seconds:
        return None
    email = data.get("email")
    return email if isinstance(email, str) else None


def csrf_token(settings: Settings, email: str) -> str:
    return _sign(_secret(settings), f"csrf:{email}".encode())


def verify_csrf(settings: Settings, email: str, presented: str | None) -> bool:
    return bool(presented) and hmac.compare_digest(csrf_token(settings, email), presented)


class IdentityProvider(Protocol):
    """Resolves the operator's email for a request, or None if not signed in."""

    name: str
    interactive_login: bool

    def email_for(self, request: Request, settings: Settings) -> str | None: ...


class DevProvider:
    name = "dev"
    interactive_login = True

    def email_for(self, request: Request, settings: Settings) -> str | None:
        return read_session(settings, request.cookies.get(SESSION_COOKIE))


class HeaderProvider:
    """Trusts an email header set by an authenticating proxy (IAP)."""

    name = "header"
    interactive_login = False

    def email_for(self, request: Request, settings: Settings) -> str | None:
        raw = request.headers.get(settings.admin_auth_header or IAP_EMAIL_HEADER)
        if not raw:
            return None
        # IAP sends "accounts.google.com:someone@example.com".
        return raw.rsplit(":", 1)[-1].strip().lower() or None


class OidcProvider:
    name = "oidc"
    interactive_login = True

    def email_for(self, request: Request, settings: Settings) -> str | None:
        raise AdminAuthError(
            "The OIDC provider is not implemented yet — the IdP choice (brief "
            "Section 11.1) is still open. Set APP_ADMIN_AUTH_PROVIDER to 'header' "
            "(IAP) or 'dev'."
        )


_PROVIDERS: dict[str, type] = {
    "dev": DevProvider,
    "header": HeaderProvider,
    "oidc": OidcProvider,
}


def get_provider(settings: Settings | None = None) -> IdentityProvider:
    settings = settings or get_settings()
    choice = settings.admin_auth_provider
    if choice not in _PROVIDERS:
        raise RuntimeError(
            f"Unknown APP_ADMIN_AUTH_PROVIDER {choice!r}; expected one of {sorted(_PROVIDERS)}."
        )
    if choice == "dev" and settings.environment != "dev":
        raise RuntimeError(
            "The 'dev' admin auth provider is refused outside APP_ENVIRONMENT=dev."
        )
    return _PROVIDERS[choice]()  # type: ignore[return-value]


def resolve_user(
    request: Request, db: Session, settings: Settings | None = None
) -> AdminPrincipal:
    """Resolve a signed-in, active user of either role. Raises AdminAuthError."""
    settings = settings or get_settings()
    email = get_provider(settings).email_for(request, settings)
    if not email:
        raise AdminAuthError("Not signed in.")
    user = db.scalar(select(User).where(User.email == email))
    if user is None or user.status != "active":
        raise AdminAuthError(f"No active portal user for {email}.")
    return AdminPrincipal(user.id, user.email, user.name, user.role)


def resolve_principal(
    request: Request, db: Session, settings: Settings | None = None
) -> AdminPrincipal:
    """Resolve + authorise an admin. Raises AdminAuthError / AdminForbidden.

    The role is looked up per request rather than carried in the cookie, so a
    downgrade takes effect on the operator's very next call.
    """
    principal = resolve_user(request, db, settings)
    if not principal.is_admin:
        raise AdminForbidden(f"{principal.email} is not an admin.")
    return principal


def require_admin(request: Request, db: Session = Depends(get_db)) -> AdminPrincipal:
    """FastAPI dependency for admin routes."""
    return resolve_principal(request, db, get_settings())


def require_user(request: Request, db: Session = Depends(get_db)) -> AdminPrincipal:
    """FastAPI dependency for user-portal routes (admins included)."""
    return resolve_user(request, db, get_settings())
