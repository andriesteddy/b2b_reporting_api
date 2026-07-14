"""Cloud SQL (Postgres) data model — brief Section 4.

JSON columns use JSONB on Postgres and plain JSON elsewhere (tests run on
SQLite). All timestamps are stored UTC.
"""
from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

JsonB = JSON().with_variant(JSONB(), "postgresql")


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Base(DeclarativeBase):
    pass


class Endpoint(Base):
    __tablename__ = "endpoints"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    source_ref: Mapped[str] = mapped_column(String(600))  # project.dataset.table_or_view
    source_type: Mapped[str] = mapped_column(String(10), default="view")  # informational

    date_column: Mapped[str | None] = mapped_column(String(300), nullable=True)
    date_column_type: Mapped[str | None] = mapped_column(String(10), nullable=True)  # date|timestamp
    timezone: Mapped[str] = mapped_column(String(64), default="Europe/Amsterdam")
    no_date_column: Mapped[bool] = mapped_column(Boolean, default=False)

    default_lookback_days: Mapped[int] = mapped_column(Integer, default=30)
    max_date_span_days: Mapped[int] = mapped_column(Integer, default=366)
    default_limit: Mapped[int] = mapped_column(Integer, default=1_000)
    max_limit: Mapped[int] = mapped_column(Integer, default=10_000)

    default_filters: Mapped[list[dict[str, Any]] | None] = mapped_column(JsonB, nullable=True)
    bytes_ceiling_override: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    pruning_check_bytes_filtered: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pruning_check_bytes_unfiltered: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    pruning_check_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pruning_warning: Mapped[bool] = mapped_column(Boolean, default=False)

    freshness_base_table: Mapped[str | None] = mapped_column(String(600), nullable=True)
    freshness_as_of: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft|published|archived|degraded
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    version: Mapped[int] = mapped_column(Integer, default=1)

    columns: Mapped[list["EndpointColumn"]] = relationship(
        back_populates="endpoint", cascade="all, delete-orphan"
    )


class EndpointColumn(Base):
    __tablename__ = "endpoint_columns"
    __table_args__ = (UniqueConstraint("endpoint_id", "column_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    endpoint_id: Mapped[int] = mapped_column(ForeignKey("endpoints.id"), index=True)
    column_name: Mapped[str] = mapped_column(String(300))
    role: Mapped[str] = mapped_column(String(12))  # dimension|metric|filter|date
    display_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    data_type: Mapped[str | None] = mapped_column(String(40), nullable=True)
    aggregation: Mapped[str | None] = mapped_column(String(20), nullable=True)  # sum|avg|count|count_distinct|min|max
    is_calculated: Mapped[bool] = mapped_column(Boolean, default=False)
    calculation_expression: Mapped[str | None] = mapped_column(Text, nullable=True)
    allowed_operators: Mapped[list[str] | None] = mapped_column(JsonB, nullable=True)

    endpoint: Mapped[Endpoint] = relationship(back_populates="columns")


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    role: Mapped[str] = mapped_column(String(10), default="user")  # admin|user
    status: Mapped[str] = mapped_column(String(20), default="active")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    key_id: Mapped[str] = mapped_column(String(16), unique=True, index=True)  # short plaintext id
    key_hash: Mapped[str] = mapped_column(String(64))  # sha256 hex of the full key
    label: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_sandbox: Mapped[bool] = mapped_column(Boolean, default=False)  # try-it playground keys (Section 7)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship()


class EndpointGrant(Base):
    __tablename__ = "endpoint_grants"
    __table_args__ = (UniqueConstraint("api_key_id", "endpoint_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), index=True)
    endpoint_id: Mapped[int] = mapped_column(ForeignKey("endpoints.id"), index=True)
    mandatory_filters: Mapped[list[dict[str, Any]] | None] = mapped_column(JsonB, nullable=True)
    bytes_ceiling_override: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class Quota(Base):
    __tablename__ = "quotas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), unique=True, index=True)
    max_calls_per_day: Mapped[int] = mapped_column(Integer)
    max_bytes_scanned_per_day: Mapped[int] = mapped_column(BigInteger)
    window_reset: Mapped[str] = mapped_column(String(20), default="utc_midnight")


class QuotaCounter(Base):
    __tablename__ = "quota_counters"

    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), primary_key=True)
    day: Mapped[dt.date] = mapped_column(Date, primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    bytes_scanned: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")


class RateCounter(Base):
    """Fixed-window burst rate limit counters (Section 6a), one row per key+minute."""

    __tablename__ = "rate_counters"

    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_keys.id"), primary_key=True)
    window_start: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    calls: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class UsageLog(Base):
    __tablename__ = "usage_logs"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), primary_key=True)
    api_key_id: Mapped[int | None] = mapped_column(ForeignKey("api_keys.id"), nullable=True, index=True)
    endpoint_id: Mapped[int | None] = mapped_column(ForeignKey("endpoints.id"), nullable=True, index=True)
    requested_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    status_code: Mapped[int] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    bytes_estimated: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    bytes_scanned: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    row_count_returned: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    is_sandbox: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)
    action: Mapped[str] = mapped_column(String(60))
    target_type: Mapped[str] = mapped_column(String(40))
    target_id: Mapped[str] = mapped_column(String(60))
    diff: Mapped[dict[str, Any] | None] = mapped_column(JsonB, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
