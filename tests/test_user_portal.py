"""User portal (Phase 5): catalogue, generated docs, self-service keys, try-it."""
from __future__ import annotations

import json

import pytest


# ---------------------------------------------------------------- auth ----


def test_portal_requires_sign_in(client):
    assert client.get("/portal/api/endpoints").status_code == 401
    page = client.get("/portal", follow_redirects=False)
    assert page.status_code == 303
    assert page.headers["location"] == "/portal/login"


def test_a_plain_user_is_admitted_to_the_portal_but_not_to_admin(portal_client):
    """The role split: /portal is for everyone, /admin still is not."""
    me = portal_client.get("/portal/api/me")
    assert me.status_code == 200
    assert me.json()["role"] == "user"
    assert portal_client.get("/admin/api/dashboard").status_code == 403


def test_an_admin_can_also_use_the_portal(admin_client):
    assert admin_client.get("/portal/api/me").json()["role"] == "admin"


def test_inactive_user_cannot_sign_in(client, db, api_key):
    user = api_key.user
    user.status = "disabled"
    db.commit()
    response = client.post(
        "/portal/login", data={"email": user.email}, follow_redirects=False
    )
    assert "error=" in response.headers["location"]


# ----------------------------------------------------------- catalogue ----


def test_catalogue_lists_only_granted_endpoints(portal_client, db, endpoint, settings):
    """A second published endpoint the user has no grant on must not appear."""
    import copy

    from app.endpoints_admin import create_endpoint, set_endpoint_status
    from tests.conftest import ENDPOINT_SPEC

    other = copy.deepcopy(ENDPOINT_SPEC)
    other["slug"] = "secret-endpoint"
    other["name"] = "Secret"
    create_endpoint(db, other)
    set_endpoint_status(db, "secret-endpoint", "published")

    listed = portal_client.get("/portal/api/endpoints").json()["endpoints"]
    assert [e["slug"] for e in listed] == ["web-analytics"]

    # And it must not be readable by guessing the slug — same answer as a
    # nonexistent endpoint, so the portal never confirms it exists.
    hidden = portal_client.get("/portal/api/endpoints/secret-endpoint/docs")
    missing = portal_client.get("/portal/api/endpoints/no-such-thing/docs")
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json()["error"]["code"] == missing.json()["error"]["code"]


def test_a_revoked_key_removes_the_endpoint_from_the_catalogue(portal_client, db, granted_key):
    assert portal_client.get("/portal/api/endpoints").json()["endpoints"]
    portal_client.post(f"/portal/api/keys/{granted_key.key_id}/revoke")
    assert portal_client.get("/portal/api/endpoints").json()["endpoints"] == []


# ----------------------------------------------------------------- docs ----


def test_docs_are_generated_from_the_endpoint_config(portal_client, endpoint):
    doc = portal_client.get("/portal/api/endpoints/web-analytics/docs").json()

    assert doc["path"] == "/api/v1/query/web-analytics"
    assert {d["column"] for d in doc["dimensions"]} == {"country", "device_type"}
    assert {m["column"] for m in doc["metrics"]} == {
        "sessions", "pageviews", "pages_per_session"
    }

    # The calculated metric documents its expression, not an opaque name.
    calculated = next(m for m in doc["metrics"] if m["column"] == "pages_per_session")
    assert calculated["calculated"] is True
    assert calculated["expression"] == "pageviews / sessions"

    # Operator lists come from the column config, so docs cannot promise an
    # operator the validator would reject.
    country = next(f for f in doc["filters"] if f["column"] == "country")
    assert country["operators"] == ["eq", "neq", "in"]
    assert "brand" in {f["column"] for f in doc["filters"]}  # filter-only column
    assert "event_date" not in {f["column"] for f in doc["filters"]}  # date, not a filter

    assert doc["dates"]["required"] is True
    assert doc["dates"]["max_span_days"] == endpoint.max_date_span_days
    assert doc["default_filters"] == [
        {"column": "device_type", "operator": "eq", "value": "desktop"}
    ]
    assert "curl -s" in doc["curl"] and "web-analytics" in doc["curl"]
    assert "requests.post" in doc["python"]


def test_the_generated_example_actually_works(portal_client, granted_key):
    """The documented example must be a request the API accepts — otherwise the
    docs are wrong the moment an endpoint's config changes."""
    doc = portal_client.get("/portal/api/endpoints/web-analytics/docs").json()
    response = portal_client.post(
        "/api/v1/query/web-analytics",
        json=doc["example_request"],
        headers={"Authorization": f"Bearer {granted_key.plaintext}"},
    )
    assert response.status_code == 200, response.text


def test_docs_show_the_grant_s_mandatory_filters(portal_client, db, granted_key):
    from app.auth.service import grant_endpoint

    grant_endpoint(
        db, granted_key.key_id, "web-analytics",
        mandatory_filters=[{"column": "brand", "operator": "eq", "value": "nrc"}],
    )
    doc = portal_client.get("/portal/api/endpoints/web-analytics/docs").json()
    assert doc["mandatory_filters"] == [
        {"column": "brand", "operator": "eq", "value": "nrc"}
    ]


def test_sandbox_keys_get_sandbox_limits_in_their_docs(portal_client, db, settings, endpoint):
    from app.auth.service import create_api_key, grant_endpoint, revoke_api_key
    from app.models import ApiKey
    from app.query.pipeline import SANDBOX_BYTES_CEILING, SANDBOX_ROW_CAP

    sandbox, _ = create_api_key(
        db, settings, "consumer@mediahuis.be", label="sbx", env="sbx", is_sandbox=True
    )
    grant_endpoint(db, sandbox.key_id, "web-analytics")
    # Leave the sandbox key as the only live one, so docs render against it.
    for key in db.query(ApiKey).all():
        if not key.is_sandbox:
            revoke_api_key(db, key.key_id)

    doc = portal_client.get("/portal/api/endpoints/web-analytics/docs").json()
    assert doc["limits"]["sandbox"] is True
    assert doc["limits"]["max_limit"] == SANDBOX_ROW_CAP
    assert doc["limits"]["bytes_ceiling"] == SANDBOX_BYTES_CEILING


def test_error_reference_covers_every_code_the_api_can_return(portal_client):
    from app.errors import _DEFAULT_STATUS

    listed = portal_client.get("/portal/api/errors").json()["errors"]
    assert {e["code"] for e in listed} == set(_DEFAULT_STATUS)
    assert all(e["meaning"] for e in listed)


# ------------------------------------------------------ self-service keys ----


def test_user_can_create_and_revoke_their_own_key(portal_client, db):
    created = portal_client.post("/portal/api/keys", json={"label": "mine"})
    assert created.status_code == 201
    payload = created.json()
    assert payload["api_key"].startswith("mh_live_")
    key_id = payload["key_id"]

    # A fresh key reaches nothing until an admin grants it.
    listed = {k["key_id"]: k for k in portal_client.get("/portal/api/keys").json()["keys"]}
    assert listed[key_id]["endpoints"] == []

    assert listed[key_id]["active"] is True
    assert portal_client.post(f"/portal/api/keys/{key_id}/revoke").status_code == 200
    after = {k["key_id"]: k for k in portal_client.get("/portal/api/keys").json()["keys"]}
    assert after[key_id]["active"] is False


def test_sandbox_key_creation_uses_the_sandbox_prefix(portal_client):
    payload = portal_client.post(
        "/portal/api/keys", json={"label": "explore", "is_sandbox": True}
    ).json()
    assert payload["api_key"].startswith("mh_sbx_")
    assert payload["is_sandbox"] is True


def test_users_only_see_and_touch_their_own_keys(portal_client, other_user_key):
    mine = {k["key_id"] for k in portal_client.get("/portal/api/keys").json()["keys"]}
    assert other_user_key.key_id not in mine

    stolen = portal_client.post(f"/portal/api/keys/{other_user_key.key_id}/revoke")
    assert stolen.status_code == 404
    assert other_user_key.revoked_at is None


def test_self_service_key_limit(portal_client):
    from app.portal.api import MAX_SELF_SERVICE_KEYS

    # One key already exists from the fixture.
    for _ in range(MAX_SELF_SERVICE_KEYS - 1):
        assert portal_client.post("/portal/api/keys", json={}).status_code == 201
    refused = portal_client.post("/portal/api/keys", json={})
    assert refused.status_code == 400
    assert "Revoke one first" in refused.json()["error"]["message"]


def test_usage_is_scoped_to_the_caller(portal_client, db, granted_key, other_user_key, client):
    query = {"dimensions": ["country"], "metrics": ["sessions"],
             "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}
    for key in (granted_key, other_user_key):
        client.post("/api/v1/query/web-analytics", json=query,
                    headers={"Authorization": f"Bearer {key.plaintext}"})

    entries = portal_client.get("/portal/api/usage").json()["entries"]
    assert entries
    assert {e["key_id"] for e in entries} == {granted_key.key_id}


# ----------------------------------------------------------- playground ----


def test_playground_runs_the_real_pipeline(portal_client, granted_key, db):
    from app.models import UsageLog

    response = portal_client.post(
        "/portal/api/playground/web-analytics",
        json={"query": {"dimensions": ["country"], "metrics": ["sessions"],
                        "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["rows"] == [{"country": "NL", "sessions": 42}]
    # Default filters apply here exactly as they do on the public endpoint.
    assert body["meta"]["applied_default_filters"] == [
        {"column": "device_type", "operator": "eq", "value": "desktop"}
    ]
    # And the call is logged and charged against the key, not run off the books.
    logged = db.query(UsageLog).filter(UsageLog.api_key_id == granted_key.id).all()
    assert logged and logged[-1].status_code == 200


def test_playground_cannot_reach_an_endpoint_you_are_not_granted(
    portal_client, db, granted_key
):
    import copy

    from app.endpoints_admin import create_endpoint, set_endpoint_status
    from tests.conftest import ENDPOINT_SPEC

    other = copy.deepcopy(ENDPOINT_SPEC)
    other["slug"] = "secret-endpoint"
    create_endpoint(db, other)
    set_endpoint_status(db, "secret-endpoint", "published")

    response = portal_client.post(
        "/portal/api/playground/secret-endpoint",
        json={"query": {"metrics": ["sessions"],
                        "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "not_granted"


def test_playground_cannot_borrow_another_user_s_key(portal_client, other_user_key):
    response = portal_client.post(
        "/portal/api/playground/web-analytics",
        json={"key_id": other_user_key.key_id,
              "query": {"metrics": ["sessions"],
                        "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}},
    )
    assert response.status_code == 401
    assert "do not own" in response.json()["error"]["message"]


def test_playground_prefers_a_sandbox_key(portal_client, db, settings, granted_key):
    from app.auth.service import create_api_key, grant_endpoint

    sandbox, _ = create_api_key(
        db, settings, "consumer@mediahuis.be", label="sbx", env="sbx", is_sandbox=True
    )
    grant_endpoint(db, sandbox.key_id, "web-analytics")

    portal_client.post(
        "/portal/api/playground/web-analytics",
        json={"query": {"metrics": ["sessions"],
                        "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}},
    )
    from app.models import UsageLog

    latest = db.query(UsageLog).order_by(UsageLog.id.desc()).first()
    assert latest.api_key_id == sandbox.id
    assert latest.is_sandbox is True


def test_playground_surfaces_the_error_envelope(portal_client):
    response = portal_client.post(
        "/portal/api/playground/web-analytics", json={"query": {"metrics": []}}
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "missing_metrics"


def test_playground_respects_quotas(portal_client, granted_key, db, settings):
    from app.auth.service import set_quota

    set_quota(db, settings, granted_key.key_id, max_calls_per_day=1)
    payload = {"query": {"metrics": ["sessions"],
                         "date_range": {"start": "2026-06-01", "end": "2026-06-07"}}}
    assert portal_client.post("/portal/api/playground/web-analytics", json=payload).status_code == 200
    second = portal_client.post("/portal/api/playground/web-analytics", json=payload)
    assert second.status_code == 429


# ----------------------------------------------------------- HTML views ----


@pytest.mark.parametrize("path", ["/portal", "/portal/keys", "/portal/errors"])
def test_portal_pages_render(portal_client, path):
    response = portal_client.get(path)
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_docs_and_playground_pages_render(portal_client, endpoint):
    docs = portal_client.get("/portal/docs/web-analytics")
    assert docs.status_code == 200
    assert "pageviews / sessions" in docs.text  # the calculated metric is explained
    assert portal_client.get("/portal/try/web-analytics").status_code == 200


def test_docs_page_for_an_ungranted_endpoint_redirects(portal_client):
    response = portal_client.get("/portal/docs/nope", follow_redirects=False)
    assert response.status_code == 303
    assert "error=" in response.headers["location"]


def test_playground_form_runs_and_renders_rows(portal_client, portal_csrf):
    body = json.dumps({"dimensions": ["country"], "metrics": ["sessions"],
                       "date_range": {"start": "2026-06-01", "end": "2026-06-07"}})
    response = portal_client.post(
        "/portal/try/web-analytics", data={"csrf": portal_csrf, "body": body}
    )
    assert response.status_code == 200
    assert "42" in response.text


def test_playground_form_reports_bad_json(portal_client, portal_csrf):
    response = portal_client.post(
        "/portal/try/web-analytics", data={"csrf": portal_csrf, "body": "{not json"}
    )
    assert response.status_code == 200
    assert "not valid JSON" in response.text


def test_playground_form_requires_csrf(portal_client):
    body = json.dumps({"metrics": ["sessions"]})
    response = portal_client.post("/portal/try/web-analytics", data={"body": body})
    assert "CSRF" in response.text


def test_key_creation_through_the_ui_shows_the_secret_once(portal_client, portal_csrf):
    response = portal_client.post(
        "/portal/keys", data={"csrf": portal_csrf, "label": "ui"}, follow_redirects=False
    )
    assert response.status_code == 303
    page = portal_client.get(response.headers["location"])
    assert "never be shown again" in page.text
