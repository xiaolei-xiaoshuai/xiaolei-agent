"""TUI 事件循环停摆看门狗 (2026-12-17 用户现场「执行期输入全死」诊断基建)。

背景
----
用户现场 (2026-12-17): 子代理执行期, TUI「按 esc 没法退出、输入框输不进东西」,
随后进程被重启, 无栈可抓。静态扫描把**公共事件循环路径** (LLM AsyncOpenAI /
provider FIFO 队列 / 429 退避 / 工具执行 / 子代理存活轮询 / spinner / 事件总线 /
聚焦窗口 0.3s 刷新 / handoff LLM / select_option offload) 全验干净, 说明停摆落在
一条**罕见路径**上, 静态扫不到。

本看门狗是一条**活性探针** (liveness probe): 后台守护线程周期性往事件循环塞一个
极轻回调 (`Event.set()`, 零业务/零磁盘/零子进程, 不会加重停摆)。只要循环健康,
回调会按时被执行; 一旦循环被某帧卡死超过阈值, 探针在时限内收不到回执 → 判定停摆,
**自动落一份诊断快照** (全部线程栈 + asyncio task 全貌 + 停摆时长) 到
`~/.xiaolei/tui_stall_<时间戳>.log`。下次复现, 直接看快照就知道堵在哪一帧, 把
「间歇性、无法静态复现的卡死」变成「可定位」事件。

红线
----
* 探针**只在**看门狗线程里跑, 唯一跨线程动作是 `loop.call_soon_threadsafe`
  (把回调排进循环的**唯一安全方式**), 回调体只 `Event.set()` — 绝不查库、
  不 subprocess、不读盘, 不给本已停摆的循环添负担。
* 快照写盘也只在看门狗线程 (daemon), 不在事件循环线程。
* 默认开; `XIAOLEI_TUI_LOOP_WATCHDOG=0` 一键回滚 (关)。
* 停摆期间不刷屏: 同一波停摆冷却窗口内只落一份快照。

env
----
* `XIAOLEI_TUI_LOOP_WATCHDOG`       默认 on; 0/off/ false/no 关 (回滚)
* `XIAOLEI_TUI_LOOP_WATCHDOG_MS`    判停摆阈值, 默认 2000ms (<=0 用默认)
* `XIAOLEI_TUI_LOOP_WATCHDOG_INTERVAL`  探针间隔(秒), 默认 1.0 (<=0 用默认)
* `XIAOLEI_TUI_LOOP_WATCHDOG_COOLDOWN`  同波停摆只落一份的冷却(秒), 默认 15
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
import traceback
from typing import Optional


_DEFAULT_THRESHOLD_S = 2.0
_DEFAULT_INTERVAL_S = 1.0
_DEFAULT_COOLDOWN_S = 15.0


def _env_flag(name: str, default: bool = True) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    return v in ("on", "1", "true", "yes")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _default_dump_dir() -> str:
    return os.path.expanduser("~/.xiaolei")


def watchdog_enabled() -> bool:
    """看门狗总开关 (env 读, 便于测试 monkeypatch 回滚路径)。"""
    return _env_flag("XIAOLEI_TUI_LOOP_WATCHDOG", True)


class TuiLoopWatchdog:
    """事件循环停摆看门狗。

    用法 (pt_app 接线):
        wd = TuiLoopWatchdog(loop)
        if wd.enabled:
            wd.start()
        ...
        wd.stop()

    线程模型: 一个 daemon 线程 `_run` 循环; 每 `_interval` 秒调一次 `_probe_once`。
    `_probe_once` 把 `_fired` 回调 `call_soon_threadsafe` 排进循环, 然后 `_fired.wait
    (_threshold)` — 收到回执 = 循环健康, 记 lag; 超时未收到 = 停摆, 触发 `_dump_stall`。
    """

    def __init__(
        self,
        loop,
        *,
        interval: Optional[float] = None,
        threshold: Optional[float] = None,
        cooldown: Optional[float] = None,
        dump_dir: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        self._loop = loop
        self._interval = (
            _DEFAULT_INTERVAL_S if interval is None
            else (interval if interval > 0 else _DEFAULT_INTERVAL_S)
        )
        self._threshold = (
            _DEFAULT_THRESHOLD_S if threshold is None
            else (threshold if threshold > 0 else _DEFAULT_THRESHOLD_S)
        )
        self._cooldown = (
            _DEFAULT_COOLDOWN_S if cooldown is None
            else (cooldown if cooldown > 0 else _DEFAULT_COOLDOWN_S)
        )
        self._dump_dir = dump_dir  # None → 运行时落 _default_dump_dir()
        self._enabled = watchdog_enabled() if enabled is None else bool(enabled)

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._dump_lock = threading.Lock()
        self._last_dump_mono = 0.0
        self._last_lag_s = 0.0
        self._stall_count = 0
        # 记录每次停摆快照路径, 供测试/排障读。
        self._dump_paths: list = []

    # ── 对外属性 ──

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def last_lag_s(self) -> float:
        return self._last_lag_s

    @property
    def stall_count(self) -> int:
        return self._stall_count

    @property
    def dump_paths(self) -> list:
        return list(self._dump_paths)

    # ── 生命周期 ──

    def start(self) -> None:
        if not self._enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="tui-loop-watchdog", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    # ── 内部实现 ──

    def _run(self) -> None:
        # 首个探针立即发 (不等一个 interval), 让停摆在起跑后就可见。
        while not self._stop.is_set():
            self._probe_once()
            self._stop.wait(self._interval)

    def _probe_once(self) -> bool:
        """发一次活性探针。返回 True=循环健康(按时执行), False=停摆。

        只依赖 `self._loop` / `self._threshold`, 无其它状态 → 可用 fake loop 单测。
        """
        loop = self._loop
        if loop is None:
            return True
        try:
            closed = loop.is_closed()
        except Exception:
            closed = True
        if closed:
            # 循环已关 (会话正常收尾), 不判停摆, 静默。
            return True

        fired = threading.Event()
        fired_ts: list = []
        sched = time.monotonic()

        def _probe() -> None:
            # 回调体零业务: 只 set + 记时刻。绝不查库/subprocess/读盘。
            fired_ts.append(time.monotonic())
            fired.set()

        try:
            loop.call_soon_threadsafe(_probe)
        except RuntimeError:
            # 循环已销毁等 → 不判停摆 (正常退出路径), 静默。
            return True

        if fired.wait(self._threshold):
            # 健康: 记录实测 lag (调度→执行), 供排障/统计。
            self._last_lag_s = (fired_ts[0] if fired_ts else sched) - sched
            return True

        # 停摆: 探针在阈值内没被执行 → 循环被某帧卡住。
        self._stall_count += 1
        self._dump_stall(sched, fired_ts)
        return False

    def _dump_stall(self, sched: float, fired_ts: list) -> None:
        """落一份停摆诊断快照 (看门狗线程内, 非事件循环线程)。

        冷却窗口内只落一份, 避免长停摆时每 interval 刷屏。
        """
        now = time.monotonic()
        with self._dump_lock:
            if now - self._last_dump_mono < self._cooldown:
                return
            self._last_dump_mono = now

        waited = now - sched
        path = self._write_snapshot(waited, fired_ts)
        if path:
            self._dump_paths.append(path)

    def _write_snapshot(self, waited: float, fired_ts: list) -> Optional[str]:
        base_dir = self._dump_dir or _default_dump_dir()
        ts = time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(base_dir, f"tui_stall_{ts}.log")
        try:
            os.makedirs(base_dir, exist_ok=True)
        except Exception:
            path = ""
            return None

        lines = []
        lines.append("TUI 事件循环停摆快照  " + time.strftime("%Y-%m-%d %H:%M:%S"))
        lines.append(
            f"探针 {waited:.2f}s 未回收 (阈值 {self._threshold:.1f}s) "
            f"→ 事件循环被某帧卡住 ≥ {self._threshold:.1f}s"
        )
        lines.append(f"loop: {self._loop!r}")
        lines.append("")
        lines.append("──── asyncio tasks (全貌, 谁卡住看这里) ────")
        try:
            tasks = asyncio.all_tasks(loop=self._loop)
            for t in tasks:
                coro = t.get_coro()
                frame = getattr(coro, "cr_frame", None)
                state = getattr(t, "_state", "?")
                name = getattr(t, "get_name", lambda: "")()
                lines.append(f"  task {name!r} state={state}")
                if frame is not None:
                    for fr_line in traceback.format_stack(frame):
                        lines.append("    " + fr_line.rstrip())
        except Exception as e:  # 快照尽力而为, 不抛
            lines.append(f"  (task 枚举失败: {e})")
        lines.append("")
        lines.append("──── 线程栈 (谁在占着 GIL / 卡住, 看这里) ────")
        frames = sys._current_frames()  # type: ignore[attr-defined]
        for tid, frame in frames.items():
            tname = "main"
            for th in threading.enumerate():
                if th.ident == tid:
                    tname = th.name
                    break
            lines.append(f"  thread {tname} (id={tid})")
            for fr_line in traceback.format_stack(frame):
                lines.append("    " + fr_line.rstrip())

        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception:
            return None
        return path
