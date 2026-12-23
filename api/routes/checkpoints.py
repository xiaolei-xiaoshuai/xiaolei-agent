"""api/routes/checkpoints.py — turn 级影子 git 快照/回滚 REST 路由。

只 import core.* + fastapi + stdlib（严禁 import cli，见 api 顶层 no-cli-import AST 锁）。
restore 为破坏性操作：请求体须带 `confirm: true` 才执行（对齐 CLI 的 --yes 两步）。
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.services import checkpoints

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/checkpoints", tags=["checkpoints"])


class CreateCheckpointReq(BaseModel):
    sid: str = "default_user"
    workdir: Optional[str] = None
    label: str = ""


class DiffCheckpointReq(BaseModel):
    sid: str = "default_user"
    workdir: Optional[str] = None


class RestoreCheckpointReq(BaseModel):
    sid: str = "default_user"
    workdir: Optional[str] = None
    confirm: bool = False


@router.get("")
async def list_checkpoints(sid: str = "default_user") -> dict:
    return {"checkpoints": checkpoints.list_checkpoints(sid)}


@router.post("")
async def create_checkpoint(req: CreateCheckpointReq) -> dict:
    row = checkpoints.snapshot(req.sid, req.workdir, req.label)
    if row is None:
        raise HTTPException(status_code=500, detail="快照失败（git 不可用或工作树异常）")
    return {"checkpoint": row, "created": True}


@router.post("/diff")
async def diff_checkpoint(cid: str, req: DiffCheckpointReq) -> dict:
    return checkpoints.diff(req.sid, cid, req.workdir)


@router.post("/restore")
async def restore_checkpoint(cid: str, req: RestoreCheckpointReq) -> dict:
    if not req.confirm:
        raise HTTPException(status_code=400, detail="回滚需显式 confirm:true（CLI 对应 --yes 两步确认）")
    if not checkpoints.restore(req.sid, cid, req.workdir):
        raise HTTPException(status_code=404, detail="快照不存在或回滚失败")
    return {"checkpoint_id": cid, "restored": True}
