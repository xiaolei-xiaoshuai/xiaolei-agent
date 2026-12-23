"""回归守卫 — TUI 底栏 todo 进度段 (2026-11-15)。

场景 (用户诉求):
    底栏数据行 (与 Model / Ctx / 分支 / 改动数 同一层) 增加 todo 进度段：
    读取 ctx.active_todos，统计 X/Y 已完成；无 todos 时不显示该段（免噪声）。

守卫 (4 例):
  1. 有 todos → 底栏渲染包含 `X/Y 已完成`。
  2. 无 todos (0/0) → 不显示该段。
  3. 有 todos → 完成数/总数与 active_todos 口径一致。
  4. ctx 为 None / 无 active_todos → 采集不抛，快照为 (0, 0)。

红线: 渲染/采集路径只读快照，绝不跑 subprocess 或读磁盘。
"""
import sys
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _line_text(segs):
    return "".join(t for _, t in segs)


# ── 假 cli ─────────────────────────────────────────────────────────────────


class _FakeCli:
    class _Parser:
        think_mode = False
        debug_mode = False

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None
    subagent_focus = None
    view_focus = None


# ── 1/3. 底栏渲染口径 ──────────────────────────────────────────────────────


def test_todo_progress_shows_x_y_when_todos_exist():
    """有 todos → 底栏数据行包含 `X/Y 已完成` 段。"""
    from cli.tui_chrome import ChromeInfo, status_lines

    info = ChromeInfo(model="agnes", ctx="1.2k", todos_done=3, todos_total=5)
    line1 = _line_text(status_lines(160, info)[0])
    assert "3/5 已完成" in line1, f"未渲染 todo 进度段: {line1!r}"


def test_todo_progress_hidden_when_no_todos():
    """无 todos (todos_total == 0) → 不显示该段，避免底栏噪声。"""
    from cli.tui_chrome import ChromeInfo, status_lines

    info = ChromeInfo(model="agnes", ctx="1.2k")
    line1 = _line_text(status_lines(160, info)[0])
    assert "已完成" not in line1, f"无 todos 时不得出现进度段: {line1!r}"


def test_todo_progress_counts_correct():
    """完成数 / 总数与 active_todos 口径一致。"""
    from cli.tui_chrome import ChromeInfo, status_lines

    line1 = _line_text(status_lines(160, ChromeInfo(todos_done=0, todos_total=4))[0])
    assert "0/4 已完成" in line1, line1

    line1 = _line_text(status_lines(160, ChromeInfo(todos_done=4, todos_total=4))[0])
    assert "4/4 已完成" in line1, line1


# ── 4. 采集侧读 ctx + 无 ctx 时不崩溃 ──────────────────────────────────────


def _make_ctx(todos):
    """构造一个最小化的 RunContext 等价物 (只需 active_todos 属性)。"""
    return types.SimpleNamespace(active_todos=todos)


def test_collector_todos_reads_ctx_and_safe_when_none(monkeypatch):
    """采集线程把 ctx.active_todos 统计进快照；无 ctx 时 (0, 0) 且不抛。"""
    from core.multi_agent_v2.agents.react_core import _ACTIVE_RUN_CTX
    from cli.tui_chrome import ChromeCollector

    # 正向: 有 3 个 todo, 2 个 completed → (2, 3)
    ctx = _make_ctx([
        {"content": "读 a.py", "status": "completed"},
        {"content": "改 b.py", "status": "in_progress"},
        {"content": "写 c.py", "status": "completed"},
    ])
    token = _ACTIVE_RUN_CTX.set(ctx)
    try:
        c = ChromeCollector(_FakeCli())
        c.refresh(slow=True)
        snap = c.snapshot()
        assert (snap.todos_done, snap.todos_total) == (2, 3), snap
    finally:
        _ACTIVE_RUN_CTX.reset(token)

    # 反向: ctx 为 None (默认) / 无 active_todos → 不抛，快照 (0, 0)
    c2 = ChromeCollector(_FakeCli())
    c2.refresh(slow=True)
    snap2 = c2.snapshot()
    assert (snap2.todos_done, snap2.todos_total) == (0, 0), snap2
