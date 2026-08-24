"""Platform settings.

All values proposed in the project brief (Section 11.7) are encoded here as
defaults and can be overridden via environment variables (prefix APP_).
"""
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

GB = 1024**3
TB = 1024**4


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="APP_", env_file=".env", extra="ignore")

    environment: str = "dev"  # dev | staging | prod

    # --- Region / GCP (Section 2.7) ---
    gcp_project: str = ""
    region: str = "europe-west4"

    # --- Database ---
    # Local/dev: full SQLAlchemy URL. In Cloud Run, leave empty and set
    # cloud_sql_instance to use the Cloud SQL Python Connector with IAM auth.
    database_url: str = "sqlite:///./local.db"
    cloud_sql_instance: str = ""  # e.g. project:europe-west4:instance
    cloud_sql_database: str = "analytics_api"
    cloud_sql_iam_user: str = ""  # IAM service account user (no password auth)
    db_pool_size: int = 5  # Section 5: keep max_instances * (pool+overflow) < max_connections
    db_max_overflow: int = 2

    # --- Query cost guardrails (Sections 2.6, 3.1) ---
    default_bytes_ceiling: int = 200 * GB  # per-request dry-run ceiling
    no_date_column_ceiling_factor: float = 0.25  # stricter ceiling for unbounded endpoints
    # Staging applies the stricter factor to every endpoint by default (Section 5).
    staging_strict_ceilings: bool = True

    # --- Endpoint defaults (Sections 2.4, 3.1) ---
    default_lookback_days: int = 30
    default_max_date_span_days: int = 366
    default_limit: int = 1_000
    default_max_limit: int = 10_000
    default_timezone: str = "Europe/Amsterdam"

    # --- Quotas & rate limiting (Sections 2.6, 6a) ---
    default_max_calls_per_day: int = 2_000
    default_max_bytes_scanned_per_day: int = 2 * TB
    burst_calls_per_minute: int = 60

    # --- Query execution (Section 5) ---
    bigquery_timeout_seconds: float = 60.0
    max_response_bytes: int = 20 * 1024 * 1024  # soft serialized-size cap (Section 6)

    # --- Admin portal (Section 11.1 / 11.2 still open) ---
    # Identity provider: dev | header | oidc. 'header' trusts a proxy-verified
    # email header (Cloud Run behind IAP); 'oidc' lands when the IdP is chosen.
    admin_auth_provider: str = "dev"
    admin_auth_header: str = "x-goog-authenticated-user-email"
    admin_session_secret: str = ""  # required outside dev
    admin_session_ttl_seconds: int = 12 * 3600
    # Shared bearer token for the scheduled-job endpoints (Cloud Scheduler with
    # an OIDC token is the production shape; this is the fallback/dev path).
    scheduler_token: str = ""

    # --- usage_logs retention (Section 2.7) ---
    usage_logs_retention_days: int = 396  # ~13 months

    @property
    def is_staging(self) -> bool:
        return self.environment == "staging"


@lru_cache
def get_settings() -> Settings:
    return Settings()
