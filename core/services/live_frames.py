"""实时画面帧总线（Browser Live）—— core 层中立实现。

放在 core/services 而非 api，让工具执行层（core/multi_agent_v2/agents/tool_executor.py）
能在截图工具返回后直接推帧，不引入 core→api 反向依赖（AGENTS.md 分层红线）。
api/live.py 从本模块 re-export，网页 REST/WS 与 core 工具层共用同一单例。

纯内存、best-effort：无订阅者不影响生产，WS 断线重连由最近一帧快照恢复画面。
2026-11-26 落地。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class LiveFrame:
    data: str            # base64 PNG（不带 data: 前缀）
    mime: str = "image/png"
    meta: Dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)

    def to_ws(self) -> Dict[str, Any]:
        return {
            "type": "frame",
            "data": self.data,
            "mime": self.mime,
            "meta": self.meta,
            "ts": self.ts,
        }


class FrameHub:
    """每 channel 一个订阅者集合 + 最近一帧（重连快照）。"""

    def __init__(self) -> None:
        self._subs: Dict[str, List[asyncio.Queue]] = {}
        self._last: Dict[str, LiveFrame] = {}
        self._count: Dict[str, int] = {}

    def publish(self, frame: LiveFrame, channel: str = "default") -> None:
        self._last[channel] = frame
        self._count[channel] = self._count.get(channel, 0) + 1
        for q in list(self._subs.get(channel, [])):
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                # 慢消费者丢帧不阻塞生产者（画面流允许丢帧）
                pass

    def last(self, channel: str = "default") -> Optional[LiveFrame]:
        return self._last.get(channel)

    def status(self, channel: str = "default") -> Dict[str, Any]:
        f = self._last.get(channel)
        return {
            "channel": channel,
            "has_frame": f is not None,
            "frame_count": self._count.get(channel, 0),
            "last_ts": f.ts if f else None,
            "subscribers": len(self._subs.get(channel, [])),
        }

    def subscribe(self, channel: str = "default") -> tuple[asyncio.Queue, Any]:
        q: asyncio.Queue = asyncio.Queue(maxsize=8)

        def unsub() -> None:
            try:
                self._subs.get(channel, []).remove(q)
            except ValueError:
                pass

        self._subs.setdefault(channel, []).append(q)
        return q, unsub

    async def stream(self, channel: str = "default") -> AsyncIterator[LiveFrame]:
        q, unsub = self.subscribe(channel)
        try:
            while True:
                yield await q.get()
        finally:
            unsub()


frame_hub = FrameHub()


def publish_frame(data: str, channel: str = "default", *, mime: str = "image/png", **meta: Any) -> None:
    """供上游（工具层 / 外部脚本）推一帧的薄包装。"""
    frame_hub.publish(LiveFrame(data=data, mime=mime, meta=meta), channel)


__all__ = ["LiveFrame", "FrameHub", "frame_hub", "publish_frame"]
