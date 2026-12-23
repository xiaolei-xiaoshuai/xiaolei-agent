"""api/routes/webhook.py — 外部 Webhook REST 路由。

只 import core.* + fastapi + stdlib（严禁 import cli，见
tests/regress/test_regress_ui_command_catalog.py AST 锁：api 顶层不得 import cli）。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from api.webhook import webhook_manager

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/webhook", tags=["webhook"])


class AddWebhookReq(BaseModel):
    task: str
    secret: str = ""
    user_id: str = "default_user"
    session_id: Optional[str] = None
    max_trigger: Optional[int] = None
    enabled: bool = True


@router.post("/{wid}")
async def receive_webhook(wid: str, request: Request) -> dict:
    """外部 HTTP 触发入口（如 GitHub push / 自定义 Webhook）。

    校验密钥后，在后台派发 run_unified 任务，立即返回 accepted。
    """
    body = await request.body()
    payload: Any = None
    if body:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = {"raw": body.decode("utf-8", errors="replace")}
    provided_secret = request.headers.get("x-webhook-secret")
    result = await webhook_manager.trigger(wid, payload, provided_secret)
    status = int(result.pop("status", 200))
    if not result.get("accepted"):
        raise HTTPException(status_code=status, detail=result.get("reason"))
    return result


@router.get("")
async def list_webhooks() -> dict:
    return {"webhooks": webhook_manager.list_webhooks()}


@router.post("")
async def add_webhook(req: AddWebhookReq) -> dict:
    wid = webhook_manager.add_webhook(
        task=req.task,
        secret=req.secret,
        user_id=req.user_id,
        session_id=req.session_id,
        max_trigger=req.max_trigger,
        enabled=req.enabled,
    )
    return {"webhook_id": wid, "created": True}


@router.get("/{wid}")
async def get_webhook(wid: str) -> dict:
    wh = webhook_manager.get_webhook(wid)
    if wh is None:
        raise HTTPException(status_code=404, detail="webhook 不存在")
    return wh


@router.delete("/{wid}")
async def remove_webhook(wid: str) -> dict:
    if not webhook_manager.remove_webhook(wid):
        raise HTTPException(status_code=404, detail="webhook 不存在")
    return {"webhook_id": wid, "removed": True}


@router.post("/{wid}/enable")
async def enable_webhook(wid: str, enabled: bool = True) -> dict:
    if not webhook_manager.enable_webhook(wid, enabled):
        raise HTTPException(status_code=404, detail="webhook 不存在")
    return {"webhook_id": wid, "enabled": enabled}
