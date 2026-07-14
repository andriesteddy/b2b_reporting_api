import datetime as dt

import pytest

from app.auth.keys import authenticate_key, generate_key, parse_key
from app.errors import ApiError, ErrorCode
from app.models import utcnow
from app import quotas


def test_key_format():
    full_key, key_id, key_hash = generate_key()
    assert full_key.startswith("mh_live_")
    assert full_key[8:16] == key_id
    assert len(key_hash) == 64
    assert parse_key(full_key) == key_id


def test_malformed_key_rejected():
    with pytest.raises(ApiError):
        parse_key("not-a-key")
    with pytest.raises(ApiError):
        parse_key("mh_live_short")


def test_authenticate_happy_path(db, api_key):
    key = authenticate_key(db, api_key.plaintext)
    assert key.id == api_key.id
    assert key.last_used_at is not None


def test_authenticate_wrong_secret_same_key_id(db, api_key):
    tampered = api_key.plaintext[:-4] + "XXXX"
    with pytest.raises(ApiError) as exc:
        authenticate_key(db, tampered)
    assert exc.value.code == ErrorCode.INVALID_KEY


def test_revoked_key_rejected(db, api_key):
    api_key.revoked_at = utcnow()
    db.commit()
    with pytest.raises(ApiError) as exc:
        authenticate_key(db, api_key.plaintext)
    assert exc.value.code == ErrorCode.INVALID_KEY


def test_expired_key_rejected(db, api_key):
    api_key.expires_at = utcnow() - dt.timedelta(days=1)
    db.commit()
    with pytest.raises(ApiError) as exc:
        authenticate_key(db, api_key.plaintext)
    assert exc.value.code == ErrorCode.KEY_EXPIRED


def test_burst_rate_limit(db, settings, api_key, monkeypatch):
    monkeypatch.setattr(settings, "burst_calls_per_minute", 3)
    for _ in range(3):
        quotas.check_and_count_call(db, api_key.id, settings)
    with pytest.raises(ApiError) as exc:
        quotas.check_and_count_call(db, api_key.id, settings)
    assert exc.value.code == ErrorCode.RATE_LIMITED


def test_daily_call_quota(db, settings, api_key):
    quota = quotas.get_or_create_quota(db, api_key.id, settings)
    quota.max_calls_per_day = 2
    db.commit()
    quotas.check_and_count_call(db, api_key.id, settings)
    quotas.check_and_count_call(db, api_key.id, settings)
    with pytest.raises(ApiError) as exc:
        quotas.check_and_count_call(db, api_key.id, settings)
    assert exc.value.code == ErrorCode.QUOTA_EXCEEDED


def test_bytes_quota_blocks_next_call(db, settings, api_key):
    quota = quotas.get_or_create_quota(db, api_key.id, settings)
    quota.max_bytes_scanned_per_day = 100
    db.commit()
    quotas.check_and_count_call(db, api_key.id, settings)
    quotas.add_bytes_scanned(db, api_key.id, 150)
    db.commit()
    with pytest.raises(ApiError) as exc:
        quotas.check_and_count_call(db, api_key.id, settings)
    assert exc.value.details["quota"] == "bytes_scanned_per_day"


def test_rejected_call_still_counts(db, settings, api_key):
    quota = quotas.get_or_create_quota(db, api_key.id, settings)
    quota.max_calls_per_day = 1
    db.commit()
    quotas.check_and_count_call(db, api_key.id, settings)
    with pytest.raises(ApiError):
        quotas.check_and_count_call(db, api_key.id, settings)
    db.rollback()  # what the pipeline does on ApiError
    from app.models import QuotaCounter

    counter = db.query(QuotaCounter).filter_by(api_key_id=api_key.id).one()
    assert counter.calls == 2  # increment survived the rollback
