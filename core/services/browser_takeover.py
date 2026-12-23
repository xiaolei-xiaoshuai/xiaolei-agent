"""浏览器双向接管 — 把人的鼠标键盘注入 agent 的浏览器（对标 OMB browser-live control）。

架构（照 OMB）：
  人 网页「实时画面」→ WS（input_mouse / input_keyboard / take / release）
      → 本模块校验 → agent-browser daemon 的 HTTP relay POST /api/command
      → CDP 注入到 agent 正在用的那个浏览器
  人锁定期间 agent 的 browser_* 工具被权限层拒绝（复用 human_lock），
  人释放后 agent 恢复。

守护 daemon 的 session 与帧流桥接共用（AGENT_BROWSER_SESSION，默认 xiaolei）。
红线：
  - 只接受固定白名单命令（OMB parseBrowserLiveAction 同口径），绝不透传任意 CLI/CDP 命令。
  - 所有输入坐标/按键做范围校验，防注入。
  - daemon 不可达 / 命令被拒 → best-effort 返回 False，不影响主链路。
  - 只在人持有接管权（human_lock.locked()）时接受输入。
2026-11-26 落地。
"""
from __future__ import annotations

import json
import logging
import os
import urllib.request
from typing import Any, Dict, Optional

from core.services.human_lock import human_lock

logger = logging.getLogger(__name__)

_MAX_FIELDS = 16
_MOUSE_EVENTS = {"mouseMoved", "mousePressed", "mouseReleased", "mouseWheel"}
_BUTTONS = {"none", "left", "middle", "right"}
_KEYBOARD_EVENTS = {"keyDown", "keyUp", "char"}


def _session() -> str:
    return os.environ.get("AGENT_BROWSER_SESSION", "xiaolei").strip() or "xiaolei"


def stream_port() -> Optional[int]:
    from core.services.browser_stream import stream_port as _sp
    return _sp(_session())


def _relay(port: int, command: Dict[str, Any], timeout_s: float = 3.0) -> bool:
    """向 daemon 发一条命令；返回是否 dispatched/success。"""
    try:
        body = json.dumps(command).encode()
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/command",
            data=body,
            headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}"},
        )
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode())
        return bool(data.get("success")) or "dispatched" in (data.get("data") or {})
    except Exception as e:
        logger.debug("takeover relay 失败: %s", e)
        return False


def _num(v: Any, lo: float, hi: float) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and lo <= v <= hi


def _int(v: Any, lo: int, hi: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi


def parse_input(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """校验并投影输入消息 → daemon relay 命令；非法返回 None（白名单，绝不透传）。"""
    try:
        if not isinstance(msg, dict) or len(msg) > _MAX_FIELDS:
            return None
        typ = msg.get("type")
        if typ == "input_mouse":
            et = msg.get("eventType")
            x, y = msg.get("x"), msg.get("y")
            button = msg.get("button", "none")
            if et not in _MOUSE_EVENTS or not _num(x, 0, 8192) or not _num(y, 0, 8192):
                return None
            if button not in _BUTTONS:
                return None
            click_count = msg.get("clickCount", 0)
            modifiers = msg.get("modifiers", 0)
            dx, dy = msg.get("deltaX", 0), msg.get("deltaY", 0)
            if not (_int(click_count, 0, 3) and _int(modifiers, 0, 15)
                    and _num(dx, -10000, 10000) and _num(dy, -10000, 10000)):
                return None
            return {"action": "input_mouse", "type": et, "x": x, "y": y,
                    "button": button, "clickCount": click_count, "modifiers": modifiers,
                    "deltaX": dx, "deltaY": dy}
        if typ == "input_keyboard":
            et = msg.get("eventType")
            if et not in _KEYBOARD_EVENTS:
                return None
            if et == "char":
                text = msg.get("text")
                if not isinstance(text, str) or not text or len(text) > 4096:
                    return None
                return {"action": "keyboard", "subaction": "insertText", "text": text}
            key = msg.get("key")
            modifiers = msg.get("modifiers", 0)
            if not isinstance(key, str) or not key or len(key) > 64 or not _int(modifiers, 0, 15):
                return None
            if msg.get("code") is not None and (not isinstance(msg["code"], str) or len(msg["code"]) > 64):
                return None
            cmd: Dict[str, Any] = {"action": "input_keyboard", "type": et, "key": key}
            if msg.get("code") is not None:
                cmd["code"] = msg["code"]
            if msg.get("text") is not None:
                if not isinstance(msg["text"], str) or len(msg["text"]) > 4096:
                    return None
                cmd["text"] = msg["text"]
            return cmd
        if typ == "navigate":
            url = msg.get("url")
            if not isinstance(url, str) or not url or len(url) > 8192:
                return None
            if not url.startswith(("http://", "https://")):
                return None
            # daemon relay 的动作名是 navigate（open 在 daemon 未实现）
            return {"action": "navigate", "url": url}
        return None
    except Exception:
        return None


class TakeoverManager:
    """接管状态机：take / release / 注入输入。"""

    def __init__(self) -> None:
        self._owner: str = ""          # 接管者标识（WS viewer id）
        self._reason = ""

    def status(self) -> Dict[str, Any]:
        return {
            "held": human_lock.locked(),
            "owner": self._owner,
            "reason": self._reason,
            "session": _session(),
            "port": stream_port(),
        }

    def take(self, owner: str, reason: str = "") -> Dict[str, Any]:
        # 幂等：已锁定时不重置计时（与 OMB ComputerControl.take 同口径）
        if not human_lock.locked():
            human_lock.acquire(reason or "人接管浏览器")
        self._owner = str(owner or "owner")
        self._reason = str(reason or "")[:200]
        return self.status()

    def release(self, owner: str = "") -> Dict[str, Any]:
        # 只允许接管者释放（他人不能替还）
        if owner and self._owner and str(owner) != self._owner:
            return self.status()
        human_lock.release()
        self._owner = ""
        self._reason = ""
        return self.status()

    def inject(self, msg: Dict[str, Any]) -> bool:
        # 只有人持有接管权时才接受输入
        if not human_lock.locked():
            logger.debug("takeover inject 拒绝：无人接管")
            return False
        cmd = parse_input(msg)
        if cmd is None:
            return False
        port = stream_port()
        if port is None:
            logger.debug("takeover inject 拒绝：daemon 未起")
            return False
        return _relay(port, cmd)


takeover = TakeoverManager()

__all__ = ["parse_input", "TakeoverManager", "takeover", "stream_port"]
