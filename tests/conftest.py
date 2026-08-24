from __future__ import annotations

import os

import pytest


@pytest.fixture()
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DATABASE_URL", f"sqlite:///{tmp_path}/test.db")
    monkeypatch.setenv("APP_ENVIRONMENT", "dev")
    from app.config import get_settings
    from app.db import reset_engine_for_tests

    get_settings.cache_clear()
    reset_engine_for_tests()
    yield get_settings()
    get_settings.cache_clear()
    reset_engine_for_tests()


@pytest.fixture()
def db(settings):
    from app.db import get_engine, get_session_factory
    from app.models import Base

    Base.metadata.create_all(get_engine())
    session = get_session_factory()()
    yield session
    session.close()


class FakeExecutor:
    """Records SQL/params; returns configurable dry-run bytes and rows."""

    def __init__(self, dry_run_bytes: int = 1024, rows: list[dict] | None = None):
        self.dry_run_bytes = dry_run_bytes
        self.rows = rows if rows is not None else [{"country": "NL", "sessions": 42}]
        self.dry_run_calls: list[tuple[str, list]] = []
        self.execute_calls: list[tuple[str, list, float]] = []

    def dry_run(self, sql, params):
        self.dry_run_calls.append((sql, params))
        if isinstance(self.dry_run_bytes, list):
            return self.dry_run_bytes[len(self.dry_run_calls) - 1]
        return self.dry_run_bytes

    def execute(self, sql, params, timeout_seconds):
        from app.query.executor import QueryResult

        self.execute_calls.append((sql, params, timeout_seconds))
        return QueryResult(rows=self.rows, total_bytes_processed=self.dry_run_calls and 2048 or 0)


@pytest.fixture()
def fake_executor():
    return FakeExecutor()


ENDPOINT_SPEC = {
    "name": "Web Analytics",
    "slug": "web-analytics",
    "description": "Sessions and pageviews by country/device.",
    "source_ref": "mh-project.analytics.web_stats_view",
    "source_type": "view",
    "date_column": "event_date",
    "date_column_type": "date",
    "timezone": "Europe/Amsterdam",
    "default_lookback_days": 30,
    "max_date_span_days": 366,
    "default_limit": 1000,
    "max_limit": 10000,
    "default_filters": [{"column": "device_type", "operator": "eq", "value": "desktop"}],
    "columns": [
        {"column_name": "event_date", "role": "date", "data_type": "date"},
        {"column_name": "country", "role": "dimension", "data_type": "string",
         "allowed_operators": ["eq", "neq", "in"]},
        {"column_name": "device_type", "role": "dimension", "data_type": "string",
         "allowed_operators": ["eq", "in"]},
        {"column_name": "brand", "role": "filter", "data_type": "string",
         "allowed_operators": ["eq", "in"]},
        {"column_name": "sessions", "role": "metric", "data_type": "int64", "aggregation": "sum"},
        {"column_name": "pageviews", "role": "metric", "data_type": "int64", "aggregation": "sum"},
        {"column_name": "pages_per_session", "role": "metric", "is_calculated": True,
         "calculation_expression": "pageviews / sessions"},
    ],
}


@pytest.fixture()
def endpoint(db):
    import copy

    from app.endpoints_admin import create_endpoint, set_endpoint_status

    ep = create_endpoint(db, copy.deepcopy(ENDPOINT_SPEC))
    set_endpoint_status(db, ep.slug, "published")
    return ep


@pytest.fixture()
def api_key(db, settings):
    from app.auth.service import create_api_key, create_user

    create_user(db, "consumer@mediahuis.be", "Consumer")
    key, full_key = create_api_key(db, settings, "consumer@mediahuis.be", label="test")
    key.plaintext = full_key  # test convenience only
    return key


@pytest.fixture()
def granted_key(db, endpoint, api_key):
    from app.auth.service import grant_endpoint

    grant_endpoint(db, api_key.key_id, endpoint.slug)
    return api_key


@pytest.fixture()
def client(settings, db, fake_executor):
    from fastapi.testclient import TestClient

    from app.deps import get_executor
    from app.main import app

    app.dependency_overrides[get_executor] = lambda: fake_executor
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture()
def admin_user(db):
    from app.auth.service import create_user

    return create_user(db, "admin@mediahuis.be", "Admin", role="admin")


@pytest.fixture()
def admin_client(client, admin_user):
    """A TestClient signed in to the admin portal via the dev provider."""
    response = client.post(
        "/admin/login", data={"email": admin_user.email}, follow_redirects=False
    )
    assert response.status_code == 303, response.text
    return client


@pytest.fixture()
def csrf(admin_client, settings, admin_user):
    from app.webauth import csrf_token

    return csrf_token(settings, admin_user.email)


@pytest.fixture()
def portal_client(client, db, granted_key):
    """A TestClient signed in as consumer@mediahuis.be (a plain 'user')."""
    response = client.post(
        "/portal/login", data={"email": "consumer@mediahuis.be"}, follow_redirects=False
    )
    assert response.status_code == 303, response.text
    return client


@pytest.fixture()
def portal_csrf(portal_client, settings):
    from app.webauth import csrf_token

    return csrf_token(settings, "consumer@mediahuis.be")


@pytest.fixture()
def other_user_key(db, settings, endpoint):
    """A second consumer with their own key and grant, for scoping tests."""
    from app.auth.service import create_api_key, create_user, grant_endpoint

    create_user(db, "someone.else@mediahuis.be", "Other")
    key, full_key = create_api_key(db, settings, "someone.else@mediahuis.be", label="theirs")
    key.plaintext = full_key
    grant_endpoint(db, key.key_id, endpoint.slug)
    return key
