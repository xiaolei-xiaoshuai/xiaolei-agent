"""api/routes/schedule.py — 调度计划 REST 路由。

只 import core.* + fastapi + stdlib（严禁 import cli，见
tests/regress/test_regress_ui_command_catalog.py AST 锁：api 顶层不得 import cli）。
"""

from __future__ import annotations

import logging
import os
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from api.scheduler import scheduler, _ENABLE_ENV

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/schedule", tags=["schedule"])


class AddScheduleReq(BaseModel):
    trigger: str  # date | interval | cron
    expr: str
    task: str
    user_id: str = "default_user"
    session_id: Optional[str] = None
    max_runs: Optional[int] = None
    enabled: bool = True


@router.get("/schedules")
async def list_schedules() -> dict:
    return {"schedules": scheduler.list_schedules()}


@router.post("/schedules")
async def add_schedule(req: AddScheduleReq) -> dict:
    if req.trigger not in ("date", "interval", "cron"):
        raise HTTPException(status_code=400, detail=f"未知触发器: {req.trigger}")
    try:
        sid = scheduler.add_schedule(
            trigger=req.trigger, expr=req.expr, task=req.task,
            user_id=req.user_id, session_id=req.session_id,
            max_runs=req.max_runs, enabled=req.enabled,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"schedule_id": sid, "created": True}


@router.get("/schedules/{sid}")
async def get_schedule(sid: str) -> dict:
    s = scheduler.get_schedule(sid)
    if s is None:
        raise HTTPException(status_code=404, detail="计划不存在")
    return s


@router.delete("/schedules/{sid}")
async def remove_schedule(sid: str) -> dict:
    if not scheduler.remove_schedule(sid):
        raise HTTPException(status_code=404, detail="计划不存在")
    return {"schedule_id": sid, "removed": True}


@router.post("/schedules/{sid}/enable")
async def enable_schedule(sid: str, enabled: bool = True) -> dict:
    if not scheduler.enable_schedule(sid, enabled):
        raise HTTPException(status_code=404, detail="计划不存在")
    return {"schedule_id": sid, "enabled": enabled}


@router.get("/driver")
async def driver() -> dict:
    return {
        "env": os.environ.get(_ENABLE_ENV, ""),
        "started": scheduler.running,
    }
