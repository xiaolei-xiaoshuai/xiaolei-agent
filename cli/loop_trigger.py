"""事件/触发式外循环的调度层（2026-11-22）。

两种触发，共用同一套 goal 验证/续接代码（run_loop_once）：
  - B 启动续接：会话启动时若账本有 pending 的 /loop 循环（watch=True、done=False），
    自动跑一轮，靠 loop_continuation 账本保持 loop_id 不变。
  - C 事件触发：往触发目录放 .txt 文件 → 本服务检测 → 通过 line_sink 注入
    `/loop __tick__` 一行 → repl 排队 → handle_loop 的 __tick__ 分支跑一轮。

设计红线：
  - CLI 不做常驻定时器（那是 daemon 的活）；本服务只在已有会话里挂监听。
  - 所有入口 env 门控（默认关），异常静默，绝不阻断 CLI 启动/退出。
  - 不抢 /goal；只认 watch=True 的循环（/loop 注册），不碰 /goal 一次性自检。
  - 双路检测（2026-11-26 修复）：轮询线程恒开（0.5s 上限兜底）+ watchdog 可用时
    事件层提速。macOS FSEvents 只发 Modified/Closed（从不发 Created），单靠
    watchdog 会漏；防抖 + .done 改名去重，双路重叠无害。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from core.paths import state_dir

logger = logging.getLogger(__name__)


def _flag(name: str, default: bool = False) -> bool:
    """XIAOLEI_* 开关读取：1/true/yes/on 开，0/off/false/no 关。默认 default。"""
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _autoresume_enabled() -> bool:
    """启动自动续接一轮（B）。默认关。"""
    return _flag("XIAOLEI_LOOP_AUTORESUME", False)


def _watch_enabled() -> bool:
    """触发目录监听（C）。默认关。"""
    return _flag("XIAOLEI_LOOP_WATCH", False)


def trigger_dir(user_id: str) -> Path:
    """触发目录：state_dir()/loop/trigger/<user_id>/，env 可覆盖根。"""
    override = (os.environ.get("XIAOLEI_LOOP_TRIGGER_DIR") or "").strip()
    base = Path(override).expanduser() if override else (state_dir() / "loop" / "trigger")
    return base / (user_id or "default_user")


async def maybe_autoresume_once(cli) -> dict:
    """启动跑一轮（B）：有 pending 的 /loop 循环才跑，异常静默。

    返回 {"ran": bool, ...}，供调用方（可选）记录；不影响启动流程。
    """
    if not _autoresume_enabled():
        return {"ran": False, "reason": "disabled"}
    try:
        from core.memory.loop_continuation import list_pending_loops
        from cli.handlers.loop_handler import run_loop_once

        user_id = getattr(cli, "user_id", "default_user")
        pending = list_pending_loops(user_id, watch_only=True)
        if not pending:
            return {"ran": False, "reason": "no_pending_loop"}
        return await run_loop_once(cli)
    except Exception as e:
        logger.warning("loop 启动续接跳过（不影响启动）: %s", e)
        return {"ran": False, "reason": f"error: {e}"}


class LoopTriggerService:
    """监听触发目录的 .txt 文件，注入 `/loop __tick__` 一行。

    line_sink: 形如 callable(str) 的注入函数（用 pt_app._submit_line）。
    处理过的文件改名 .done 防重；1 秒防抖，避免同文件重复触发。
    """

    _DEBOUNCE_S = 1.0

    def __init__(self, directory: Path, line_sink: Callable[[str], None], *,
                 user_id: str = "default_user"):
        self.directory = Path(directory)
        self.line_sink = line_sink
        self.user_id = user_id
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._seen: dict[str, float] = {}   # 文件名 → 上次处理时刻（防抖）

    def start(self) -> bool:
        if not _watch_enabled():
            return False
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning("触发目录创建失败，跳过 loop watcher: %s", e)
            return False
        if self._thread is not None and self._thread.is_alive():
            return True

        # 双路检测：轮询线程恒开（0.5s 上限，macOS FSEvents 不发 Created 事件，
        # 单靠 watchdog 事件层会漏）；watchdog 可用时再挂事件层提速。
        # 两路都进 _consider：防抖(1s) + .done 改名去重，重叠无害。
        self._thread = threading.Thread(
            target=self._poll_loop, name="loop-trigger-poll", daemon=True)
        self._thread.start()
        if self._start_watchdog():
            logger.info("LoopTriggerService 启动（轮询+watchdog）: %s", self.directory)
        else:
            logger.info("LoopTriggerService 启动（轮询）: %s", self.directory)
        return True

    def _start_watchdog(self) -> bool:
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except Exception:
            return False

        svc = self

        class _Handler(FileSystemEventHandler):
            def _on_file(self, path: Any):
                if not getattr(path, "is_directory", False):
                    svc._consider(Path(path))

            def on_created(self, event):
                self._on_file(event.src_path)

            def on_moved(self, event):
                self._on_file(event.dest_path)

            def on_modified(self, event):
                # macOS FSEvents 对新建文件只发 Modified/Closed（无 Created）
                self._on_file(event.src_path)

        try:
            self._observer = Observer()
            self._observer.schedule(_Handler(), str(self.directory), recursive=False)
            self._observer.start()
            return True
        except Exception as e:
            logger.warning("watchdog 启动失败，降级轮询: %s", e)
            return False

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                for p in self.directory.glob("*.txt"):
                    self._consider(p)
            except Exception as e:
                logger.debug("loop trigger 轮询异常: %s", e)
            self._stop.wait(0.5)

    def _consider(self, path: Path) -> None:
        """处理一个候选触发文件：防重 + 防抖 + 注入一行 + 改名 .done。"""
        if path.suffix.lower() != ".txt" or not path.exists():
            return
        now = time.monotonic()
        last = self._seen.get(path.name, 0.0)
        if now - last < self._DEBOUNCE_S:
            return
        self._seen[path.name] = now
        try:
            content = path.read_text(encoding="utf-8").strip()
        except Exception:
            content = ""
        line = "/loop __tick__" + ((" " + content) if content else "")
        try:
            self.line_sink(line)
            logger.info("loop 触发: %s → 注入一行", path.name)
        except Exception as e:
            logger.warning("loop 触发注入失败: %s", e)
            return
        # 改名防重（.done 后缀不再匹配 *.txt）
        try:
            path.rename(path.with_suffix(".done"))
        except Exception as e:
            logger.debug("触发文件改名失败: %s", e)

    def stop(self) -> None:
        self._stop.set()
        observer = getattr(self, "_observer", None)
        if observer is not None:
            try:
                observer.stop()
                observer.join(timeout=3)
            except Exception:
                pass
            self._observer = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._thread = None
