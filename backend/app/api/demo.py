from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from ..config import Settings
from ..schemas import DemoSeedIn
from ..services.demo import seed_demo
from .deps import get_runtime_settings

router = APIRouter(prefix="/api/demo", tags=["demo"])


@router.post("/seed")
async def seed(
    payload: DemoSeedIn,
    request: Request,
    settings: Settings = Depends(get_runtime_settings),
):
    result = await seed_demo(request.app.state.session_factory, settings, force=payload.force)
    return result
