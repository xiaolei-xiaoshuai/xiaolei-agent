"""等待动画 — Codex 风格 "Working (3.2s · esc to interrupt)"

O1 下沉自 cli/animated_spinner.py (纯 sys.stdout, 不依赖 Rich/cli)。
引擎侧 (react_core) 与 CLI 侧共用同一实现, 行为不变。

2026-10-30 补: 全屏 TUI (stdout 已被 cli.tui_bridge 接管) 下**不画** `\\r` 帧 ——
帧落点不可靠 (用户现场: 糊在输入行上, 把 `> ` 顶掉), 且与底栏状态行重复。
活动状态改由 `activity()` 暴露, 底栏采集线程读它显示 `⏳ Thinking 35.5s`。
"""

import asyncio
import os
import sys
import threading
import time

# 8 帧旋转器，纯 Unicode，不依赖 Rich
_SPIN_FRAMES = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧"]

# 活跃 spinner 计数 (2026-10-28 StreamView 依赖: 主日志另起 \r 帧律, 它们与
# 活动线的原地重写互斥 — 计数 >0 时 StreamView 停写屏, 零撕裂; 纯 stdlib)
_ACTIVE_COUNT = 0

# 前台 spinner 的活动快照 (2026-10-30, 只读内存)。
# 全屏 TUI 下 spinner **不再往 stdout 画 `\r` 帧** —— 那一行
# `  ⠿ Thinking…  35.5s  ·  esc to interrupt` 在 TUI 里落点不可靠 (用户现场:
# 它出现在输入框那一行, 把 `> ` 顶掉), 而且和底栏状态行本来就是重复信息。
# 改为: 帧写屏跳过, 状态由 cli/tui_chrome 的采集线程读这里显示。
_ACTIVITY: list = []            # [[message, start_ts], ...] 最后一个 = 最前台
_ACTIVITY_LOCK = threading.Lock()


def active_count() -> int:
    """当前在转的 spinner 个数 (0 = 无 \r 帧律, 其他写入方可安全落行)。"""
    return _ACTIVE_COUNT


def activity():
    """当前在转的 spinner → `(message, elapsed_secs)`; 没有 → `None`。

    只读内存 + 一次 `time.time()`，渲染/采集线程都能直接调 (红线: 不读盘、
    不跑子进程)。给底栏状态行用: `▶▶ think · ⏳ Thinking 4.2s · 工具3次…`。
    """
    with _ACTIVITY_LOCK:
        if not _ACTIVITY:
            return None
        entry = _ACTIVITY[-1]
        msg = entry[0]
        start = entry[1]
    return msg, max(0.0, time.time() - start)


def _tui_session_active() -> bool:
    """全屏 TUI 会话是不是正在跑 (与"手里这个流是谁"无关的兜底判据)。

    2026-10-30 用户现场「一派子代理, Thinking 又跑进输入行」的**第二道防线**:
    那次是 `spawn._pop_stdout` 把 `sys.stdout` 恢复成了 import 期的裸终端
    (TUI 桥被卸掉), 于是 `_quiet_stream` 看到"没有标记的普通流"就照画 —— 帧
    直写终端当前光标行, 正好是输入行。现已修根因 (spawn 恢复基流), 这里再按
    "TUI 会话在跑"直接封口: 不管哪个组件把 stdout 换成了什么, 都不许 `\r` 帧。

    同样走 `sys.modules` 鸭子类型, 不 import cli/ (core 不许反向依赖)。
    """
    mod = sys.modules.get("cli.tui_bridge")
    if mod is None:
        return False
    try:
        return bool(mod.is_active())
    except Exception:
        return False


def _quiet_stream(out) -> bool:
    """这个 stdout 是不是全屏 TUI 的输出桥 → 是则别画原始 `\r` 帧。

    鸭子类型 (`tui_bridge = True`) 而不是 import cli —— core/ 不许反向依赖
    cli/ (守卫 `tests/regress/test_regress_o1_o2_layering.py`)。

    `XIAOLEI_SPINNER=0` 全局关掉动画 (任何终端都不画帧), 底栏仍显示状态。
    """
    try:
        if os.environ.get("XIAOLEI_SPINNER", "").strip() == "0":
            return True
    except Exception:
        pass
    if getattr(out, "tui_bridge", False):
        return True
    return _tui_session_active()


def shimmer_spinner(message: str, color: str = None, fps: float = 8):
    """Codex 风格等待动画 — 单行旋转器 + 计时器

    格式: ⠋ Working  3.2s  ·  esc to interrupt

    用法:
        async with shimmer_spinner("Thinking…"):
            result = await llm_call()

    color 参数保留仅为 API 兼容 (raw stdout 路径不使用富文本色)。
    """
    import sys as _sys
    import time as _time

    class _Shimmer:
        def __init__(self):
            self._running = True
            self._message = message
            self._start = _time.time()
            self._idx = 0
            self._entry = None          # [message, start_ts] — 活动快照 (见 activity())

        async def _spin(self):
            while self._running:
                # 每帧重取 sys.stdout: TUI 输出桥可能在运行中途装上/卸下,
                # 抓着旧的 out 会往已经不该写的流上画 (曾把帧画进输入行)。
                out = _sys.stdout
                if not _quiet_stream(out):
                    frame = _SPIN_FRAMES[self._idx % len(_SPIN_FRAMES)]
                    elapsed = _time.time() - self._start
                    # raw sys.stdout.write 绕开 Rich 对 ANSI 的重组
                    out.write(
                        f"\r\033[2m  {frame} {self._message}  {elapsed:.1f}s  ·  esc to interrupt\033[0m"
                    )
                    out.flush()
                self._idx += 1
                await asyncio.sleep(1.0 / fps)
            # 清除动画行 (TUI 模式下本来就没画过, 别写)
            out = _sys.stdout
            if not _quiet_stream(out):
                out.write("\r" + " " * 80 + "\r")
                out.flush()

        async def __aenter__(self):
            global _ACTIVE_COUNT
            _ACTIVE_COUNT += 1
            self._entry = [self._message, self._start]
            with _ACTIVITY_LOCK:
                _ACTIVITY.append(self._entry)
            self._spin_task = asyncio.create_task(self._spin())
            return self

        async def __aexit__(self, *args):
            self._running = False
            self._spin_task.cancel()
            try:
                await self._spin_task
            except asyncio.CancelledError:
                pass
            global _ACTIVE_COUNT
            _ACTIVE_COUNT = max(0, _ACTIVE_COUNT - 1)
            if self._entry is not None:
                with _ACTIVITY_LOCK:
                    # 按**身份**摘除 (同一文案 + 同一时间戳的两个 spinner 值相等,
                    # 用 list.remove 会摘错别人的条目)
                    for i in range(len(_ACTIVITY) - 1, -1, -1):
                        if _ACTIVITY[i] is self._entry:
                            del _ACTIVITY[i]
                            break
                self._entry = None

        async def update(self, new_message: str):
            self._message = new_message
            if self._entry is not None:      # 状态栏跟着换文案 (不重启计时)
                self._entry[0] = new_message

    return _Shimmer()
