from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

HHMM_PATTERN = r"^([01]\d|2[0-3]):[0-5]\d$"


class SqPlanRequest(BaseModel):
    """Plan one signal-quality snapshot for a single CMTS or selected fiber nodes."""

    scope: dict[str, Any]
    window_start: str = Field(default="01:00", pattern=HHMM_PATTERN)
    window_end: str = Field(default="06:00", pattern=HHMM_PATTERN)
    override_window: bool = False
    scheduled_start: datetime | None = None
    include_captures: bool = True
    modems_per_fiber_node: int = Field(default=10, ge=0, le=100000, description="Fiber node plans; 0 = every modem")
    modems_per_cmts: int = Field(default=10, ge=1, le=50, description="Whole-CMTS plans: total modems, spread over line cards")
    requested_by: str | None = Field(default=None, max_length=64)
    confirmation_password: str = Field(min_length=1, max_length=256)


class SqStartRequest(BaseModel):
    confirmation_password: str = Field(min_length=1, max_length=256)
    override_window: bool = False


class SqJob(BaseModel):
    public_id: str
    status: str
    scope_type: str | None = None
    cmts: str | None = None
    fiber_nodes: list[str] = Field(default_factory=list)
    window_start: str | None = None
    window_end: str | None = None
    override_window: bool = False
    include_captures: bool = True
    modems_per_fiber_node: int = 0
    modems_per_cmts: int | None = None
    modems_available: int | None = None
    fiber_nodes_planned: int | None = None
    line_cards_planned: int | None = None
    scheduled_start: str | None = None
    next_window_open: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    created_at: str | None = None
    requested_by: str | None = None
    targets_total: int = 0
    targets_complete: int = 0
    targets_failed: int = 0
    targets_pending: int = 0
    package_ready: bool = False
    package_bytes: int | None = None
    error_text: str | None = None


class SqJobResponse(BaseModel):
    status: str = "success"
    job: SqJob


class SqJobListResponse(BaseModel):
    status: str = "success"
    jobs: list[SqJob] = Field(default_factory=list)


class SqTarget(BaseModel):
    id: int
    mac: str
    modem_ip: str | None = None
    cmts: str | None = None
    fiber_node: str | None = None
    state: str
    error_text: str | None = None
    finished_at: str | None = None


class SqTargetListResponse(BaseModel):
    status: str = "success"
    targets: list[SqTarget] = Field(default_factory=list)
    next_cursor: int | None = None
    has_more: bool = False
