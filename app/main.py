"""FastAPI application — one service, three route groups (Section 5):
/api/v1 (faceless API, live), /admin and /portal (Phases 4-5, placeholders).
"""
from __future__ import annotations

import logging
import uuid

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.auth.keys import authenticate_key
from app.config import get_settings
from app.db import get_db
from app.errors import ApiError, ErrorCode
from app.models import ApiKey
from app.query.executor import BigQueryExecutor
from app.query.pipeline import run_query
from app.query.schemas import QueryRequest, QueryResponse

logger = logging.getLogger("analytics_api")

app = FastAPI(title="Analytics API Platform", version="0.1.0")

_bearer = HTTPBearer(auto_error=False)


@app.middleware("http")
async def correlation_id_middleware(request: Request, call_next):
    request.state.correlation_id = str(uuid.uuid4())
    response = await call_next(request)
    response.headers["X-Correlation-Id"] = request.state.correlation_id
    return response


@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    envelope = exc.envelope()
    envelope["error"]["details"].setdefault(
        "correlation_id", getattr(request.state, "correlation_id", None)
    )
    return JSONResponse(status_code=exc.status_code, content=envelope)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    err = ApiError(
        ErrorCode.INVALID_REQUEST,
        "Request body failed validation.",
        {"errors": exc.errors(), "correlation_id": getattr(request.state, "correlation_id", None)},
    )
    return JSONResponse(status_code=err.status_code, content=err.envelope())


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    correlation_id = getattr(request.state, "correlation_id", None)
    # Raw errors (incl. BigQuery ones) are logged server-side only; the consumer
    # gets the envelope + correlation id (Section 6 error handling).
    logger.exception("Unhandled error (correlation_id=%s)", correlation_id)
    err = ApiError(ErrorCode.INTERNAL_ERROR, "An internal error occurred.",
                   {"correlation_id": correlation_id})
    return JSONResponse(status_code=500, content=err.envelope())


def get_executor() -> BigQueryExecutor:
    """Overridden in tests via app.dependency_overrides."""
    executor = getattr(app.state, "executor", None)
    if executor is None:
        from app.query.executor import GoogleBigQueryExecutor

        settings = get_settings()
        executor = GoogleBigQueryExecutor(
            project=settings.gcp_project or None, location=settings.region
        )
        app.state.executor = executor
    return executor


def get_api_key(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> ApiKey:
    if credentials is None or not credentials.credentials:
        raise ApiError(ErrorCode.INVALID_KEY, "Missing bearer token.")
    return authenticate_key(db, credentials.credentials)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.post("/api/v1/query/{endpoint_slug}", response_model=QueryResponse)
def query_endpoint(
    endpoint_slug: str,
    body: QueryRequest,
    request: Request,
    db: Session = Depends(get_db),
    api_key: ApiKey = Depends(get_api_key),
    executor: BigQueryExecutor = Depends(get_executor),
) -> QueryResponse:
    return run_query(
        db,
        get_settings(),
        executor,
        api_key,
        endpoint_slug,
        body,
        correlation_id=getattr(request.state, "correlation_id", None),
    )
