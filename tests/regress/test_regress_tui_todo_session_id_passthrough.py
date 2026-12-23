"""回归守卫 — TUI 底栏 todo 进度需 session_id 穿透 (2026-11-15)。

根因: cli/base.py 调用 run_unified(user_request, max_rounds=0) 不传 session_id，
导致 ctx.session_id = ""。write_todos 里 `if _sid:` 对空字符串为假，
_ACTIVE_TODOS_BY_SID 从未被写入，TUI 底栏 _todos() 回退查表永远返回 (0, 0)，
底栏始终不显示 "X/Y 已完成"。

修法: create_and_execute 增加 session_id 参数，透传给 run_unified → ctx.session_id；
cli 侧 4 处调用点传 self.cli.session_id。这样 ctx.session_id 与 ChromeCollector
的 self._sid 一致，_ACTIVE_TODOS_BY_SID 能被正确写入和读取。

守卫 (3 例):
  1. ctx.session_id 非空 → _handle_write_todos 写入 _ACTIVE_TODOS_BY_SID[str(sid)]
  2. ChromeCollector 与同 sid → _todos() 读出正确的 (done, total)
  3. ctx.session_id 为空 → 不写入 _ACTIVE_TODOS_BY_SID (避免脏键)
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402
from cli.tui_chrome import ChromeCollector  # noqa: E402


class _FakeCli:
    """最小 cli 替身，只有 session_id 属性。"""

    session_id = "sid-abc123"


def _ctx(session_id: str, todos=None):
    return SimpleNamespace(
        session_id=session_id,
        active_todos=list(todos or []),
    )


# ── 测试 1: ctx.session_id 非空 → 写入 _ACTIVE_TODOS_BY_SID ──


def test_write_todos_populates_registry_when_session_id_set():
    """ctx.session_id 非空时，write_todos 必须把 active_todos 写入注册表。"""
    tr._ACTIVE_TODOS_BY_SID.clear()
    ctx = _ctx("sid-abc123", [
        {"content": "写 app.py", "status": "completed"},
        {"content": "写 b.txt", "status": "in_progress"},
        {"content": "写 c.txt", "status": "pending"},
    ])
    ctx.tool_results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/app.py"}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }]
    asyncio.run(
        tr._handle_write_todos(
            {
                "todos": [
                    {"content": "写 app.py", "status": "completed"},
                    {"content": "写 b.txt", "status": "in_progress"},
                    {"content": "写 c.txt", "status": "pending"},
                ]
            },
            ctx,
        )
    )
    assert "sid-abc123" in tr._ACTIVE_TODOS_BY_SID, \
        f"未写入 _ACTIVE_TODOS_BY_SID: {list(tr._ACTIVE_TODOS_BY_SID.keys())}"
    assert len(tr._ACTIVE_TODOS_BY_SID["sid-abc123"]) == 3


# ── 测试 2: ChromeCollector 按同 sid 读出正确进度 ──


def test_collector_reads_todos_by_matching_sid():
    """ChromeCollector._todos() 读取 _ACTIVE_TODOS_BY_SID[self._sid] 应与写入一致。"""
    tr._ACTIVE_TODOS_BY_SID.clear()
    todos = [
        {"content": "写 a.txt", "status": "completed"},
        {"content": "写 b.txt", "status": "completed"},
        {"content": "写 c.txt", "status": "pending"},
    ]
    tr._ACTIVE_TODOS_BY_SID["sid-abc123"] = list(todos)

    c = ChromeCollector(_FakeCli())
    done, total = c._todos()
    assert (done, total) == (2, 3), f"期望 (2, 3)，实际 ({done}, {total})"


# ── 测试 3: ctx.session_id 为空 → 不写入注册表 ──


def test_write_todos_skips_registry_when_session_id_empty():
    """ctx.session_id 为空字符串时，不得向 _ACTIVE_TODOS_BY_SID 写脏键。"""
    tr._ACTIVE_TODOS_BY_SID.clear()
    ctx = _ctx("", [
        {"content": "写 a.txt", "status": "completed"},
    ])
    asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "写 a.txt", "status": "completed"}]},
            ctx,
        )
    )
    assert "" not in tr._ACTIVE_TODOS_BY_SID, \
        "空 session_id 不得写入 _ACTIVE_TODOS_BY_SID"
    assert len(tr._ACTIVE_TODOS_BY_SID) == 0
