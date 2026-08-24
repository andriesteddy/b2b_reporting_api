"""Documentation generated from endpoint config (brief Section 7).

Docs are derived, never written by hand: the same ``endpoint_columns`` rows the
query pipeline validates against are what the consumer reads. An endpoint
cannot drift from its documentation, because there is only one source.

Where a grant is supplied the docs become specific to that key — its mandatory
filters and its byte ceiling are shown, since both change what the consumer
actually gets back.
"""
from __future__ import annotations

import datetime as dt
import json
from typing import Any

from app.config import Settings
from app.errors import _DEFAULT_STATUS
from app.models import Endpoint, EndpointGrant
from app.query.pipeline import SANDBOX_BYTES_CEILING, SANDBOX_ROW_CAP, resolve_bytes_ceiling

# Consumer-facing explanation for each error code the faceless API can return
# (Section 6). Keyed by code so the table can never list a code that does not
# exist in app.errors.
ERROR_GUIDE: dict[str, str] = {
    "invalid_key": "The bearer token is missing, malformed, unknown or revoked.",
    "key_expired": "The key was valid but has passed its expiry date.",
    "not_granted": "The key is valid but has not been granted this endpoint.",
    "endpoint_not_found": "No published endpoint with that slug.",
    "invalid_column": "A dimension, metric, filter or order_by column is not part of this endpoint.",
    "invalid_operator": "The operator is not allowed on that column — see the filter table.",
    "missing_metrics": "At least one metric is required; dimension-only queries are not supported.",
    "date_range_required": "This endpoint needs an explicit date_range.",
    "date_span_exceeded": "The requested date range is longer than this endpoint allows.",
    "limit_exceeded": "limit is above this endpoint's maximum.",
    "bytes_ceiling_exceeded": "The query would scan more data than allowed. Narrow the dates or add filters.",
    "quota_exceeded": "Your key's daily call or bytes-scanned quota is used up. Resets at UTC midnight.",
    "rate_limited": "Too many calls in one minute. Retry after the window in details.",
    "query_timeout": "The query ran longer than the platform timeout.",
    "source_schema_mismatch": "The underlying source no longer matches the configuration.",
    "endpoint_degraded": "The endpoint is temporarily disabled because its source schema drifted.",
    "response_too_large": "The result set is too big to return; lower the limit.",
    "invalid_request": "The request body failed validation; see details.errors.",
    "internal_error": "Something failed server-side. Quote the correlation id when reporting it.",
}


def error_reference() -> list[dict[str, Any]]:
    return [
        {"code": code, "status": status, "meaning": ERROR_GUIDE.get(code, "")}
        for code, status in sorted(_DEFAULT_STATUS.items(), key=lambda kv: (kv[1], kv[0]))
    ]


def _columns(endpoint: Endpoint, role: str) -> list[Any]:
    return sorted(
        (c for c in endpoint.columns if c.role == role), key=lambda c: c.column_name
    )


def example_request(endpoint: Endpoint) -> dict[str, Any]:
    """A request that is valid for this endpoint, built from its own config."""
    dimensions = _columns(endpoint, "dimension")
    metrics = _columns(endpoint, "metric")
    body: dict[str, Any] = {
        "dimensions": [c.column_name for c in dimensions[:2]],
        "metrics": [c.column_name for c in metrics[:2]] or ["<no metrics configured>"],
    }
    filterable = [c for c in dimensions + _columns(endpoint, "filter") if c.allowed_operators]
    if filterable:
        column = filterable[0]
        operator = column.allowed_operators[0]
        if operator == "in":
            value: Any = ["<value-a>", "<value-b>"]
        elif operator == "between":
            value = ["<low>", "<high>"]
        else:
            value = "<value>"
        body["filters"] = [
            {"column": column.column_name, "operator": operator, "value": value}
        ]
    if not endpoint.no_date_column:
        end = dt.date.today()
        start = end - dt.timedelta(days=min(endpoint.default_lookback_days, 30) - 1)
        body["date_range"] = {"start": start.isoformat(), "end": end.isoformat()}
    if metrics:
        body["order_by"] = [{"column": metrics[0].column_name, "direction": "desc"}]
    body["limit"] = min(100, endpoint.max_limit)
    return body


def curl_snippet(endpoint: Endpoint, base_url: str, body: dict[str, Any]) -> str:
    payload = json.dumps(body, indent=2)
    return (
        f"curl -s {base_url}/api/v1/query/{endpoint.slug} \\\n"
        '  -H "Authorization: Bearer $MH_API_KEY" \\\n'
        '  -H "Content-Type: application/json" \\\n'
        f"  -d '{payload}'"
    )


def python_snippet(endpoint: Endpoint, base_url: str, body: dict[str, Any]) -> str:
    payload = json.dumps(body, indent=4)
    return (
        "import os, requests\n\n"
        f'response = requests.post(\n'
        f'    "{base_url}/api/v1/query/{endpoint.slug}",\n'
        '    headers={"Authorization": f"Bearer {os.environ[\'MH_API_KEY\']}"},\n'
        f"    json={payload},\n"
        "    timeout=90,\n"
        ")\n"
        "response.raise_for_status()\n"
        'for row in response.json()["rows"]:\n'
        "    print(row)"
    )


def build_docs(
    endpoint: Endpoint,
    settings: Settings,
    grant: EndpointGrant | None = None,
    base_url: str = "https://analytics-api.mediahuis.be",
    is_sandbox: bool = False,
) -> dict[str, Any]:
    """The full documentation model for one endpoint, as seen by one key."""
    ceiling = resolve_bytes_ceiling(endpoint, grant, settings)
    row_cap = endpoint.max_limit
    if is_sandbox:
        ceiling = min(ceiling, SANDBOX_BYTES_CEILING)
        row_cap = min(row_cap, SANDBOX_ROW_CAP)
    body = example_request(endpoint)

    return {
        "slug": endpoint.slug,
        "name": endpoint.name,
        "description": endpoint.description,
        "status": endpoint.status,
        "path": f"/api/v1/query/{endpoint.slug}",
        "method": "POST",
        "auth": "Authorization: Bearer <your API key>",
        "data_through": (
            endpoint.freshness_as_of.isoformat() if endpoint.freshness_as_of else None
        ),
        "dimensions": [
            {
                "column": c.column_name,
                "display_name": c.display_name,
                "description": c.description,
                "data_type": c.data_type,
                "filter_operators": c.allowed_operators or [],
            }
            for c in _columns(endpoint, "dimension")
        ],
        "metrics": [
            {
                "column": c.column_name,
                "display_name": c.display_name,
                "description": c.description,
                "data_type": c.data_type,
                "aggregation": c.aggregation,
                "calculated": c.is_calculated,
                # The expression is the honest answer to "how is this computed?";
                # it is config, not source SQL, so there is nothing to leak.
                "expression": c.calculation_expression,
            }
            for c in _columns(endpoint, "metric")
        ],
        "filters": [
            {
                "column": c.column_name,
                "display_name": c.display_name,
                "description": c.description,
                "data_type": c.data_type,
                "operators": c.allowed_operators or [],
                "groupable": c.role == "dimension",
            }
            for c in _columns(endpoint, "dimension") + _columns(endpoint, "filter")
            if c.allowed_operators
        ],
        "dates": {
            "required": not endpoint.no_date_column,
            "column": endpoint.date_column,
            "type": endpoint.date_column_type,
            "timezone": endpoint.timezone,
            "default_lookback_days": endpoint.default_lookback_days,
            "max_span_days": endpoint.max_date_span_days,
            "note": (
                "This endpoint has no date column, so date_range is not accepted and a "
                "stricter scan ceiling applies."
                if endpoint.no_date_column
                else (
                    f"Both bounds are inclusive calendar dates in {endpoint.timezone}. "
                    f"Omit date_range and the last {endpoint.default_lookback_days} days are used."
                )
            ),
        },
        "limits": {
            "default_limit": endpoint.default_limit,
            "max_limit": row_cap,
            "bytes_ceiling": ceiling,
            "sandbox": is_sandbox,
            "note": (
                f"Sandbox keys are capped at {SANDBOX_ROW_CAP} rows and a "
                f"{SANDBOX_BYTES_CEILING / 1024**3:.0f} GB scan ceiling."
                if is_sandbox
                else "Every request is dry-run first; one above the ceiling is refused, not billed."
            ),
        },
        "default_filters": endpoint.default_filters or [],
        "mandatory_filters": (grant.mandatory_filters if grant else None) or [],
        "example_request": body,
        "example_response": {
            "meta": {
                "row_count": 2,
                "bytes_scanned": 12345678,
                "data_through": (
                    endpoint.freshness_as_of.date().isoformat()
                    if endpoint.freshness_as_of
                    else None
                ),
                "applied_default_filters": endpoint.default_filters or [],
                "date_range": body.get("date_range"),
                "correlation_id": "0f1c9d2e-...",
            },
            "rows": ["…one object per row, keyed by the columns you requested…"],
        },
        "curl": curl_snippet(endpoint, base_url, body),
        "python": python_snippet(endpoint, base_url, body),
        "errors": error_reference(),
    }
