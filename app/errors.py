"""Consistent error envelope for the faceless API (brief Section 6).

Every error response has the shape:

    { "error": { "code": "...", "message": "...", "details": {...} } }

Generated SQL and raw BigQuery errors are never leaked to consumers; they are
logged server-side with a correlation id that IS returned in details.
"""
from __future__ import annotations

from typing import Any


class ErrorCode:
    INVALID_KEY = "invalid_key"
    KEY_EXPIRED = "key_expired"
    NOT_GRANTED = "not_granted"
    INVALID_COLUMN = "invalid_column"
    INVALID_OPERATOR = "invalid_operator"
    MISSING_METRICS = "missing_metrics"
    DATE_RANGE_REQUIRED = "date_range_required"
    DATE_SPAN_EXCEEDED = "date_span_exceeded"
    LIMIT_EXCEEDED = "limit_exceeded"
    BYTES_CEILING_EXCEEDED = "bytes_ceiling_exceeded"
    QUOTA_EXCEEDED = "quota_exceeded"
    RATE_LIMITED = "rate_limited"
    QUERY_TIMEOUT = "query_timeout"
    SOURCE_SCHEMA_MISMATCH = "source_schema_mismatch"
    ENDPOINT_DEGRADED = "endpoint_degraded"
    RESPONSE_TOO_LARGE = "response_too_large"
    INTERNAL_ERROR = "internal_error"
    ENDPOINT_NOT_FOUND = "endpoint_not_found"
    INVALID_REQUEST = "invalid_request"


_DEFAULT_STATUS: dict[str, int] = {
    ErrorCode.INVALID_KEY: 401,
    ErrorCode.KEY_EXPIRED: 401,
    ErrorCode.NOT_GRANTED: 403,
    ErrorCode.ENDPOINT_NOT_FOUND: 404,
    ErrorCode.INVALID_COLUMN: 400,
    ErrorCode.INVALID_OPERATOR: 400,
    ErrorCode.MISSING_METRICS: 400,
    ErrorCode.DATE_RANGE_REQUIRED: 400,
    ErrorCode.DATE_SPAN_EXCEEDED: 400,
    ErrorCode.LIMIT_EXCEEDED: 400,
    ErrorCode.INVALID_REQUEST: 400,
    ErrorCode.BYTES_CEILING_EXCEEDED: 400,
    ErrorCode.QUOTA_EXCEEDED: 429,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.QUERY_TIMEOUT: 504,
    ErrorCode.SOURCE_SCHEMA_MISMATCH: 502,
    ErrorCode.ENDPOINT_DEGRADED: 409,
    ErrorCode.RESPONSE_TOO_LARGE: 500,
    ErrorCode.INTERNAL_ERROR: 500,
}


class ApiError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None,
                 status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status_code = status_code or _DEFAULT_STATUS.get(code, 500)

    def envelope(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}
