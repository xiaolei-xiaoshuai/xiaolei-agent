"""截图工具结果 → Browser Live 帧总线的自动推帧（2026-11-26）。

挂点：`tool_executor.execute_tool_call()` 拿到结果后 best-effort 调用
`publish_from_tool_result()`。任何工具只要**结果里真的含图片**（MCP image content /
data URL / image 字段），就自动推一帧到 8801「实时画面」视图，无需 agent 显式调
推帧 API。这样 Browser Live 从「等待画面帧」的空通道变成真正的实时回传面。

识别形状（按优先级）：
  1. MCP: result["content"] = [{"type":"image","data":"<base64>","mimeType":"image/png"}, ...]
  2. dict 带 data/image/base64 字段（含 mime/mimeType）
  3. 字符串中 data:image/<mime>;base64,<data>

红线：
  - best-effort：提取/推帧任何异常一律吞掉，绝不改变工具返回语义。
  - 只在结果含图片时推；纯文本结果零开销。
  - core 层实现，不 import api（core→api 反向依赖禁令）。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_DEFAULT_CHANNEL = "default"
_DATA_URL_PREFIX = "data:image/"
_MAX_SCAN_DEPTH = 6


def _norm_data_url(value: str, *, trusted: bool = False) -> Optional[Tuple[str, str]]:
    """data:image/png;base64,xxx → ('xxx','image/png')；纯 base64 → (xxx,'image/png')。

    trusted=True 用于 MCP 明确标了 type=image 的 content（短 base64 也合法，如 1x1 PNG）。
    """
    if not isinstance(value, str) or not value:
        return None
    s = value.strip()
    if s.startswith(_DATA_URL_PREFIX):
        head, sep, body = s.partition(",")
        if not sep:
            return None
        mime = head[len(_DATA_URL_PREFIX):].split(";", 1)[0].strip() or "png"
        if "/" not in mime:
            mime = f"image/{mime}"
        return body, mime
    # 纯 base64：字符集 + 长度判定（trusted 时放宽长度）
    min_len = 0 if trusted else 40
    if len(s) >= min_len and " " not in s and not s.startswith("{") and not s.startswith("["):
        return s, "image/png"
    return None


def _scan(obj: Any, depth: int = 0) -> Optional[Tuple[str, str]]:
    """递归找第一张图片；返回 (base64, mime)。"""
    if depth > _MAX_SCAN_DEPTH:
        return None
    if isinstance(obj, dict):
        typ = str(obj.get("type", "")).lower()
        mime = str(obj.get("mimeType") or obj.get("mime") or "image/png")
        # MCP image content
        if typ == "image":
            for key in ("data", "base64", "image", "content"):
                v = obj.get(key)
                got = _norm_data_url(v, trusted=True) if isinstance(v, str) else None
                if got:
                    return got[0], got[1] or mime
        # 通用 image/base64 字段
        for key in ("image", "base64", "image_base64", "data"):
            if key in obj:
                got = _norm_data_url(obj[key])
                if got:
                    return got[0], got[1] or mime
        for v in obj.values():
            got = _scan(v, depth + 1)
            if got:
                return got
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            got = _scan(v, depth + 1)
            if got:
                return got
    elif isinstance(obj, str):
        got = _norm_data_url(obj)
        if got:
            return got
    return None


def _session_id(ctx: Any) -> str:
    try:
        from core.multi_agent_v2.agents.subagent.events import agent_from_ctx
        sid, _, _ = agent_from_ctx(ctx)
        return str(sid or "")
    except Exception:
        return ""


# 截图帧去重（照 OMB screen-frame-gate：画面没变不推，省带宽）。仅对桌面/浏览器截图做。
import hashlib as _hashlib
_LAST_FRAME_HASH: Dict[str, str] = {}


def _is_screen_tool(tool_name: str) -> bool:
    t = tool_name.lower()
    return t.startswith(("computer_screenshot", "browser_screenshot", "agent_browser_screenshot"))


def publish_from_tool_result(tool_name: str, result: Dict[str, Any], *, ctx: Any = None) -> bool:
    """结果含图片则推帧并返回 True；否则 False。异常一律吞掉。"""
    try:
        if not isinstance(result, dict) or not result.get("success"):
            return False
        got = _scan(result.get("result"))
        if not got:
            return False
        data, mime = got
        # 帧去重：同一工具连续截图若画面未变，跳过（OMB screenFrameHash 同口径）
        if _is_screen_tool(tool_name):
            h = _hashlib.sha256(data.encode("utf-8", "ignore")).hexdigest()
            if _LAST_FRAME_HASH.get(tool_name) == h:
                logger.debug("Browser Live: 工具 %s 截图未变化，跳过推帧", tool_name)
                return False
            _LAST_FRAME_HASH[tool_name] = h
        from core.services.live_frames import publish_frame
        sid = _session_id(ctx)
        meta = {"tool": tool_name, "source": "tool_result", "session": sid}
        publish_frame(data, _DEFAULT_CHANNEL, mime=mime, **meta)
        # 同时推到会话频道，便于按会话订阅隔离画面
        if sid:
            publish_frame(data, sid, mime=mime, **meta)
        logger.debug("Browser Live: 工具 %s 截图已推帧 (%d bytes)", tool_name, len(data))
        return True
    except Exception as e:
        logger.debug("Browser Live 推帧降级（忽略）: %s", e)
        return False


__all__ = ["publish_from_tool_result"]
