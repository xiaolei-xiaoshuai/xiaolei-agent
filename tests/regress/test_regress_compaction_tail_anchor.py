# tests/regress/test_regress_compaction_tail_anchor.py
"""P3-遗留3 回归守卫 — context_budget 压缩记录 tail_start 锚点落库

根因: 遗留3 未实现，压缩后无 tail_start 锚点，无法精确定位压缩边界。
修复: _persist_compaction 调用 StandardSessionDB.save_compaction 写入 compactions 表，
      记录 session_id, react_depth, summary, tail_start(压缩时 tool_results 长度), created_at。
"""
import tempfile
import json
from pathlib import Path

import pytest

from core.memory.session_db_standard import StandardSessionDB
from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
from core.multi_agent_v2.agents.middleware import RunContext


def test_compaction_save_records_tail_start(tmp_path):
    """压缩持久化记录 tail_start (tool_results 长度锚点)"""
    db_path = tmp_path / "test_compaction.db"
    db = StandardSessionDB(db_path)
    
    session_id = "test_session_tail"
    db.upsert(session_id, status="running")
    
    # 保存压缩记录
    row_id = db.save_compaction(
        session_id=session_id,
        react_depth=5,
        summary="Test compaction summary",
        tail_start=42,  # 压缩时 tool_results 长度
    )
    assert row_id is not None and row_id > 0
    
    # 读回验证
    row = db._conn.execute(
        "SELECT session_id, react_depth, summary, tail_start, created_at FROM compactions WHERE id=?",
        (row_id,)
    ).fetchone()
    assert row is not None
    assert row[0] == session_id
    assert row[1] == 5
    assert row[2] == "Test compaction summary"
    assert row[3] == 42
    assert row[4] is not None


def test_compaction_table_has_index(tmp_path):
    """compactions 表有 session_id 索引"""
    db_path = tmp_path / "test_compaction2.db"
    db = StandardSessionDB(db_path)
    
    # 验证索引存在
    idx = db._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_compactions_session'"
    ).fetchone()
    assert idx is not None, "缺少 idx_compactions_session 索引"


def test_context_budget_persist_compaction_calls_save(monkeypatch, tmp_path):
    """ContextBudgetManager._persist_compaction 调用 store.save_compaction 并传入 tail_start"""
    db_path = tmp_path / "test_budget.db"
    db = StandardSessionDB(db_path)
    session_id = "test_budget_session"
    db.upsert(session_id, status="running")
    
    budget_mgr = ContextBudgetManager(
        max_context_chars=100,  # 极小触发压缩
        safety_margin=10,
        min_prune_chars=10,
        protected_recent_turns=1,
        min_rounds_before_compact=1,
        use_llm_compaction=False,  # 避免 LLM 调用
        use_v1_compaction=False,
    )
    budget_mgr.init_session(session_id, db)
    
    # 构造 RunContext
    ctx = RunContext(
        task_description="Test task",
        session_id=session_id,
        user_id="test_user",
    )
    # 填充 tool_results 模拟 5 轮
    for i in range(5):
        ctx.tool_results.append({
            "tool": f"tool_{i}",
            "result": {"ok": True, "data": f"result_{i}"},
            "created_at": "2026-10-18T00:00:00",
        })
    ctx.react_depth = 5
    
    # 调用持久化
    budget_mgr._persist_compaction(ctx, compacted_count=3, summary="Test summary")
    
    # 验证 compactions 表有记录
    rows = db._conn.execute(
        "SELECT session_id, react_depth, summary, tail_start FROM compactions WHERE session_id=?",
        (session_id,)
    ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row[0] == session_id
    assert row[1] == 5
    assert row[2] == "Test summary"
    assert row[3] == 5  # tail_start = len(ctx.tool_results) = 5


def test_multiple_compactions_per_session(tmp_path):
    """同一 session 多次压缩，每次 tail_start 单调递增"""
    db_path = tmp_path / "test_multi.db"
    db = StandardSessionDB(db_path)
    session_id = "test_multi_session"
    db.upsert(session_id, status="running")
    
    for i, tail in enumerate([3, 7, 12]):
        db.save_compaction(session_id, react_depth=5+i, summary=f"Compaction {i}", tail_start=tail)
    
    rows = db._conn.execute(
        "SELECT tail_start FROM compactions WHERE session_id=? ORDER BY created_at",
        (session_id,)
    ).fetchall()
    assert len(rows) == 3
    tails = [r[0] for r in rows]
    assert tails == [3, 7, 12]  # 单调递增
    # 验证 react_depth 也递增
    depths = [r[0] for r in db._conn.execute(
        "SELECT react_depth FROM compactions WHERE session_id=? ORDER BY created_at",
        (session_id,)
    ).fetchall()]
    assert depths == [5, 6, 7]