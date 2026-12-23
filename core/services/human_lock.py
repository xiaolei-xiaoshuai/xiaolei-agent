"""人机互斥锁（对标 OpenMausBot "human hands" 锁）。

网页版 Screen Watch 共享屏幕期间，人类可锁定输入：锁定后 agent 的浏览器/桌面
操控工具（browser_* / computer_* / gui_*）在权限层一律 deny，避免人与 agent
同时抢鼠标键盘。锁状态进程内共享，REST / WS / 权限层三处读同一实例。

线程安全（threading.RLock）：CLI 同步调用与 FastAPI 异步调用并存。
best-effort：任何异常返回安全默认值（locked=False 或原样），不影响主链路。
2026-11-26 落地。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List

logger = logging.getLogger(__name__)


class HumanLock:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._locked = False
        self._reason = ""
        self._since: float | None = None
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

    def acquire(self, reason: str = "") -> Dict[str, Any]:
        with self._lock:
            self._locked = True
            self._reason = str(reason or "")[:200]
            self._since = time.time()
            snap = self.status()
            for fn in list(self._listeners):
                try:
                    fn(snap)
                except Exception:
                    pass
            return snap

    def release(self) -> Dict[str, Any]:
        with self._lock:
            self._locked = False
            self._reason = ""
            self._since = None
            snap = self.status()
            for fn in list(self._listeners):
                try:
                    fn(snap)
                except Exception:
                    pass
            return snap

    def set(self, locked: bool, reason: str = "") -> Dict[str, Any]:
        return self.acquire(reason) if locked else self.release()

    def locked(self) -> bool:
        with self._lock:
            return self._locked

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "locked": self._locked,
                "reason": self._reason,
                "since": self._since,
            }

    def subscribe(self, fn: Callable[[Dict[str, Any]], None]) -> Callable[[], None]:
        """注册状态变化监听；返回取消订阅函数。"""
        with self._lock:
            self._listeners.append(fn)

        def unsub() -> None:
            try:
                with self._lock:
                    if fn in self._listeners:
                        self._listeners.remove(fn)
            except Exception:
                pass

        return unsub


human_lock = HumanLock()

__all__ = ["HumanLock", "human_lock"]
