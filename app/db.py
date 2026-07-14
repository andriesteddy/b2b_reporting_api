"""Database engine/session wiring.

Two modes:
- Local/dev/tests: plain SQLAlchemy URL from settings.database_url.
- Cloud Run: Cloud SQL Python Connector with IAM auth (no embedded credentials,
  brief Section 5). Pool sized small (pool_size=5, max_overflow=2); keep
  Cloud Run max_instances * (pool_size + max_overflow) below Postgres
  max_connections with headroom.
"""
from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _build_engine() -> Engine:
    settings = get_settings()
    if settings.cloud_sql_instance:
        # Lazy import: only needed on GCP.
        from google.cloud.sql.connector import Connector, IPTypes

        connector = Connector()

        def getconn():
            return connector.connect(
                settings.cloud_sql_instance,
                "pg8000",
                user=settings.cloud_sql_iam_user,
                db=settings.cloud_sql_database,
                enable_iam_auth=True,
                ip_type=IPTypes.PRIVATE,
            )

        return create_engine(
            "postgresql+pg8000://",
            creator=getconn,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
        )
    connect_args = {}
    if settings.database_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False
    return create_engine(settings.database_url, pool_pre_ping=True, connect_args=connect_args)


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = _build_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _session_factory


def get_db() -> Iterator[Session]:
    """FastAPI dependency."""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def reset_engine_for_tests() -> None:
    global _engine, _session_factory
    _engine = None
    _session_factory = None
