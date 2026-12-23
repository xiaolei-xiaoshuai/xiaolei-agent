"""回归守卫 — 续接确认拍 (2026-10-07)

根因: 续接静默执行无确认拍 — /continue 与 argv -c/--continue 不问用户就直接
续上次任务, 用户没有拍板机会 (2026-10-07 根因, 需在 helper docstring 同步记录)。

修复位置:
  - cli/handlers/session_handler.py: _is_interactive() + async confirm_continuation()
    + handle_continue 变 async, TTY 才弹 y/n 确认拍
  - cli/cli.py: argv -c 交互路径在 _exec_argv 内确认后才挂 <任务接续> 块
    (非 TTY 走旧静默路径, 逐字节不变)

契约 (硬性):
  1. confirm_continuation: 非双 TTY → None 且绝不触达 pt_confirm;
     TTY → 透传 pt_confirm 结果 True/False/None(取消)
  2. handle_continue 非 TTY: 只打旧行信息, 不弹确认、不调 smart_request、
     不打取消行 — 字节级保持旧行为
  3. handle_continue TTY + y → 恰好一次 handle_smart_request("继续上次未完成任务")
  4. handle_continue TTY + n/取消 → 不调 smart_request, 打印 ◇ 已取消续接
  5. 非 TTY argv -c (管道/CI 子进程): 打印"没有可续接的未完成任务" + exit 0, 无确认提示
"""
import asyncio
import inspect
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cli.handlers import session_handler
from cli.handlers.session_handler import SessionHandler

REPO = Path(__file__).resolve().parents[2]

_FAKE_HIT = {
    "exit_reason": "middleware_kill",
    "session_id": "abc12345",
    "task_title": "把报告写完",
    "continuation_context": "<任务接续>快照内容</任务接续>",
}


# ── 0. 形状: async seam ─────────────────────────────────────────────────────

def test_handle_continue_is_coroutine():
    """handle_continue 必须是 async — dispatcher (enhanced_cli handler_map) 靠
    asyncio.iscoroutine 自动 await, 返回 coroutine 不会再被同步调用方直接执行。"""
    assert inspect.iscoroutinefunction(SessionHandler.handle_continue), \
        "handle_continue 需为 async (确认拍要 await pt_confirm)"


def test_confirm_continuation_exported_async():
    """confirm_continuation helper 导出且为 async (cli/cli.py argv 路径也 await 它)。"""
    assert inspect.iscoroutinefunction(session_handler.confirm_continuation), \
        "session_handler.confirm_continuation 缺失或非 async"
    assert callable(session_handler._is_interactive)


# ── 1. helper: isatty 门 + pt_confirm 透传 ──────────────────────────────────

class _TTYStub:
    """替身 stdin/stdout — 只实现 isatty/write/flush, 避免依赖 pytest 捕获对象形状。"""

    def __init__(self, tty: bool):
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty

    def write(self, *a, **k):
        return 0

    def flush(self):
        pass


@pytest.mark.parametrize("in_tty,out_tty", [
    (True, True),
    (True, False),
    (False, True),
    (False, False),
])
def test_is_interactive_requires_both_tty(monkeypatch, in_tty, out_tty):
    monkeypatch.setattr(sys, "stdin", _TTYStub(in_tty))
    monkeypatch.setattr(sys, "stdout", _TTYStub(out_tty))
    assert session_handler._is_interactive() is (in_tty and out_tty)


@pytest.mark.parametrize("in_tty,out_tty", [
    (False, True),
    (True, False),
    (False, False),
])
def test_confirm_non_tty_returns_none_without_pt_confirm(monkeypatch, in_tty, out_tty):
    """非双 TTY: 返回 None 且绝不触达 pt_confirm (调用方回落旧静默行为)。"""
    monkeypatch.setattr(sys, "stdin", _TTYStub(in_tty))
    monkeypatch.setattr(sys, "stdout", _TTYStub(out_tty))
    pt_calls = []

    async def _pt(*a, **k):
        pt_calls.append(a)
        return True

    monkeypatch.setattr("cli.pt_app.pt_confirm", _pt)
    out = asyncio.run(session_handler.confirm_continuation("续接?", default=True))
    assert out is None
    assert pt_calls == [], "非 TTY 不得触达 pt_confirm"


@pytest.mark.parametrize("answer", [True, False, None])
def test_confirm_tty_passes_through_pt_confirm(monkeypatch, answer):
    """双 TTY: 透传 pt_confirm 的 True/False/None(取消)。"""
    monkeypatch.setattr(sys, "stdin", _TTYStub(True))
    monkeypatch.setattr(sys, "stdout", _TTYStub(True))
    seen = {}

    async def _pt(message, *, default=None):
        seen["message"] = message
        seen["default"] = default
        return answer

    monkeypatch.setattr("cli.pt_app.pt_confirm", _pt)
    out = asyncio.run(session_handler.confirm_continuation("是否现在续接上次未完成任务？", default=True))
    assert out is answer
    assert seen["default"] is True


# ── 2. handle_continue: 确认拍分流 ─────────────────────────────────────────

def _stub_cli():
    calls = []
    cli = SimpleNamespace(
        session_id="test123",
        chat_history=[],
        chat_handler=SimpleNamespace(handle_smart_request=None),
    )

    async def _smart(request):
        calls.append(request)

    cli.chat_handler.handle_smart_request = _smart
    return cli, calls


def _patch_hit(monkeypatch, hit):
    monkeypatch.setattr(
        "core.memory.task_continuation.find_last_unfinished",
        lambda: dict(hit) if hit else None,
    )


def _patch_pt(monkeypatch, answer, log):
    async def _pt(*a, **k):
        log.append(a)
        return answer

    monkeypatch.setattr("cli.pt_app.pt_confirm", _pt)


async def test_handle_continue_tty_yes_attaches(monkeypatch, capsys):
    """TTY + y: 恰好一次 handle_smart_request('继续上次未完成任务'), 打出信息行。"""
    cli, calls = _stub_cli()
    h = SessionHandler(cli)
    monkeypatch.setattr(session_handler, "_is_interactive", lambda: True)
    _patch_hit(monkeypatch, _FAKE_HIT)
    pt_log = []
    _patch_pt(monkeypatch, True, pt_log)

    await h.handle_continue(None)

    assert calls == ["继续上次未完成任务"], f"y 拍板应续接一次, 实际 {calls}"
    assert len(pt_log) == 1, "TTY 必须弹一次确认拍"
    out = capsys.readouterr().out
    assert "上次未完成" in out


@pytest.mark.parametrize("answer", [False, None])
async def test_handle_continue_tty_cancel_skips(monkeypatch, capsys, answer):
    """TTY + n/取消: 不调 smart_request, 打印 ◇ 已取消续接。"""
    cli, calls = _stub_cli()
    h = SessionHandler(cli)
    monkeypatch.setattr(session_handler, "_is_interactive", lambda: True)
    _patch_hit(monkeypatch, _FAKE_HIT)
    pt_log = []
    _patch_pt(monkeypatch, answer, pt_log)

    await h.handle_continue(None)

    assert calls == [], "取消不得续接"
    assert len(pt_log) == 1
    out = capsys.readouterr().out
    assert "已取消续接" in out


async def test_handle_continue_non_tty_keeps_old_behavior(monkeypatch, capsys):
    """非 TTY: 不弹确认、不调 smart_request、不打取消行 — 旧信息行字节级保持。"""
    cli, calls = _stub_cli()
    h = SessionHandler(cli)
    monkeypatch.setattr(session_handler, "_is_interactive", lambda: False)
    _patch_hit(monkeypatch, _FAKE_HIT)
    pt_log = []
    _patch_pt(monkeypatch, True, pt_log)  # 若被触达则 pt_log 非空 → 断言失败

    await h.handle_continue(None)

    assert pt_log == [], "非 TTY 不得弹确认拍"
    assert calls == [], "非 TTY 不得自动续接"
    out = capsys.readouterr().out
    assert "上次未完成" in out, "非 TTY 必须保留旧行信息"
    assert "已取消续接" not in out, "非 TTY 不得出现取消行 (旧路径无此输出)"


async def test_handle_continue_no_hit_skips_prompt(monkeypatch, capsys):
    """无未完成快照: 打旧行直接返回, 不弹确认。"""
    cli, calls = _stub_cli()
    h = SessionHandler(cli)
    monkeypatch.setattr(session_handler, "_is_interactive", lambda: True)
    _patch_hit(monkeypatch, None)
    pt_log = []
    _patch_pt(monkeypatch, True, pt_log)

    await h.handle_continue(None)

    assert pt_log == []
    assert calls == []
    out = capsys.readouterr().out
    assert "没有未完成的会话可续接" in out


# ── 3. 非 TTY argv -c 子进程冒烟 (旧行为逐字节守卫) ─────────────────────────

def _run_no_tty(args, timeout=60):
    env = dict(os.environ)  # conftest 已注入 XIAOLEI_STATE_DIR 沙盒
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(REPO),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=timeout,
    )


def test_root_cli_argv_c_non_tty_no_prompt(tmp_path):
    """`.venv/bin/python cli.py -c` 管道非 TTY: 无快照 → 打印没有可续接 + exit 0, 无确认提示。"""
    r = _run_no_tty(["cli.py", "-c"])
    out = r.stdout or ""
    assert r.returncode == 0, f"exit={r.returncode}, out={out[-800:]}"
    assert "没有可续接的未完成任务" in out, out[-800:]
    assert "是否续接" not in out and "是否现在续接" not in out, \
        "非 TTY argv -c 不得出现确认提示"


def test_cli_pkg_argv_c_non_tty_no_prompt(tmp_path):
    """`python -m cli.cli -c <任务>` 管道非 TTY: 无匹配快照 → 明说按新任务执行, 无确认提示。

    2026-10-22 迁移: 旧行为是"无快照直接 exit 0"; 现在带 task 时若没有**同一件事**
    的断点, 按新任务执行 (不能拿别的任务断点顶上, 也不该把用户给的新任务吞掉)。
    这里用 `/help` 作为新任务, 避免子进程真的跑 LLM。
    """
    r = _run_no_tty(["-m", "cli.cli", "-c", "/help"])
    out = r.stdout or ""
    assert r.returncode == 0, f"exit={r.returncode}, out={out[-800:]}"
    assert "没有与当前任务匹配的未完成断点" in out, out[-800:]
    assert "是否续接" not in out and "是否现在续接" not in out, \
        "非 TTY argv -c 不得出现确认提示"
