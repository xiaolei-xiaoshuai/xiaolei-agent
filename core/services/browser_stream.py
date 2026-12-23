"""agent-browser 帧流桥接（照 OpenMausBot `server/browser-live.ts` 实现）。

OMB 架构：agent-browser daemon 在 `~/.agent-browser/<session>.stream` 写 loopback
HTTP 端口；其 stream server 在 `ws://127.0.0.1:<port>/?pacing=ack&maxFps=15` 推 CDP
screencast 帧（JPEG/PNG base64 + seq + metadata）。OMB 的 BrowserLive 连该 WS、
校验帧、转发给网页 viewer。本模块做同样的事，但转发目标是 core 帧总线 `frame_hub`
（8801「实时画面」视图消费），不引入 core→api 反向依赖。

- `stream_port(session)`：照 OMB `browserDaemonFile()` 解析 .stream 端口。
- `normalize_frame(msg)`：照 OMB `normalizeBrowserLiveMessage()` 校验 viewer 协议帧。
- `BrowserStreamBridge`：后台任务连接 WS、收帧、推帧，断线指数退避重连；daemon 未起时
  静默轮询（不写错误日志），起来后自动接上。best-effort，绝不影响主链路。

2026-11-26 落地。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_STREAM_QUERY = "?pacing=ack&maxFps=15"
_MAX_FRAME = 3 * 1024 * 1024
_RECONNECT_BASE_S = 1.0
_RECONNECT_CAP_S = 15.0

# OMB: /9j/ = JPEG, iVBORw0KGgo = PNG —— 只接受这两种 base64 图片头
_IMAGE_PREFIXES = ("/9j/", "iVBORw0KGgo")


def stream_dir() -> Path:
    """照 OMB：AGENT_BROWSER_SOCKET_DIR > XDG_RUNTIME_DIR/agent-browser > ~/.agent-browser。"""
    override = os.environ.get("AGENT_BROWSER_SOCKET_DIR", "").strip()
    if override:
        return Path(override)
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        return Path(xdg) / "agent-browser"
    return Path.home() / ".agent-browser"


def stream_port(session: str) -> Optional[int]:
    """读 `<session>.stream` 首行端口（daemon 退出时文件会被删除）。"""
    try:
        path = stream_dir() / f"{session}.stream"
        port = int(path.read_text(encoding="utf-8").splitlines()[0].strip())
        return port if 0 < port < 65536 else None
    except Exception:
        return None


def _is_int(v: Any, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def _is_num(v: Any, lo: float, hi: float) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def normalize_frame(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """校验并投影 viewer 协议帧（照 OMB normalizeBrowserLiveMessage 的 frame 分支）。"""
    try:
        if not isinstance(msg, dict) or msg.get("type") != "frame":
            return None
        seq, data = msg.get("seq"), msg.get("data")
        if not _is_int(seq, 1, 2**53 - 1):
            return None
        if not isinstance(data, str) or len(data) > _MAX_FRAME or not data.startswith(_IMAGE_PREFIXES):
            return None
        # base64 字符集（OMB: /^[A-Za-z0-9+/]*={0,2}$/）
        if any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=" for c in data):
            return None
        meta = msg.get("metadata")
        if not isinstance(meta, dict):
            return None
        w, h = meta.get("deviceWidth"), meta.get("deviceHeight")
        if not _is_int(w, 1, 8192) or not _is_int(h, 1, 8192) or w * h > 16_777_216:
            return None
        try:
            base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            return None
        fmt = "jpeg" if data.startswith("/9j/") else "png"
        return {
            "type": "frame",
            "seq": seq,
            "data": data,
            "format": fmt,
            "metadata": {
                "deviceWidth": w,
                "deviceHeight": h,
                "offsetTop": meta.get("offsetTop") if _is_num(meta.get("offsetTop", 0), 0, 8192) else 0,
                "pageScaleFactor": meta.get("pageScaleFactor") if _is_num(meta.get("pageScaleFactor", 1), 0.01, 100) else 1,
                "scrollOffsetX": meta.get("scrollOffsetX") if _is_num(meta.get("scrollOffsetX", 0), -1e8, 1e8) else 0,
                "scrollOffsetY": meta.get("scrollOffsetY") if _is_num(meta.get("scrollOffsetY", 0), -1e8, 1e8) else 0,
                "timestamp": meta.get("timestamp") if _is_num(meta.get("timestamp", 0), 0, 2**53 - 1) else 0,
            },
        }
    except Exception:
        return None


class BrowserStreamBridge:
    """后台桥接 agent-browser daemon 的 screencast 帧到 core 帧总线。"""

    def __init__(self, session: str = "xiaolei") -> None:
        self.session = session
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._port: Optional[int] = None
        self._frames = 0
        self._last_seq: Optional[int] = None
        self._last_error = ""

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="browser-stream-bridge")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def status(self) -> Dict[str, Any]:
        return {
            "session": self.session,
            "running": self._running,
            "port": self._port,
            "connected": self._port is not None,
            "frames": self._frames,
            "last_seq": self._last_seq,
            "last_error": self._last_error,
        }

    async def _loop(self) -> None:
        attempt = 0
        while self._running:
            port = stream_port(self.session)
            if port is None:
                self._port = None
                await asyncio.sleep(min(_RECONNECT_BASE_S * 2**min(attempt, 4), _RECONNECT_CAP_S))
                attempt += 1
                continue
            self._port = port
            try:
                import websockets
                uri = f"ws://127.0.0.1:{port}/{_STREAM_QUERY}"
                async with websockets.connect(uri, max_size=_MAX_FRAME + 4096) as ws:
                    self._last_error = ""
                    attempt = 0
                    async for raw in ws:
                        if not self._running:
                            return
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        frame = normalize_frame(msg)
                        if frame is None:
                            continue
                        self._frames += 1
                        self._last_seq = frame["seq"]
                        # 2026-12-02: pacing=ack 协议 —— daemon 推一帧后要等 viewer
                        # 回 {"type":"ack","seq":N} 才推下一帧。此前 bridge 只收不 ack，
                        # 永远卡在 seq=1（导航后画面停在旧页）。照 OMB browser-live.ts
                        # 的 ack 分支补回执，连续 screencast 才会持续推进。
                        try:
                            await ws.send(json.dumps({"type": "ack", "seq": frame["seq"]}))
                        except Exception as e:
                            logger.debug("browser stream ack 失败: %s", e)
                        self._publish(frame)
            except asyncio.CancelledError:
                return
            except Exception as e:
                self._last_error = str(e)[:200]
            if self._running:
                await asyncio.sleep(min(_RECONNECT_BASE_S * 2**min(attempt, 4), _RECONNECT_CAP_S))
                attempt += 1

    def _publish(self, frame: Dict[str, Any]) -> None:
        try:
            from core.services.live_frames import publish_frame
            meta = {
                "source": "agent-browser",
                "session": self.session,
                "seq": frame["seq"],
                "format": frame["format"],
                "metadata": frame["metadata"],
            }
            # 传原始 base64（与工具结果推帧同口径）；mime 单独给，前端拼 data URL
            data = frame["data"]
            publish_frame(data, "default", mime=f"image/{frame['format']}", **meta)
            if self.session:
                publish_frame(data, self.session, mime=f"image/{frame['format']}", **meta)
        except Exception as e:
            logger.debug("browser stream 推帧降级: %s", e)


browser_stream = BrowserStreamBridge()

__all__ = ["stream_port", "normalize_frame", "BrowserStreamBridge", "browser_stream"]
