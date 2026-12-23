"""回归守卫: C5 fleet_live fd2 静音 — logging/traceback 不再与覆盖层帧同屏交错

根因: _enter_silence 只 dup2 了 fd1 到 pipe; logging StreamHandler 默认写 fd2
(stderr), 开层期间 429 WARNING 等 logging 输出直接打到真终端, 与 alt-screen
覆盖层帧同屏交错, 画面撕花。
修法: fd2 也 dup2 到同一 pipe (catcher 线程统一排空进 _silence_buf), 关层
对称还原; 回滚矩阵完整; _finalize 兜底还原 fd1+fd2 防黑屏。

验证策略:
  ① 静态断言: _enter_silence 源码包含 os.dup2(wr, 2) 和 saved2 = os.dup(2);
    _exit_silence 对称还原 saved2; _finalize 兜底还原。
  ② pty 冒烟: 子进程开层期间向 stderr 写一行 (模拟 logging traceback),
    master 在开层窗口内 **不见** 该字节 (fd2 被静音), 关层后随回放可见。
"""
import fcntl
import inspect
import os
import pty
import re
import select as _sel
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"


# ── ① 静态断言 ──────────────────────────────────────────────────────────────────

def test_enter_silence_dup2_fd2():
    """_enter_silence 必须 dup2(wr, 2) 且保存 saved2"""
    from cli.fleet_live import FleetLiveGuard
    src = inspect.getsource(FleetLiveGuard._enter_silence)
    assert "os.dup(2)" in src, "_enter_silence 应 os.dup(2) 保存真终端 fd2"
    assert "os.dup2(wr, 2)" in src, "_enter_silence 应 os.dup2(wr, 2)"
    assert "saved2" in src, "_enter_silence 应保存 saved2"


def test_exit_silence_restore_fd2():
    """_exit_silence 必须对称还原 fd2"""
    from cli.fleet_live import FleetLiveGuard
    src = inspect.getsource(FleetLiveGuard._exit_silence)
    assert "saved2" in src, "_exit_silence 应处理 saved2"
    assert "os.dup2(saved2, 2)" in src, "_exit_silence 应 os.dup2(saved2, 2) 还原 fd2"


def test_finalize_guards_silence():
    """_finalize 应兜底调 _exit_silence 还原 fd1+fd2 (防黑屏)"""
    from cli.fleet_live import FleetLiveGuard
    src = inspect.getsource(FleetLiveGuard._finalize)
    assert "_exit_silence" in src, "_finalize 应调 _exit_silence 兜底还原"
    # 即使 _in_alt=False 也要还原
    assert "self._silence_fd is not None" in src or "self._silence_fd is not None" in src


def test_silence_fd2_initialized():
    """__init__ 应初始化 _silence_fd2 字段"""
    from cli.fleet_live import FleetLiveGuard
    g = FleetLiveGuard()
    assert g._silence_fd2 is None, "初始化时 _silence_fd2 应为 None"


# ── ② pty 冒烟: fd2 开层窗口内不可见, 关层回放可见 ─────────────────────────────

CHILD = r'''
import asyncio, os, sys, time
from cli.fleet_live import FleetLiveGuard, fleet_live_guard
from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent, EventKind, get_event_bus, MAIN_AGENT_SID,
)

g = fleet_live_guard()
assert isinstance(g, FleetLiveGuard), "guard 落 no-op: " + type(g).__name__

async def main():
    bus = get_event_bus()
    bus.publish(AgentEvent(0.0, "smoke1", "smoke1", "冒烟任务",
                           EventKind.STATE.value, {"state": "running"}))
    bus.publish(AgentEvent(0.0, MAIN_AGENT_SID, "main", "主代理",
                           "tool_end", {"tool": "web_search", "ok": True,
                                         "args_summary": "query=百度热搜",
                                         "result_summary": "3 条"}))
    async with g:
        sys.stderr.write("READY\n")
        sys.stderr.flush()
        deadline = time.time() + float(os.environ.get("FLEET_SMOKE_S", "6"))
        i = 0
        while time.time() < deadline:
            await asyncio.sleep(0.4)
            print(f"AGENT-TICK-{i}", flush=True)
            # 模拟 logging traceback 走 fd2 (静默后应落 pipe, 关层回放)
            sys.stderr.write(f"STDERR-TICK-{i}\n")
            sys.stderr.flush()
            i += 1

asyncio.run(main())
sys.stderr.write("DONE\n")
sys.stderr.flush()
'''


def _pump_until(master_fd, buf: bytes, needle: bytes, timeout_s: float) -> bytes:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r, _, _ = _sel.select([master_fd], [], [], 0.1)
        if r:
            try:
                chunk = os.read(master_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            if needle in buf:
                return buf
    return buf


@pytest.mark.skipif(os.name != "posix" or not VENV_PY.exists(),
                    reason="pty 冒烟仅 posix + 需 .venv")
def test_fd2_silenced_during_alt_screen(tmp_path):
    """开层窗口内 stderr (fd2) 写出的字节必须落静音 pipe, 不直打终端; 关层回放可见。"""
    master, slave = pty.openpty()
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_CURRENT_TEST", "FLEET_SMOKE_S")}
    env["HOME"] = str(tmp_path)
    env["COLUMNS"] = "80"
    env["LINES"] = "24"
    env["XIAOLEI_FLEET_LIVE"] = "1"
    env["XIAOLEI_FLEET_LIVE_DEBUG"] = "1"
    env["FLEET_SMOKE_S"] = "6"

    p = subprocess.Popen(
        [str(VENV_PY), "-c", CHILD],
        stdin=slave, stdout=slave, stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT), env=env,
    )
    os.close(slave)

    # 子进程 stderr 是 pipe (非 pty), READY/DONE 经 pipe 到父
    # 但开层期间子进程 fd2 被 dup2 到 pipe, 父的 p.stderr 看不到 stderr-TICK
    # 直到关层才回放 — 回放字节走 pty fd1 (master 可见)

    err = b""
    deadline = time.time() + 120
    while time.time() < deadline:
        r, _, _ = _sel.select([p.stderr.fileno()], [], [], 0.2)
        if r:
            try:
                chunk = os.read(p.stderr.fileno(), 4096)
            except OSError:
                break
            if not chunk:
                break
            err += chunk
            if b"READY" in err:
                break

    assert b"READY" in err, f"子进程未到 READY:\n{err[-500:]}"

    # 发 ← 打开覆盖层
    os.write(master, b"\x1b[D")
    buf = _pump_until(master, b"", b"\x1b[?1049h", 15)
    assert b"\x1b[?1049h" in buf, f"未见进 alt-screen:\n{buf[-500:]}"

    # 开层窗口: 排空 2s — stderr-TICK 应全部落 pipe, 主屏不可见
    open_at = buf.find(b"\x1b[?1049h")
    # 收集窗口内 master 收到的字节
    buf = _pump_until(master, buf, b"\x1b[FLEET-NEVER]", 2.0)
    os.write(master, b"q")  # 关层
    buf = _pump_until(master, buf, b"\x1b[?1049l", 10)
    assert b"\x1b[?1049l" in buf, f"未见退出 alt-screen:\n{buf[-500:]}"
    close_at = buf.find(b"\x1b[?1049l")

    win = buf[open_at:close_at]
    # 窗口内 stderr-TICK 只能经面板 dim 前缀出现 (catcher 排空 → _silence_buf → 面板渲染);
    # 裸漏 (无 dim 前缀) = fd2 未静音 → logging 直打真终端撕花, 必抓
    DIM = b"\x1b[38;5;245m"
    stderr_leak = [m.start() for m in re.finditer(rb"STDERR-TICK-\d+", win)
                   if win[m.start() - len(DIM):m.start()] != DIM]
    assert not stderr_leak, (
        f"开层窗口内 stderr-TICK 裸漏 {len(stderr_leak)} 处 (fd2 未静音, 撕花):\n"
        f"{win[max(0, stderr_leak[0]-200):stderr_leak[0]+200]}")

    # 关层后回放: stderr-TICK 应出现在 buf[close_at:]
    buf = _pump_until(master, buf, b"\x1b[FLEET-NEVER]", 6)
    replay = buf[close_at:]
    stderr_in_replay = re.findall(rb"STDERR-TICK-\d+", replay)
    assert stderr_in_replay, (
        f"关层回放中未见 stderr-TICK (fd2 字节丢失) — 回放尾部:\n{replay[-500:]}")

    # 子进程正常收尾
    err2 = b""
    deadline = time.time() + 30
    while time.time() < deadline:
        r, _, _ = _sel.select([p.stderr.fileno()], [], [], 0.2)
        if r:
            try:
                chunk = os.read(p.stderr.fileno(), 4096)
            except OSError:
                break
            if not chunk:
                break
            err2 += chunk
            if b"DONE" in err2:
                break
    assert b"DONE" in err2, f"子进程未 DONE:\n{err2[-500:]}"

    p.wait(timeout=30)
    assert p.returncode == 0, f"子进程退出码 {p.returncode}"

    try:
        os.close(master)
    except OSError:
        pass
