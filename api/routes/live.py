"""api/routes/live.py — 网页实时画面（Browser Live）+ 人机互斥锁 REST/WS。

只 import core.* / api.live + fastapi + stdlib（严禁 import cli，AST 锁）。
WS 路径与前端 xlb-api 的 useLive* hooks 同源：
  - /api/live/browser/ws?channel=  → 首连推最近一帧快照，之后逐帧推
  - /api/live/lock/ws              → 首连推锁状态，之后推状态变化
2026-11-26 落地。
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from api.live import LiveFrame, frame_hub
from core.services.human_lock import human_lock
from core.services.browser_takeover import takeover

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/live", tags=["live"])


class PublishFrameReq(BaseModel):
    data: str                  # base64 PNG（不带 data: 前缀）
    channel: str = "default"
    mime: str = "image/png"
    meta: Dict[str, Any] = {}


class SetLockReq(BaseModel):
    locked: bool
    reason: str = ""


class TakeoverReq(BaseModel):
    owner: str = "web"
    reason: str = ""


class SetTargetReq(BaseModel):
    window_id: str
    app: str = ""
    title: str = ""
    source: str = "manual"


@router.get("/status")
async def status(channel: str = "default") -> dict:
    from core.services.browser_stream import browser_stream
    from core.services.target_window import get_target
    from core.services.display_stream import display_stream
    return {
        "browser": frame_hub.status(channel),
        "lock": human_lock.status(),
        "stream": browser_stream.status(),
        "takeover": takeover.status(),
        "target_window": get_target(),
        "agent_display": display_stream.status(),
    }


# ── 操作目标窗口（把 Screen Watch 看到的窗口绑成 agent 的操作目标）──
@router.get("/target-window")
async def get_target_window() -> dict:
    from core.services.target_window import get_target
    return get_target()


@router.post("/target-window")
async def set_target_window(req: SetTargetReq) -> dict:
    from core.services.target_window import set_target
    return set_target(req.window_id, req.app, req.title, req.source)


@router.post("/target-window/clear")
async def clear_target_window() -> dict:
    from core.services.target_window import clear_target
    return clear_target()


# ── agent 独立屏工作区（2026-12-02）──
# 把一块 display 的画面持续推到 agent-display 频道，网页看板实时观察。
# 默认选非主屏那块；BetterDisplay 虚拟屏建好后通过 display_id 指定即可。
class DisplayConfigReq(BaseModel):
    display_id: Optional[int] = None
    fps: Optional[float] = None


@router.get("/display/status")
async def display_status() -> dict:
    from core.services.display_stream import display_stream
    return display_stream.status()


@router.post("/display/config")
async def display_config(req: DisplayConfigReq) -> dict:
    from core.services.display_stream import display_stream
    return display_stream.configure(display_id=req.display_id, fps=req.fps)


# ── 桌面(Space)切换辅助（2026-12-02）──
# macOS 不暴露当前 Space 编号，也不提供跳到指定 Space 的公开 API，
# 只能相对切换（Control+→/←）。配合「整个屏幕」共享使用：切到哪显示哪。
class SpaceSwitchReq(BaseModel):
    direction: str = "next"   # next / prev


@router.post("/space/switch")
async def switch_space(req: SpaceSwitchReq) -> dict:
    if req.direction not in ("next", "prev"):
        raise HTTPException(status_code=400, detail="direction 只能是 next / prev")
    import subprocess
    code = 124 if req.direction == "next" else 123  # 124=→, 123=←
    try:
        r = subprocess.run(
            ["osascript", "-e", f'tell application "System Events" to key code {code} using control down'],
            capture_output=True, text=True, timeout=8,
        )
        ok = r.returncode == 0
        return {"ok": ok, "direction": req.direction,
                "note": "已发送 Control+方向键；macOS 不暴露当前 Space 编号，请通过共享画面确认切换结果。" if ok else r.stderr[:200]}
    except Exception as e:
        return {"ok": False, "direction": req.direction, "note": str(e)[:200]}


@router.get("/target-window/candidates")
async def target_window_candidates() -> dict:
    """列出可设为操作目标的窗口（走 agent-desktop list-windows）"""
    import subprocess
    cmd = subprocess.run(["agent-desktop", "list-windows"], capture_output=True, text=True, timeout=15)
    try:
        data = json.loads(cmd.stdout)
        wins = data.get("data", []) if data.get("ok") else []
    except Exception:
        wins = []
    rows = [{"window_id": w.get("id", ""), "app": w.get("app_name", ""),
             "title": w.get("title", ""), "accessible": bool(w.get("accessible")),
             "visible": bool(w.get("visible"))}
            for w in wins if w.get("id") and (w.get("visible") or w.get("accessible"))]
    return {"windows": rows}



# ── 浏览器双向接管（人操控 agent 的浏览器）──
@router.get("/takeover")
async def takeover_status() -> dict:
    return takeover.status()


@router.post("/takeover/take")
async def takeover_take(req: TakeoverReq) -> dict:
    return takeover.take(req.owner, req.reason)


@router.post("/takeover/release")
async def takeover_release(owner: str = "web") -> dict:
    return takeover.release(owner)


@router.post("/takeover/input")
async def takeover_input(msg: dict) -> dict:
    ok = takeover.inject(msg)
    if not ok:
        raise HTTPException(status_code=409, detail="输入未注入（无人接管 / daemon 未起 / 命令被拒）")
    return {"injected": True}


@router.get("/browser/frame")
async def last_frame(channel: str = "default") -> dict:
    f = frame_hub.last(channel)
    if f is None:
        return {"has_frame": False}
    return {"has_frame": True, **f.to_ws()}


@router.post("/browser/frame")
async def publish_frame(req: PublishFrameReq) -> dict:
    if not req.data:
        raise HTTPException(status_code=400, detail="data（base64 帧）不能为空")
    frame_hub.publish(LiveFrame(data=req.data, mime=req.mime, meta=req.meta), req.channel)
    return frame_hub.status(req.channel)


@router.get("/lock")
async def get_lock() -> dict:
    return human_lock.status()


@router.post("/lock")
async def set_lock(req: SetLockReq) -> dict:
    return human_lock.set(req.locked, req.reason)


@router.websocket("/browser/ws")
async def browser_live_ws(websocket: WebSocket, channel: str = "default"):
    await websocket.accept()
    last = frame_hub.last(channel)
    if last is not None:
        await websocket.send_json(last.to_ws())
    q, unsub = frame_hub.subscribe(channel)
    try:
        while True:
            frame = await q.get()
            await websocket.send_json(frame.to_ws())
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug("browser live ws 退出: %s", e)
    finally:
        unsub()


@router.websocket("/takeover/ws")
async def takeover_ws(websocket: WebSocket):
    """人接管浏览器的 WS 通道：收 {type:take|release|input_*|navigate}，注入 agent 浏览器。"""
    await websocket.accept()
    owner = websocket.query_params.get("owner") or f"web-{id(websocket)}"
    await websocket.send_json({"type": "status", **takeover.status()})
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg: Dict[str, Any] = json.loads(raw)
            except Exception:
                continue
            typ = str(msg.get("type", ""))
            if typ == "take":
                await websocket.send_json({"type": "status", **takeover.take(owner, msg.get("reason", ""))})
            elif typ == "release":
                await websocket.send_json({"type": "status", **takeover.release(owner)})
            elif typ in ("input_mouse", "input_keyboard", "navigate"):
                ok = takeover.inject(msg)
                if not ok:
                    await websocket.send_json({"type": "error", "message": "输入注入失败"})
            elif typ == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        # 断线自动归还（防「人走了 agent 一直被锁」）——OMB 的 dropped hold 简化版
        if takeover.status().get("owner") == owner:
            takeover.release(owner)
    except Exception as e:
        logger.debug("takeover ws 退出: %s", e)
        if takeover.status().get("owner") == owner:
            takeover.release(owner)


@router.websocket("/lock/ws")
async def lock_live_ws(websocket: WebSocket):
    await websocket.accept()
    await websocket.send_json({"type": "lock", **human_lock.status()})
    q: asyncio.Queue = asyncio.Queue(maxsize=8)

    def on_change(snap: Dict[str, Any]) -> None:
        try:
            q.put_nowait({"type": "lock", **snap})
        except asyncio.QueueFull:
            pass

    unsub = human_lock.subscribe(on_change)
    try:
        while True:
            await websocket.send_json(await q.get())
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug("lock live ws 退出: %s", e)
    finally:
        unsub()
