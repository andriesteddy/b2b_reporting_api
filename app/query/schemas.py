"""Pydantic request/response models for POST /api/v1/query/{endpoint_slug}."""
from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import BaseModel, Field


class FilterSpec(BaseModel):
    column: str
    operator: str
    value: Any = None


class DateRange(BaseModel):
    start: dt.date  # inclusive calendar date (Section 2.4)
    end: dt.date  # inclusive calendar date


class OrderBy(BaseModel):
    column: str
    direction: Literal["asc", "desc"] = "asc"


class QueryRequest(BaseModel):
    dimensions: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    filters: list[FilterSpec] = Field(default_factory=list)
    date_range: DateRange | None = None
    order_by: list[OrderBy] = Field(default_factory=list)
    limit: int | None = Field(default=None, ge=1)


class QueryMeta(BaseModel):
    row_count: int
    bytes_scanned: int | None
    data_through: str | None
    applied_default_filters: list[dict[str, Any]]
    date_range: dict[str, str] | None = None
    correlation_id: str | None = None


class QueryResponse(BaseModel):
    meta: QueryMeta
    rows: list[dict[str, Any]]
