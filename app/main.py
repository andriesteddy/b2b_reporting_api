"""FastAPI application — one service, three route groups (Section 5):
/api/v1 (faceless API), /admin (admin portal, Phase 4) and /portal (user
portal, Phase 5, not built yet).
"""
from __future__ import annotations

import logging
import uuid

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.webauth import AdminAuthError, AdminForbidden
from app.auth.keys import authenticate_key
from app.config import get_settings
from app.db import get_db
from app.deps import get_executor
from app.errors import ApiError, ErrorCode
from app.models import ApiKey
from app.query.executor import BigQueryExecutor
from app.query.pipeline import run_query
from app.admin.api import router as admin_api_router, tasks_router
from app.admin.views import router as admin_ui_router
from app.portal.api import router as portal_api_router
from app.portal.views import router as portal_ui_router
from app.templating import Redirect
from app.query.schemas import QueryRequest, QueryResponse

logger = logging.getLogger("analytics_api")

app = FastAPI(title="Analytics API Platform", version="0.1.0")

app.include_router(admin_api_router)
app.include_router(tasks_router)
app.include_router(admin_ui_router)
app.include_router(portal_api_router)
app.include_router(portal_ui_router)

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


@app.exception_handler(AdminAuthError)
async def admin_auth_error_handler(request: Request, exc: AdminAuthError):
    err = ApiError(ErrorCode.INVALID_KEY, str(exc) or "Admin sign-in required.")
    return JSONResponse(status_code=err.status_code, content=err.envelope())


@app.exception_handler(AdminForbidden)
async def admin_forbidden_handler(request: Request, exc: AdminForbidden):
    err = ApiError(ErrorCode.NOT_GRANTED, str(exc) or "Admin role required.")
    return JSONResponse(status_code=err.status_code, content=err.envelope())


@app.exception_handler(Redirect)
async def admin_redirect_handler(request: Request, exc: Redirect):
    """Browsers hitting an admin page while signed out get the login screen."""
    return RedirectResponse(exc.location, status_code=303)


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
