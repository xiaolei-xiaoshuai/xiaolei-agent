"""操作目标窗口 — 跨进程共享状态（2026-12-02）。

解决「观察/操作错位」：Screen Watch 看到的窗口 ≠ computer_* 操作的前台窗口。
用户显式选定一个窗口作为操作目标后：
  - 后端 REST 读写本状态（网页端 UI）
  - computer-mcp 独立子进程读同一文件，让 a11y 工具默认作用于目标窗口

用文件而非内存：computer-mcp 是独立 stdio 进程，不共享后端内存。
路径单一来源：core/paths.py::state_dir()（测试态 XIAOLEI_STATE_DIR 重定向）。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_FILENAME = "target_window.json"
_lock = threading.RLock()


def _path() -> Path:
    try:
        from core.paths import state_dir
        return state_dir() / _FILENAME
    except Exception:
        return Path(os.path.expanduser("~/.xiaolei")) / _FILENAME


def get_target() -> Dict[str, Any]:
    """读当前操作目标；无目标返回 {window_id:'',...}（稳定形状，前端好消费）。"""
    empty = {"window_id": "", "app": "", "title": "", "source": "", "set_at": None}
    try:
        with _path().open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return empty
        return {**empty, **{k: data[k] for k in empty if k in data}}
    except FileNotFoundError:
        return empty
    except Exception as e:
        logger.debug("target_window 读取失败: %s", e)
        return empty


def set_target(window_id: str, app: str = "", title: str = "", source: str = "manual") -> Dict[str, Any]:
    """设置操作目标。window_id 为空 = 清除目标。原子写。"""
    import time
    with _lock:
        p = _path()
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "window_id": str(window_id or ""),
            "app": str(app or ""),
            "title": str(title or "")[:200],
            "source": str(source or "manual")[:64],
            "set_at": time.time() if window_id else None,
        }
        # 原子写：同目录临时文件 + os.replace
        fd, tmp = tempfile.mkstemp(prefix="target_window.", suffix=".tmp", dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return data


def clear_target() -> Dict[str, Any]:
    return set_target("", source="clear")


__all__ = ["get_target", "set_target", "clear_target"]
