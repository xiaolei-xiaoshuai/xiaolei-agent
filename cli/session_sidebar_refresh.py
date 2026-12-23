"""会话侧栏实时刷新收集器 (Phase 2, 2026-11-19, 接 Phase 1 commit 4830b416)。

Phase 1 给 cli/pt_app.py 加了持久会话左栏: `_session_rows` 是**开栏那一刻**的纯内存
快照, 期间新开会话 / 新轮次要等下次敲 `/switch panel` 才刷新。本模块补一个 3s 轮询
收集器, 对标 cli/tui_chrome.py 的 ChromeCollector 后台采集模式 (慢数据 TTL 刷 +
内容变化才回调, 渲染侧永远只读快照):

  * `poll_fn` 由 handler 层闭包注入 (mgr.session_overview + _overview_row_parts
    行格式化) → `list[{"sid","line","active"}]`。DB 读发生在**这条线程**里;
    渲染路径 (pt_app.session_sidebar_lines) 仍只读 `_session_rows` 纯内存快照 —
    TUI 渲染红线不变。
  * `on_update(rows, active_sid)` 绑 PTApp 侧 (open_session_sidebar /
    refresh_session_sidebar_active + invalidate)。鸭子类型: 本模块**禁止**依赖
    cli.pt_app / prompt_toolkit / 任何 DB 模块 — 顶层只有
    threading / logging / time / typing (守卫见 tests/regress/test_regress_session_sidebar_refresh.py)。
  * 指纹 = 全行内容 (sid/line/active 归一化) + 推导出的 active_sid,
    **仅变化时**调 on_update — 空闲不空转刷屏。这是任务书 "sids + active_sid"
    键的严格超集: 「新轮次」= 行内 轮/行 数变化 (line 文本变, sid 不变),
    必须把 line 算进指纹才能真正闭环那个 gap。
  * poll_fn / on_update 抛异常**不许杀线程** (log warning + 继续下轮);
    计数 `poll_count` / `update_count` 可测 (轮询次数上界口径)。
  * `stop()` = 置位 stop 事件 + 有界 join 轮询 (默认上界 max(interval, 0.5),
    对齐 tui_bridge 的 0.5s 有界等待惯例 — 线程可能还卡在慢 poll_fn 里,
    到上界返回 False 不挂死; 线程是 daemon, 下一轮边界自退)。

active_sid 推导: poll_fn 返回的 rows 里首个 `active=True` 行的 sid (handler 层
给当前会话标 active); 没有 active 行 → `""`。PTApp 侧 `open_session_sidebar(rows,
active_sid)` 一次把列表和高亮都灌进去, `/switch` 成功后 ≤1 个轮询周期内高亮随动。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

__all__ = ["SessionSidebarCollector"]

logger = logging.getLogger(__name__)

Row = Dict[str, Any]


def _row_key(r: Any) -> Tuple:
    """单行归一化成可哈希 (sid, line, active) — 防御式, 永不抛。"""
    if isinstance(r, dict):
        return (str(r.get("sid", "")), str(r.get("line", "")),
                bool(r.get("active", False)))
    return ("", str(r), False)


def _active_sid_from_rows(rows: List[Any]) -> str:
    for r in rows:
        if isinstance(r, dict) and r.get("active"):
            return str(r.get("sid", ""))
    return ""


class SessionSidebarCollector(threading.Thread):
    """会话侧栏 3s 轮询收集器 (后台 daemon 线程, 只负责在内容变化时通知 UI)。

    用法 (PTApp 侧接线):
      * poll_fn 闭包 (handler 层构造): 读 session_overview → 行格式化 → rows;
      * on_update 绑 `lambda rows, sid: app.open_session_sidebar(rows, sid)` —
        open 内部做 _rebuild_layout + invalidate; 窄终端开不了返回 False,
        由 on_update 实现自己消化 (本模块只透传)。

    生命周期: start() 存活中重入 no-op; stop() 未启动直接返回 True。
    **Thread 一次性语义 (CPython)**: stop() 让线程退场后, 同一对象不能再 start()
    (抛 RuntimeError) — 收集器与 TUI 会话同生命周期, 不设计复用; 要再刷就新建实例。
    """

    def __init__(self, poll_fn: Callable[[], List[Row]],
                 on_update: Callable[[List[Row], str], None],
                 interval: float = 3.0,
                 stop_event: Optional[threading.Event] = None,
                 sleep: Optional[Callable[[float], None]] = None,
                 join_poll_s: float = 0.05) -> None:
        super().__init__(name="session-sidebar-collector")
        self.daemon = True                      # 进程退出时不许拖着 TUI 主循环
        self._poll_fn = poll_fn
        self._on_update = on_update
        self._interval = max(0.0, float(interval))
        self._external_stop = stop_event is not None
        self._stop: threading.Event = stop_event if stop_event is not None else threading.Event()
        self._sleep = sleep                     # 测试注入; None → stop_event.wait(interval)
        self._join_poll_s = max(0.01, float(join_poll_s))
        # 计数 (轮询次数 / 通知次数, 上界口径可测)
        self.poll_count = 0
        self.update_count = 0
        self._fingerprint: Optional[Tuple] = None

    # 观测口 ──────────────────────────────────────────────────────────────────
    def fingerprint(self) -> Optional[Tuple]:
        """当前指纹 ((sid,line,active) 行键元组, active_sid); 首轮前为 None。"""
        return self._fingerprint

    # 生命周期 ────────────────────────────────────────────────────────────────
    def start(self) -> None:
        if self.is_alive():
            return                              # 已存活: 不二次点火
        if not self._external_stop:
            self._stop.clear()                 # owned 事件复位 (首启已是 clear, 防御式)
        super().start()

    def stop(self, join_timeout: Optional[float] = None) -> bool:
        """置位 stop + **有界** join 轮询。线程已停 → True; 到上界仍活着 → False。

        上界默认 max(interval, 0.5) (对齐 tui_bridge 0.5s 有界等待惯例)。线程可能
        正卡在慢 poll_fn / 被注入的不理 stop 的 sleep 里 — 不挂死, 返回 False 后
        daemon 线程会在下一轮边界自退 (调用方无需再管)。
        """
        self._stop.set()
        if not self.is_alive():
            return True
        cap = float(join_timeout) if join_timeout is not None else max(self._interval, 0.5)
        deadline = time.monotonic() + max(0.0, cap)
        while time.monotonic() < deadline:
            if not self.is_alive():
                return True
            time.sleep(self._join_poll_s)
        return not self.is_alive()

    def run(self) -> None:
        while not self._stop.is_set():
            self._tick_once()
            if self._sleep is not None:
                try:
                    self._sleep(self._interval)
                except Exception:
                    # sleep 实现自身抛异常不许杀线程 (与 poll/on_update 同红线)
                    logger.warning("session sidebar collector sleep 抛异常, 继续下轮",
                                   exc_info=True)
            else:
                # stop 事件感知的等待: stop() 置位 → 立即醒来退轮 (不傻等满 interval)
                self._stop.wait(self._interval)

    def _tick_once(self) -> None:
        try:
            rows = self._poll_fn()
        except Exception:
            self.poll_count += 1
            logger.warning("session sidebar poll_fn 抛异常, 下轮重试 (线程存活)",
                           exc_info=True)
            return
        self.poll_count += 1
        if not isinstance(rows, (list, tuple)):
            logger.warning("session sidebar poll_fn 返回非列表值 (%s), 本轮跳过",
                           type(rows).__name__)
            return
        rows = list(rows)
        active_sid = _active_sid_from_rows(rows)
        fp = (tuple(map(_row_key, rows)), active_sid)
        if fp == self._fingerprint:
            return                              # 内容不变: 不回调, 空闲不空转刷屏
        self._fingerprint = fp                 # 先提交指纹再回调 (与 ChromeCollector 同口径)
        try:
            self._on_update(rows, active_sid)
            self.update_count += 1
        except Exception:
            # 指纹已提交: 相同内容下轮不再重触发 (UI 侧重试自行兜底)
            logger.warning("session sidebar on_update 抛异常 (指纹已提交, 相同内容不重触发)",
                           exc_info=True)
