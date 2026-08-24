"""Admin portal (Phase 4): auth, JSON API, HTML views, scheduled jobs."""
from __future__ import annotations

import copy
import json

import pytest

from tests.conftest import ENDPOINT_SPEC


# ---------------------------------------------------------------- auth ----


def test_admin_requires_sign_in(client):
    assert client.get("/admin/api/dashboard").status_code == 401
    page = client.get("/admin", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/admin/login"


def test_non_admin_user_is_refused(client, db, settings, api_key):
    """api_key's owner is a plain 'user' — the login form must not admit them."""
    response = client.post(
        "/admin/login", data={"email": "consumer@mediahuis.be"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert client.get("/admin/api/dashboard").status_code == 401


def test_role_downgrade_blocks_an_existing_session(admin_client, db, admin_user):
    """Authorisation is re-checked per request, not baked into the cookie."""
    assert admin_client.get("/admin/api/me").status_code == 200
    admin_user.role = "user"
    db.commit()
    response = admin_client.get("/admin/api/me")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_granted"


def test_tampered_session_cookie_is_rejected(admin_client):
    from app.admin.auth import SESSION_COOKIE

    cookie = admin_client.cookies[SESSION_COOKIE]
    payload, _signature = cookie.rsplit(".", 1)
    admin_client.cookies.set(SESSION_COOKIE, f"{payload}.deadbeef")
    assert admin_client.get("/admin/api/me").status_code == 401


def test_expired_session_is_rejected(admin_client, settings, monkeypatch):
    import app.admin.auth as auth

    monkeypatch.setattr(settings, "admin_session_ttl_seconds", 0)
    monkeypatch.setattr(auth.time, "time", lambda: 10**10)
    assert admin_client.get("/admin/api/me").status_code == 401


def test_dev_provider_refused_outside_dev(settings, monkeypatch):
    from app.admin.auth import get_provider

    monkeypatch.setattr(settings, "environment", "prod")
    with pytest.raises(RuntimeError, match="refused outside"):
        get_provider(settings)


def test_header_provider_reads_the_iap_header(db, settings, admin_user, monkeypatch):
    """The Cloud Run + IAP shape: identity arrives as a proxy-verified header."""
    from fastapi.testclient import TestClient

    from app.main import app

    monkeypatch.setattr(settings, "admin_auth_provider", "header")
    with TestClient(app) as client:
        assert client.get("/admin/api/me").status_code == 401
        response = client.get(
            "/admin/api/me",
            headers={"x-goog-authenticated-user-email": "accounts.google.com:admin@mediahuis.be"},
        )
    assert response.status_code == 200
    assert response.json()["email"] == "admin@mediahuis.be"


def test_session_secret_required_outside_dev(settings, monkeypatch):
    from app.admin.auth import issue_session

    monkeypatch.setattr(settings, "environment", "prod")
    monkeypatch.setattr(settings, "admin_session_secret", "")
    with pytest.raises(RuntimeError, match="ADMIN_SESSION_SECRET"):
        issue_session(settings, "admin@mediahuis.be")


# ------------------------------------------------------- endpoints API ----


def test_create_publish_and_read_endpoint(admin_client, db, fake_executor):
    spec = copy.deepcopy(ENDPOINT_SPEC)
    created = admin_client.post("/admin/api/endpoints", json=spec)
    assert created.status_code == 201
    assert created.json()["status"] == "draft"

    # Publishing runs the pruning check first; here the filter cuts bytes hard.
    fake_executor.dry_run_bytes = [1_000_000, 10_000]
    published = admin_client.post(
        "/admin/api/endpoints/web-analytics/status", json={"status": "published"}
    )
    assert published.status_code == 200
    body = published.json()
    assert body["status"] == "published"
    assert body["pruning"]["warning"] is False

    detail = admin_client.get("/admin/api/endpoints/web-analytics").json()
    assert detail["pruning"]["warning"] is False
    assert {c["column_name"] for c in detail["columns"]} == {
        c["column_name"] for c in spec["columns"]
    }


def test_publish_records_a_pruning_warning(admin_client, fake_executor):
    admin_client.post("/admin/api/endpoints", json=copy.deepcopy(ENDPOINT_SPEC))
    fake_executor.dry_run_bytes = [1_000_000, 990_000]  # filter barely helps
    body = admin_client.post(
        "/admin/api/endpoints/web-analytics/status", json={"status": "published"}
    ).json()
    assert body["pruning"]["warning"] is True
    assert admin_client.get("/admin/api/endpoints/web-analytics").json()["pruning"]["warning"]


def test_save_time_validation_is_reported_to_the_admin(admin_client):
    spec = copy.deepcopy(ENDPOINT_SPEC)
    spec["columns"][-1]["calculation_expression"] = "pageviews / (sessions"
    response = admin_client.post("/admin/api/endpoints", json=spec)
    assert response.status_code == 400
    envelope = response.json()["error"]
    assert envelope["code"] == "invalid_request"
    assert "pages_per_session" in envelope["details"]["reason"]


def test_sql_injection_attempt_in_a_column_name_is_refused(admin_client):
    spec = copy.deepcopy(ENDPOINT_SPEC)
    spec["columns"].append({"column_name": "x`; DROP TABLE t; --", "role": "dimension"})
    response = admin_client.post("/admin/api/endpoints", json=spec)
    assert response.status_code == 400
    assert "Invalid column name" in response.json()["error"]["details"]["reason"]


def test_update_endpoint_bumps_version_and_audits(admin_client, endpoint):
    spec = copy.deepcopy(ENDPOINT_SPEC)
    spec["description"] = "Now with a better description."
    updated = admin_client.put("/admin/api/endpoints/web-analytics", json=spec)
    assert updated.status_code == 200
    assert updated.json()["version"] == endpoint.version + 1

    actions = [e["action"] for e in admin_client.get("/admin/api/audit").json()["entries"]]
    assert "endpoint.update" in actions


def test_endpoint_checks_can_be_run_on_demand(admin_client, endpoint, fake_executor):
    fake_executor.rows = [{"column_name": "country", "data_type": "STRING"}]
    drift = admin_client.post("/admin/api/endpoints/web-analytics/checks/drift").json()
    assert drift["degraded"] is True
    assert "sessions" in drift["missing_columns"]
    assert drift["status"] == "degraded"

    assert admin_client.post(
        "/admin/api/endpoints/web-analytics/checks/nonsense"
    ).status_code == 400


def test_unknown_endpoint_is_a_404(admin_client):
    assert admin_client.get("/admin/api/endpoints/nope").status_code == 404


# ------------------------------------------------- keys, grants, quotas ----


def test_key_lifecycle_through_the_api(admin_client, endpoint, db):
    admin_client.post("/admin/api/users", json={"email": "team@mediahuis.be", "name": "Team"})
    created = admin_client.post(
        "/admin/api/keys", json={"user_email": "team@mediahuis.be", "label": "dash"}
    )
    assert created.status_code == 201
    payload = created.json()
    full_key, key_id = payload["api_key"], payload["key_id"]
    assert full_key.startswith("mh_live_")

    # The plaintext is never retrievable again.
    assert "api_key" not in admin_client.get(f"/admin/api/keys/{key_id}").json()

    granted = admin_client.post(
        f"/admin/api/keys/{key_id}/grants",
        json={"endpoint_slug": "web-analytics",
              "mandatory_filters": [{"column": "brand", "operator": "eq", "value": "nrc"}]},
    )
    assert granted.status_code == 201

    # The grant is live on the faceless API immediately.
    query = {"dimensions": ["country"], "metrics": ["sessions"],
             "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}
    ok = admin_client.post(
        "/api/v1/query/web-analytics", json=query, headers={"Authorization": f"Bearer {full_key}"}
    )
    assert ok.status_code == 200

    admin_client.delete(f"/admin/api/keys/{key_id}/grants/web-analytics")
    denied = admin_client.post(
        "/api/v1/query/web-analytics", json=query, headers={"Authorization": f"Bearer {full_key}"}
    )
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "not_granted"

    admin_client.post(f"/admin/api/keys/{key_id}/revoke")
    assert admin_client.get(f"/admin/api/keys/{key_id}").json()["active"] is False


def test_invalid_mandatory_filter_is_refused(admin_client, granted_key):
    response = admin_client.post(
        f"/admin/api/keys/{granted_key.key_id}/grants",
        json={"endpoint_slug": "web-analytics",
              "mandatory_filters": [{"column": "country", "operator": "regex", "value": ".*"}]},
    )
    assert response.status_code == 400


def test_quota_override_is_enforced_by_the_pipeline(admin_client, granted_key):
    response = admin_client.put(
        f"/admin/api/keys/{granted_key.key_id}/quota", json={"max_calls_per_day": 1}
    )
    assert response.status_code == 200

    query = {"dimensions": ["country"], "metrics": ["sessions"],
             "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}
    headers = {"Authorization": f"Bearer {granted_key.plaintext}"}
    assert admin_client.post("/api/v1/query/web-analytics", json=query, headers=headers).status_code == 200
    second = admin_client.post("/api/v1/query/web-analytics", json=query, headers=headers)
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "quota_exceeded"


def test_quota_rejects_nonsense_values(admin_client, granted_key):
    assert admin_client.put(
        f"/admin/api/keys/{granted_key.key_id}/quota", json={"max_calls_per_day": 0}
    ).status_code == 400  # the app's own invalid_request envelope


# ------------------------------------------------------- observability ----


def test_dashboard_and_usage_reflect_real_traffic(admin_client, granted_key):
    query = {"dimensions": ["country"], "metrics": ["sessions"],
             "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}
    admin_client.post("/api/v1/query/web-analytics", json=query,
                      headers={"Authorization": f"Bearer {granted_key.plaintext}"})
    admin_client.post("/api/v1/query/web-analytics", json={"metrics": []},
                      headers={"Authorization": f"Bearer {granted_key.plaintext}"})

    dashboard = admin_client.get("/admin/api/dashboard").json()
    assert dashboard["usage"]["calls"] >= 2
    assert dashboard["usage"]["errors"] >= 1
    assert dashboard["endpoints"]["published"] == 1

    usage = admin_client.get("/admin/api/usage?errors_only=true").json()
    assert usage["entries"]
    assert all(e["status_code"] >= 400 for e in usage["entries"])


# ---------------------------------------------------------- HTML views ----


@pytest.mark.parametrize(
    "path",
    ["/admin", "/admin/endpoints", "/admin/endpoints/new", "/admin/keys", "/admin/users",
     "/admin/usage", "/admin/audit"],
)
def test_html_pages_render(admin_client, endpoint, path):
    response = admin_client.get(path)
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_endpoint_and_key_detail_pages_render(admin_client, granted_key, endpoint):
    assert admin_client.get(f"/admin/endpoints/{endpoint.slug}").status_code == 200
    assert admin_client.get(f"/admin/keys/{granted_key.key_id}").status_code == 200
    assert admin_client.get(f"/admin/endpoints/{endpoint.slug}/edit").status_code == 200


def test_create_endpoint_through_the_html_form(admin_client, csrf, db):
    """The column table posts parallel field lists; blank rows are dropped."""
    rows = [
        # (name, role, data_type, aggregation, calculated, expression, operators, display)
        ("event_date", "date", "date", "", "", "", "", ""),
        ("brand", "dimension", "string", "", "", "", "eq, in", "Brand"),
        ("subscriptions", "metric", "int64", "sum", "", "", "", ""),
        # a spare row the admin never filled in
        ("", "dimension", "", "", "", "", "", ""),
    ]
    form = {
        "csrf": csrf, "name": "Subs", "slug": "subs",
        "source_ref": "mh-project.analytics.subs_view", "source_type": "view",
        "date_column": "event_date", "date_column_type": "date",
        "timezone": "Europe/Amsterdam",
        "default_lookback_days": "30", "max_date_span_days": "366",
        "default_limit": "1000", "max_limit": "10000",
        "default_filters": json.dumps([{"column": "brand", "operator": "eq", "value": "nrc"}]),
        "column_name": [r[0] for r in rows],
        "column_role": [r[1] for r in rows],
        "column_data_type": [r[2] for r in rows],
        "column_aggregation": [r[3] for r in rows],
        "column_is_calculated": [r[4] for r in rows],
        "column_expression": [r[5] for r in rows],
        "column_operators": [r[6] for r in rows],
        "column_display_name": [r[7] for r in rows],
        "column_description": ["" for _ in rows],
    }
    response = admin_client.post("/admin/endpoints", data=form, follow_redirects=False)
    assert response.status_code == 303, response.headers.get("location")
    assert response.headers["location"].startswith("/admin/endpoints/subs")

    created = admin_client.get("/admin/api/endpoints/subs").json()
    assert [c["column_name"] for c in created["columns"]] == [
        "brand", "event_date", "subscriptions"
    ]
    assert created["columns"][0]["allowed_operators"] == ["eq", "in"]
    assert created["default_filters"] == [{"column": "brand", "operator": "eq", "value": "nrc"}]
    assert created["status"] == "draft"


def test_html_form_reports_validation_errors_instead_of_500ing(admin_client, csrf):
    response = admin_client.post(
        "/admin/endpoints",
        data={"csrf": csrf, "name": "Bad", "slug": "Bad Slug", "source_ref": "not-qualified",
              "column_name": "x", "column_role": "dimension"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]


def test_html_mutations_require_a_csrf_token(admin_client, endpoint):
    response = admin_client.post(
        f"/admin/endpoints/{endpoint.slug}/status",
        data={"status": "archived"}, follow_redirects=False,
    )
    assert response.status_code == 303
    assert "CSRF" in response.headers["location"]
    assert endpoint.status == "published"


def test_key_created_in_the_ui_is_shown_once(admin_client, csrf, api_key):
    response = admin_client.post(
        "/admin/keys",
        data={"csrf": csrf, "user_email": "consumer@mediahuis.be", "label": "ui", "env": "live"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "new_key%3Amh_live_" in response.headers["location"]
    page = admin_client.get(response.headers["location"])
    assert "never be shown again" in page.text


# ------------------------------------------------------- scheduled jobs ----


def test_daily_job_marks_drift_and_recovers(client, db, endpoint, fake_executor, settings, monkeypatch):
    monkeypatch.setattr(settings, "scheduler_token", "s3cret")
    headers = {"Authorization": "Bearer s3cret"}

    fake_executor.rows = [{"column_name": "country", "data_type": "STRING"}]
    result = client.post("/admin/tasks/daily", headers=headers).json()
    assert result["schema_drift"]["checked"] == 1
    db.refresh(endpoint)
    assert endpoint.status == "degraded"

    # A degraded endpoint answers with a clean envelope, never a raw BQ error.
    fake_executor.rows = [
        {"column_name": c.column_name, "data_type": (c.data_type or "").upper()}
        for c in endpoint.columns if not c.is_calculated
    ]
    client.post("/admin/tasks/daily", headers=headers)
    db.refresh(endpoint)
    assert endpoint.status == "published"


def test_scheduled_jobs_require_authorisation(client):
    assert client.post("/admin/tasks/daily").status_code == 401
    assert client.post("/admin/tasks/weekly").status_code == 401


def test_scheduler_token_is_not_bypassable_when_unset(client, settings):
    from app.admin.tasks import verify_scheduler_token

    assert verify_scheduler_token("", None) is False
    assert verify_scheduler_token("", "") is False
    assert verify_scheduler_token("abc", "abd") is False
    assert verify_scheduler_token("abc", "abc") is True


def test_admin_session_can_run_the_jobs_manually(admin_client, endpoint, fake_executor):
    fake_executor.rows = [
        {"column_name": c.column_name, "data_type": (c.data_type or "").upper()}
        for c in endpoint.columns if not c.is_calculated
    ]
    assert admin_client.post("/admin/tasks/daily").status_code == 200


def test_weekly_job_survives_one_broken_source(admin_client, db, endpoint, fake_executor):
    class Boom(Exception):
        pass

    def explode(sql, params):
        raise Boom("dry run refused")

    fake_executor.dry_run = explode
    result = admin_client.post("/admin/tasks/weekly").json()
    assert result["pruning"]["checked"] == 0
    assert result["pruning"]["failed"][0]["slug"] == "web-analytics"
