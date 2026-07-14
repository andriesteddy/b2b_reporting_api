"""End-to-end tests for POST /api/v1/query/{slug} with a fake BigQuery executor."""
from sqlalchemy import select

from app.models import UsageLog


def _query(client, key, slug="web-analytics", body=None):
    return client.post(
        f"/api/v1/query/{slug}",
        headers={"Authorization": f"Bearer {key}"},
        json=body or {"dimensions": ["country"], "metrics": ["sessions"],
                      "date_range": {"start": "2026-06-01", "end": "2026-06-30"}},
    )


def test_happy_path(client, db, granted_key, fake_executor):
    resp = _query(client, granted_key.plaintext)
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["rows"] == [{"country": "NL", "sessions": 42}]
    meta = payload["meta"]
    assert meta["row_count"] == 1
    assert meta["applied_default_filters"] == [
        {"column": "device_type", "operator": "eq", "value": "desktop"}
    ]
    assert meta["date_range"] == {"start": "2026-06-01", "end": "2026-06-30"}
    assert meta["correlation_id"]
    # one dry run + one execution reached the (fake) BigQuery client
    assert len(fake_executor.dry_run_calls) == 1
    assert len(fake_executor.execute_calls) == 1
    log = db.scalar(select(UsageLog).where(UsageLog.status_code == 200))
    assert log is not None and log.bytes_estimated == 1024 and log.row_count_returned == 1


def test_missing_bearer_token(client, endpoint):
    resp = client.post("/api/v1/query/web-analytics", json={"metrics": ["sessions"]})
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_key"


def test_unknown_key(client, endpoint):
    resp = _query(client, "mh_live_aaaaaaaa" + "b" * 32)
    assert resp.status_code == 401


def test_not_granted(client, db, endpoint, api_key):
    resp = _query(client, api_key.plaintext)
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "not_granted"


def test_unknown_endpoint_404(client, granted_key):
    resp = _query(client, granted_key.plaintext, slug="nope")
    assert resp.status_code == 404


def test_invalid_column_names_offender(client, granted_key):
    resp = _query(client, granted_key.plaintext,
                  body={"metrics": ["sessions"], "dimensions": ["nonexistent"]})
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == "invalid_column"
    assert "nonexistent" in err["message"]


def test_bytes_ceiling_exceeded(client, db, granted_key, fake_executor, settings):
    fake_executor.dry_run_bytes = settings.default_bytes_ceiling + 1
    resp = _query(client, granted_key.plaintext)
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "bytes_ceiling_exceeded"
    assert len(fake_executor.execute_calls) == 0  # never executed
    log = db.scalar(select(UsageLog).where(UsageLog.error_code == "bytes_ceiling_exceeded"))
    assert log is not None and log.bytes_estimated == settings.default_bytes_ceiling + 1


def test_degraded_endpoint_409(client, db, endpoint, granted_key):
    endpoint.status = "degraded"
    db.commit()
    resp = _query(client, granted_key.plaintext)
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "endpoint_degraded"


def test_draft_endpoint_hidden(client, db, endpoint, granted_key):
    endpoint.status = "draft"
    db.commit()
    resp = _query(client, granted_key.plaintext)
    assert resp.status_code == 404


def test_grant_mandatory_filter_injected(client, db, endpoint, api_key, fake_executor):
    from app.auth.service import grant_endpoint

    grant_endpoint(db, api_key.key_id, endpoint.slug,
                   mandatory_filters=[{"column": "brand", "operator": "eq", "value": "metro"}])
    resp = _query(client, api_key.plaintext)
    assert resp.status_code == 200
    sql, params, _ = fake_executor.execute_calls[0]
    assert "`brand` = @" in sql
    assert any(p.value == "metro" for p in params)


def test_default_lookback_applied_when_range_omitted(client, granted_key, fake_executor):
    resp = _query(client, granted_key.plaintext, body={"metrics": ["sessions"]})
    assert resp.status_code == 200
    meta = resp.json()["meta"]
    assert meta["date_range"] is not None  # default lookback filled in
    sql, _, _ = fake_executor.execute_calls[0]
    assert "`event_date` >= @dr_start" in sql


def test_quota_exceeded_returns_429(client, db, granted_key, settings):
    from app.quotas import get_or_create_quota

    quota = get_or_create_quota(db, granted_key.id, settings)
    quota.max_calls_per_day = 1
    db.commit()
    assert _query(client, granted_key.plaintext).status_code == 200
    resp = _query(client, granted_key.plaintext)
    assert resp.status_code == 429
    assert resp.json()["error"]["code"] == "quota_exceeded"


def test_malformed_body_envelope(client, granted_key):
    resp = _query(client, granted_key.plaintext, body={"metrics": "sessions"})
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "invalid_request"
