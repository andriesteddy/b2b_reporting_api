"""API key generation and verification (brief Section 2.3).

Format: mh_<env>_<8-char key id><32-char random body>, e.g.
    mh_live_a1b2c3d4X9...   (env: live | test | sbx for sandbox keys)

Only the SHA-256 hash of the full key is stored; the short key id is stored in
plaintext for support/log correlation and revocation without the secret.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import re
import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import ApiError, ErrorCode
from app.models import ApiKey, utcnow

_ALPHABET = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # unambiguous base56
KEY_ID_LEN = 8
SECRET_LEN = 32
_KEY_RE = re.compile(r"^mh_(live|test|sbx)_([A-Za-z0-9]{8})([A-Za-z0-9]{24,})$")


def _rand(n: int) -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(n))


def hash_key(full_key: str) -> str:
    return hashlib.sha256(full_key.encode()).hexdigest()


def generate_key(env: str = "live") -> tuple[str, str, str]:
    """Return (full_key, key_id, key_hash). full_key is shown exactly once."""
    key_id = _rand(KEY_ID_LEN)
    full_key = f"mh_{env}_{key_id}{_rand(SECRET_LEN)}"
    return full_key, key_id, hash_key(full_key)


def parse_key(presented: str) -> str:
    """Extract the key id from a presented bearer token; raise invalid_key otherwise."""
    m = _KEY_RE.match(presented.strip())
    if not m:
        raise ApiError(ErrorCode.INVALID_KEY, "Malformed API key.")
    return m.group(2)


def authenticate_key(db: Session, presented: str) -> ApiKey:
    """Hash lookup by key id + constant-time hash compare + status checks."""
    key_id = parse_key(presented)
    key = db.scalar(select(ApiKey).where(ApiKey.key_id == key_id))
    if key is None or not hmac.compare_digest(key.key_hash, hash_key(presented.strip())):
        raise ApiError(ErrorCode.INVALID_KEY, "Unknown or invalid API key.")
    if key.revoked_at is not None:
        raise ApiError(ErrorCode.INVALID_KEY, "This API key has been revoked.")
    if key.expires_at is not None:
        expires = key.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=dt.timezone.utc)
        if expires <= utcnow():
            raise ApiError(ErrorCode.KEY_EXPIRED, "This API key has expired.")
    key.last_used_at = utcnow()
    return key
