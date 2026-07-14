"""Initial schema (brief Section 4).

Revision ID: 0001
Revises:
Create Date: 2026-07-14

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def _jsonb():
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("name", sa.String(200), nullable=True),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "endpoints",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("slug", sa.String(100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("source_ref", sa.String(600), nullable=False),
        sa.Column("source_type", sa.String(10), nullable=False),
        sa.Column("date_column", sa.String(300), nullable=True),
        sa.Column("date_column_type", sa.String(10), nullable=True),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("no_date_column", sa.Boolean(), nullable=False),
        sa.Column("default_lookback_days", sa.Integer(), nullable=False),
        sa.Column("max_date_span_days", sa.Integer(), nullable=False),
        sa.Column("default_limit", sa.Integer(), nullable=False),
        sa.Column("max_limit", sa.Integer(), nullable=False),
        sa.Column("default_filters", _jsonb(), nullable=True),
        sa.Column("bytes_ceiling_override", sa.BigInteger(), nullable=True),
        sa.Column("pruning_check_bytes_filtered", sa.BigInteger(), nullable=True),
        sa.Column("pruning_check_bytes_unfiltered", sa.BigInteger(), nullable=True),
        sa.Column("pruning_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pruning_warning", sa.Boolean(), nullable=False),
        sa.Column("freshness_base_table", sa.String(600), nullable=True),
        sa.Column("freshness_as_of", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )
    op.create_index("ix_endpoints_slug", "endpoints", ["slug"], unique=True)

    op.create_table(
        "endpoint_columns",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("endpoint_id", sa.Integer(), sa.ForeignKey("endpoints.id"), nullable=False),
        sa.Column("column_name", sa.String(300), nullable=False),
        sa.Column("role", sa.String(12), nullable=False),
        sa.Column("display_name", sa.String(200), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("data_type", sa.String(40), nullable=True),
        sa.Column("aggregation", sa.String(20), nullable=True),
        sa.Column("is_calculated", sa.Boolean(), nullable=False),
        sa.Column("calculation_expression", sa.Text(), nullable=True),
        sa.Column("allowed_operators", _jsonb(), nullable=True),
        sa.UniqueConstraint("endpoint_id", "column_name"),
    )
    op.create_index("ix_endpoint_columns_endpoint_id", "endpoint_columns", ["endpoint_id"])

    op.create_table(
        "api_keys",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("key_id", sa.String(16), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("label", sa.String(200), nullable=True),
        sa.Column("is_sandbox", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_api_keys_key_id", "api_keys", ["key_id"], unique=True)
    op.create_index("ix_api_keys_user_id", "api_keys", ["user_id"])

    op.create_table(
        "endpoint_grants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("api_key_id", sa.Integer(), sa.ForeignKey("api_keys.id"), nullable=False),
        sa.Column("endpoint_id", sa.Integer(), sa.ForeignKey("endpoints.id"), nullable=False),
        sa.Column("mandatory_filters", _jsonb(), nullable=True),
        sa.Column("bytes_ceiling_override", sa.BigInteger(), nullable=True),
        sa.UniqueConstraint("api_key_id", "endpoint_id"),
    )
    op.create_index("ix_endpoint_grants_api_key_id", "endpoint_grants", ["api_key_id"])
    op.create_index("ix_endpoint_grants_endpoint_id", "endpoint_grants", ["endpoint_id"])

    op.create_table(
        "quotas",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("api_key_id", sa.Integer(), sa.ForeignKey("api_keys.id"), nullable=False),
        sa.Column("max_calls_per_day", sa.Integer(), nullable=False),
        sa.Column("max_bytes_scanned_per_day", sa.BigInteger(), nullable=False),
        sa.Column("window_reset", sa.String(20), nullable=False),
    )
    op.create_index("ix_quotas_api_key_id", "quotas", ["api_key_id"], unique=True)

    op.create_table(
        "quota_counters",
        sa.Column("api_key_id", sa.Integer(), sa.ForeignKey("api_keys.id"), primary_key=True),
        sa.Column("day", sa.Date(), primary_key=True),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bytes_scanned", sa.BigInteger(), nullable=False, server_default="0"),
    )

    op.create_table(
        "rate_counters",
        sa.Column("api_key_id", sa.Integer(), sa.ForeignKey("api_keys.id"), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
    )

    op.create_table(
        "usage_logs",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("api_key_id", sa.Integer(), sa.ForeignKey("api_keys.id"), nullable=True),
        sa.Column("endpoint_id", sa.Integer(), sa.ForeignKey("endpoints.id"), nullable=True),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("bytes_estimated", sa.BigInteger(), nullable=True),
        sa.Column("bytes_scanned", sa.BigInteger(), nullable=True),
        sa.Column("row_count_returned", sa.Integer(), nullable=True),
        sa.Column("error_code", sa.String(50), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("correlation_id", sa.String(36), nullable=True),
        sa.Column("is_sandbox", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_usage_logs_api_key_id", "usage_logs", ["api_key_id"])
    op.create_index("ix_usage_logs_endpoint_id", "usage_logs", ["endpoint_id"])
    op.create_index("ix_usage_logs_requested_at", "usage_logs", ["requested_at"])
    op.create_index("ix_usage_logs_correlation_id", "usage_logs", ["correlation_id"])

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("action", sa.String(60), nullable=False),
        sa.Column("target_type", sa.String(40), nullable=False),
        sa.Column("target_id", sa.String(60), nullable=False),
        sa.Column("diff", _jsonb(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])


def downgrade() -> None:
    for table in (
        "audit_logs", "usage_logs", "rate_counters", "quota_counters", "quotas",
        "endpoint_grants", "api_keys", "endpoint_columns", "endpoints", "users",
    ):
        op.drop_table(table)
