from __future__ import annotations

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .service import ofdm_subcarrier_service as service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/admin/ofdm-subcarrier", tags=["DS OFDM subcarrier modulation"])


class OfdmSubcarrierRequest(BaseModel):
    mac_address: str = Field(min_length=12, max_length=17)
    render: bool = Field(default=False, description="Also return a high-detail matplotlib PNG per channel (base64)")
    current_profiles: dict[int, int] = Field(default_factory=dict, max_length=64,
                                              description="Optional {OFDM channel id: profile id the modem is on}, marked in the render")


@router.post("/modem")
async def modem_ofdm_subcarrier(request: OfdmSubcarrierRequest):
    """Per-profile subcarrier modulation of the downstream OFDM channel(s) a modem uses, read from the CMTS."""
    result = await service.modem_snapshot(request.mac_address, render=request.render, current_profiles=request.current_profiles)
    status = int(result.pop("status", 200)) if not result.get("success") else 200
    return JSONResponse(result, status_code=status)
