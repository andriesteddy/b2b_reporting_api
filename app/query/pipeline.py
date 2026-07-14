"""Query pipeline — brief Section 6 server-side processing steps 1–13.

Step 1 (bearer auth) happens in the route dependency; everything else here.
Usage is logged for successes AND failures (Section 6 step 12).
"""
from __future__ import annotations

import json
import time

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config import Settings
from app.errors import ApiError, ErrorCode
from app.models import ApiKey, Endpoint, EndpointGrant, UsageLog
from app.query.builder import build_query
from app.query.dates import compile_date_predicate, resolve_date_range
from app.query.executor import BigQueryExecutor
from app.query.schemas import QueryMeta, QueryRequest, QueryResponse
from app.query.validation import apply_default_and_mandatory_filters, validate_request
from app import quotas

SANDBOX_ROW_CAP = 50
SANDBOX_BYTES_CEILING = 1024**3  # 1 GB


def resolve_bytes_ceiling(
    endpoint: Endpoint, grant: EndpointGrant | None, settings: Settings
) -> int:
    """Precedence per Section 6 step 10: endpoint override -> grant override ->
    platform default. Endpoints without a date column (and every endpoint on
    staging, Section 5) get the stricter factor applied to the platform default."""
    if endpoint.bytes_ceiling_override:
        return endpoint.bytes_ceiling_override
    if grant is not None and grant.bytes_ceiling_override:
        return grant.bytes_ceiling_override
    base = settings.default_bytes_ceiling
    if endpoint.no_date_column or (settings.is_staging and settings.staging_strict_ceilings):
        return int(base * settings.no_date_column_ceiling_factor)
    return base


def _load_endpoint(db: Session, slug: str) -> Endpoint:
    endpoint = db.scalar(
        select(Endpoint).options(selectinload(Endpoint.columns)).where(Endpoint.slug == slug)
    )
    if endpoint is None or endpoint.status in ("draft", "archived"):
        raise ApiError(ErrorCode.ENDPOINT_NOT_FOUND, f"No published endpoint {slug!r}.")
    if endpoint.status == "degraded":
        raise ApiError(
            ErrorCode.ENDPOINT_DEGRADED,
            f"Endpoint {slug!r} is degraded: its source schema no longer matches "
            "the configured columns. Contact the platform admins.",
            {"endpoint": slug},
        )
    return endpoint


def run_query(
    db: Session,
    settings: Settings,
    executor: BigQueryExecutor,
    api_key: ApiKey,
    slug: str,
    req: QueryRequest,
    correlation_id: str | None = None,
) -> QueryResponse:
    started = time.monotonic()
    endpoint: Endpoint | None = None
    bytes_estimated: int | None = None
    try:
        # Step 2: endpoint + grant
        endpoint = _load_endpoint(db, slug)
        grant = db.scalar(
            select(EndpointGrant).where(
                EndpointGrant.api_key_id == api_key.id,
                EndpointGrant.endpoint_id == endpoint.id,
            )
        )
        if grant is None:
            raise ApiError(
                ErrorCode.NOT_GRANTED, f"This API key is not granted access to {slug!r}."
            )

        # Steps 3, 4, 8: validation + limit
        validated = validate_request(endpoint, req)
        if api_key.is_sandbox:
            validated.limit = min(validated.limit, SANDBOX_ROW_CAP)

        # Step 5: date rules
        date_predicate = None
        effective_range = resolve_date_range(
            req.date_range,
            no_date_column=endpoint.no_date_column,
            default_lookback_days=endpoint.default_lookback_days,
            max_date_span_days=endpoint.max_date_span_days,
            timezone=endpoint.timezone,
        )
        if effective_range is not None:
            if not endpoint.date_column or not endpoint.date_column_type:
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR, "Endpoint date column is misconfigured."
                )
            date_predicate = compile_date_predicate(
                endpoint.date_column,
                endpoint.date_column_type,
                endpoint.timezone,
                *effective_range,
            )

        # Steps 6, 7: default filters then mandatory (grant) filters
        validated = apply_default_and_mandatory_filters(
            endpoint, validated, grant.mandatory_filters
        )

        # Step 9: parameterized SQL
        built = build_query(endpoint, validated, date_predicate)

        # Step 10: quota/rate-limit check, then dry run against the ceiling
        quotas.check_and_count_call(db, api_key.id, settings)
        ceiling = resolve_bytes_ceiling(endpoint, grant, settings)
        if api_key.is_sandbox:
            ceiling = min(ceiling, SANDBOX_BYTES_CEILING)
        bytes_estimated = executor.dry_run(built.sql, built.params)
        if bytes_estimated > ceiling:
            raise ApiError(
                ErrorCode.BYTES_CEILING_EXCEEDED,
                f"This query would scan ~{bytes_estimated / 1024**3:.1f} GB, above the "
                f"allowed ceiling of {ceiling / 1024**3:.1f} GB. Narrow the date range "
                "or filters.",
                {"bytes_estimated": bytes_estimated, "bytes_ceiling": ceiling},
            )

        # Step 11: execute with timeout
        result = executor.execute(built.sql, built.params, settings.bigquery_timeout_seconds)

        # Section 5: fail gracefully rather than truncate near the response cap.
        serialized = json.dumps(result.rows, default=str)
        if len(serialized) > settings.max_response_bytes:
            raise ApiError(
                ErrorCode.RESPONSE_TOO_LARGE,
                "The result set is too large to return; lower the limit or narrow the query.",
                {"serialized_bytes": len(serialized), "max_bytes": settings.max_response_bytes},
            )

        # Step 12: counters + usage log
        actual_bytes = result.total_bytes_processed or 0
        quotas.add_bytes_scanned(db, api_key.id, actual_bytes)
        db.add(
            UsageLog(
                api_key_id=api_key.id,
                endpoint_id=endpoint.id,
                status_code=200,
                latency_ms=int((time.monotonic() - started) * 1000),
                bytes_estimated=bytes_estimated,
                bytes_scanned=actual_bytes,
                row_count_returned=len(result.rows),
                correlation_id=correlation_id,
                is_sandbox=api_key.is_sandbox,
            )
        )
        db.commit()

        # Step 13: response
        return QueryResponse(
            meta=QueryMeta(
                row_count=len(result.rows),
                bytes_scanned=actual_bytes,
                data_through=(
                    endpoint.freshness_as_of.date().isoformat()
                    if endpoint.freshness_as_of
                    else None
                ),
                applied_default_filters=validated.applied_default_filters,
                date_range=(
                    {
                        "start": effective_range[0].isoformat(),
                        "end": effective_range[1].isoformat(),
                    }
                    if effective_range
                    else None
                ),
                correlation_id=correlation_id,
            ),
            rows=result.rows,
        )
    except ApiError as exc:
        db.rollback()
        db.add(
            UsageLog(
                api_key_id=api_key.id,
                endpoint_id=endpoint.id if endpoint else None,
                status_code=exc.status_code,
                latency_ms=int((time.monotonic() - started) * 1000),
                bytes_estimated=bytes_estimated,
                error_code=exc.code,
                error_message=exc.message,
                correlation_id=correlation_id,
                is_sandbox=api_key.is_sandbox,
            )
        )
        db.commit()
        raise
