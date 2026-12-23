"""回归守卫: 外层循环跨会话续接 (loop_continuation)。

基于 JSONL 账本 (conversation_ledger) 的 kind="outer_loop" 条目，支持 -c/--continue
跨会话续接。账本根指向 tmp_path，绝不碰 ~/.xiaolei/。

覆盖:
  1. save_loop_state 写入 kind="outer_loop" 条目；
  2. load_loop_state 返回正确状态（取最新 ts）;
  3. list_loops 列出用户全部循环（含 loop_id/session_id/iteration/exit_reason/done）；
  4. resume_loop 跨会话续接（不同 session_id，同 user_id）；
  5. 会话隔离（不同用户不串门）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.memory import conversation_ledger as cl
from core.memory import loop_continuation as lc


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    """把账本根指到 tmp_path，供 save/load/list/resume 使用。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _save(loop_id, user_id, session_id, **kw):
    state = {"iteration": 1, "tasks": [], "conditions": [], "exit_reason": "",
             "done": False, "max_iterations": 5}
    state.update(kw)
    lc.save_loop_state(loop_id, user_id, session_id, state)
    return state


def test_save_loop_state_writes_outer_loop_entry(ledger_env):
    """save_loop_state 必须落 kind="outer_loop" 条目，meta 带齐字段。"""
    state = _save("loop-A", "user-1", "sess-1",
                  iteration=3, tasks=["t1", "t2"], conditions=["c1"],
                  exit_reason="idle_round_limit", done=False, max_iterations=10)
    entries = cl.session_entries("sess-1", "user-1")
    hits = [e for e in entries if e.get("kind") == "outer_loop"]
    assert len(hits) == 1
    e = hits[0]
    assert e["session_id"] == "sess-1"
    assert e["role"] == "system"
    meta = e["meta"]
    assert meta["loop_id"] == "loop-A"
    assert meta["iteration"] == 3
    assert meta["tasks"] == ["t1", "t2"]
    assert meta["conditions"] == ["c1"]
    assert meta["exit_reason"] == "idle_round_limit"
    assert meta["done"] is False
    assert meta["max_iterations"] == 10
    # content 是人类可读摘要，含 loop_id
    assert "loop-A" in e["content"]


def test_load_loop_state_returns_latest_state(ledger_env):
    """load_loop_state 按 loop_id 取 ts 最新的一条，还原 iteration/done 等字段。"""
    _save("loop-B", "user-1", "sess-1", iteration=1, done=False, exit_reason="")
    _save("loop-B", "user-1", "sess-2", iteration=7, done=True, exit_reason="deliverable_complete")
    st = lc.load_loop_state("loop-B", "user-1")
    assert st is not None
    assert st["loop_id"] == "loop-B"
    assert st["iteration"] == 7
    assert st["done"] is True
    assert st["exit_reason"] == "deliverable_complete"
    # 旧会话 session_id 不泄进最新状态（保留写入该条目的 sess-2）
    assert st["session_id"] == "sess-2"
    # 不存在的 loop_id 返回 None
    assert lc.load_loop_state("loop-nope", "user-1") is None


def test_list_loops_lists_user_loops(ledger_env):
    """list_loops 列出用户全部循环，每个 loop_id 保留最新状态，按 saved_at 降序。"""
    _save("loop-1", "user-1", "sess-1", iteration=2, done=False)
    _save("loop-2", "user-1", "sess-1", iteration=5, done=True)
    _save("loop-1", "user-1", "sess-3", iteration=9, done=True)
    loops = lc.list_loops("user-1")
    ids = [lp["loop_id"] for lp in loops]
    assert ids == ["loop-1", "loop-2"]  # loop-1 更新，排前面
    lp1 = loops[0]
    assert lp1["loop_id"] == "loop-1"
    assert lp1["iteration"] == 9
    assert lp1["done"] is True
    for lp in loops:
        assert set(["loop_id", "session_id", "iteration", "exit_reason", "done"]) <= set(lp.keys())


def test_resume_loop_cross_session(ledger_env):
    """resume_loop 跨会话续接：旧 sess-1 状态接到新 sess-9，保留迭代与待办。"""
    _save("loop-C", "user-1", "sess-1", iteration=4, tasks=["写报告"],
          conditions=["有数据"], exit_reason="round_limit", done=False, max_iterations=10)
    params = lc.resume_loop("loop-C", "user-1", "sess-9")
    assert params is not None
    assert params["resumed"] is True
    assert params["session_id"] == "sess-9"        # 新会话
    assert params["resumed_from_session"] == "sess-1"  # 旧会话
    assert params["iteration"] == 4
    assert params["tasks"] == ["写报告"]
    assert params["conditions"] == ["有数据"]
    assert params["done"] is False
    assert params["max_iterations"] == 10
    # 续接不可用时返回 None
    assert lc.resume_loop("loop-missing", "user-1", "sess-9") is None


def test_loops_isolated_between_users(ledger_env):
    """不同用户的外层循环互不串门。"""
    _save("loop-X", "user-alice", "sess-a", iteration=1, done=False)
    _save("loop-Y", "user-bob", "sess-b", iteration=2, done=True)
    alice = lc.list_loops("user-alice")
    bob = lc.list_loops("user-bob")
    assert [lp["loop_id"] for lp in alice] == ["loop-X"]
    assert [lp["loop_id"] for lp in bob] == ["loop-Y"]
    assert lc.load_loop_state("loop-X", "user-bob") is None
    assert lc.load_loop_state("loop-Y", "user-alice") is None
