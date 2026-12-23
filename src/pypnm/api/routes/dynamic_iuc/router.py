from __future__ import annotations

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .service import dynamic_iuc_service as service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/dynamic-iuc", tags=["Casa dynamic IUC"])


class DynamicIucRequest(BaseModel):
    mac_address: str = Field(min_length=12, max_length=17)
    include_raw: bool = Field(default=False, description="Add a few raw SNMP rows per OID (diagnostics)")
    render: bool = Field(default=False, description="Also return a high-detail matplotlib PNG per channel (base64)")


@router.post("/modem")
async def modem_dynamic_iuc(request: DynamicIucRequest):
    """Per-mini-slot MER and scheduler-profile data for the OFDMA channel(s) of one modem."""
    result = await service.modem_snapshot(request.mac_address, include_raw=request.include_raw, render=request.render)
    status = int(result.pop("status", 200)) if not result.get("success") else 200
    return JSONResponse(result, status_code=status)
