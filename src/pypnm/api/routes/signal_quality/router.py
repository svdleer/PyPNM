from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from .schema import (
    SqJob,
    SqJobListResponse,
    SqJobResponse,
    SqPlanRequest,
    SqStartRequest,
    SqTargetListResponse,
)
from .service import signal_quality_service as service
from .worker import signal_quality_worker as worker

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/signal-quality", tags=["Signal quality snapshots"])


@router.on_event("startup")
async def start_worker() -> None:
    await worker.start_scheduler()


@router.get("/options/cmts")
def options_cmts(limit: int = Query(5000, ge=1, le=10000)):
    return {"status": "success", "cmts": service.options_cmts()[:limit]}


@router.get("/options/fiber-nodes")
async def options_fiber_nodes(cmts: str = Query(..., max_length=128), limit: int = Query(5000, ge=1, le=10000)):
    """Fiber nodes whose home CMTS is `cmts` (most of their online modems are on it).

    The first request for a CMTS starts a background build; poll until `building` is false.
    """
    try:
        result = await asyncio.to_thread(service.fiber_node_options, cmts)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    result["fiber_nodes"] = result["fiber_nodes"][:limit]
    result["details"] = result["details"][:limit]
    return {"status": "success", **result}


@router.get("/jobs", response_model=SqJobListResponse)
def jobs(limit: int = Query(50, ge=1, le=200)):
    return SqJobListResponse(jobs=[SqJob(**j) for j in service.list_jobs(limit)])


@router.post("/jobs/plan", response_model=SqJobResponse)
def plan(payload: SqPlanRequest):
    if not service.password_valid(payload.confirmation_password):
        raise HTTPException(403, "Incorrect confirmation password")
    try:
        job = service.create_plan(payload.model_dump(exclude={"confirmation_password"}))
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.exception("Signal-quality plan failed")
        raise HTTPException(503, "Plan creation failed") from exc
    return SqJobResponse(job=SqJob(**job))


@router.get("/jobs/{public_id}", response_model=SqJobResponse)
def job(public_id: str):
    try:
        return SqJobResponse(job=SqJob(**service.get_job(public_id)))
    except KeyError as exc:
        raise HTTPException(404, "Job not found") from exc


@router.post("/jobs/{public_id}/start", response_model=SqJobResponse)
async def start(public_id: str, payload: SqStartRequest):
    if not service.password_valid(payload.confirmation_password):
        raise HTTPException(403, "Incorrect confirmation password")
    try:
        started = await asyncio.to_thread(service.start_now, public_id, payload.override_window)
        await worker.start_scheduler()
        return SqJobResponse(job=SqJob(**started))
    except KeyError as exc:
        raise HTTPException(404, "Job not found") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/jobs/{public_id}/cancel", response_model=SqJobResponse)
async def cancel(public_id: str):
    try:
        return SqJobResponse(job=SqJob(**(await asyncio.to_thread(service.cancel, public_id))))
    except KeyError as exc:
        raise HTTPException(404, "Job not found") from exc


@router.delete("/jobs/{public_id}")
def delete(public_id: str):
    try:
        return service.delete(public_id)
    except KeyError as exc:
        raise HTTPException(404, "Job not found") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/jobs/{public_id}/targets", response_model=SqTargetListResponse)
def targets(public_id: str, cursor: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=1000),
            state: str | None = Query(None, pattern="^(planned|running|complete|failed)$")):
    try:
        return SqTargetListResponse(**service.list_targets(public_id, cursor, limit, state))
    except KeyError as exc:
        raise HTTPException(404, "Job not found") from exc


@router.get("/jobs/{public_id}/download")
def download(public_id: str):
    try:
        path = service.package_file(public_id)
    except (KeyError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(404, "Package not available") from exc
    return FileResponse(path, media_type="application/zip", filename=path.name)
