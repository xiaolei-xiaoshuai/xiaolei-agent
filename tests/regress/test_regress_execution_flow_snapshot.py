"""回归守卫: 执行流程快照（kind="execution_flow"）持久化到 JSONL。

根因: C11 /switch 切换会话后需要渲染完整执行流程页面，不能从碎片工具条目重组。
修法:
  1. react_core.py 任务完成时调用 _append_execution_flow_snapshot，写入
     kind="execution_flow" 账本条目（meta 带 task_name/thinking/session_status/
     saved_result/memory_inject/work_memory/react_mode/tasks）。
  2. session_handler.py C11 渲染路径检测 kind="execution_flow"，直接按结构化
     字段渲染完整页面；历史数据无 execution_flow 时回落原来的碎片重组渲染。

方案 B（2026-11-20 用户确认）：不存时间戳，只存结构化汇总数据。
"""

from types import SimpleNamespace

import pytest

import core.memory.conversation_ledger as cl
import core.multi_agent_v2.agents.react_core as rc


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _make_ctx(**overrides):
    base = dict(
        user_id="u1",
        _session_id="s1",
        session_id="s1",
        tool_results=[],
        react_depth=1,
        saved_result="",
        work_memory="",
        react_mode="纯 ReAct 模式（无 plan）",
        final_answer="",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_snapshot_writes_execution_flow_entry(env):
    """_append_execution_flow_snapshot 写入 kind="execution_flow" 条目到账本。"""
    ctx = _make_ctx(final_answer="任务已完成，结果是 2")
    rc._append_execution_flow_snapshot(ctx, "1+1 计算任务", "completed_with_answer")

    entries = cl.session_entries("s1", "u1")
    assert len(entries) == 1
    e = entries[0]
    assert e["kind"] == "execution_flow"
    assert e["role"] == "system"
    assert e["task"] == "1+1 计算任务"
    assert e["content"] == "任务已完成，结果是 2"
    assert e["full"] is True


def test_snapshot_meta_has_expected_fields(env):
    """快照条目 meta 包含 task_name/thinking/session_status 等字段。"""
    ctx = _make_ctx(
        tool_results=[
            {"task": "1+1计算", "ts": "11-19 17:57", "tool": "execute_python",
             "input": "1 + 1", "output": "2", "result": "2", "success": True},
        ],
        react_depth=3,
        saved_result="/tmp/result.txt",
        work_memory="无已有成果",
        final_answer="结果是 2",
    )
    rc._append_execution_flow_snapshot(ctx, "测试任务", "completed_with_answer")

    entries = cl.session_entries("s1", "u1")
    e = entries[0]
    meta = e["meta"]
    assert meta["task_name"] == "测试任务"
    assert meta["session_status"] == "completed_with_answer"
    assert meta["saved_result"] == "/tmp/result.txt"
    assert meta["work_memory"] == "无已有成果"
    assert meta["react_mode"] == "纯 ReAct 模式（无 plan）"
    assert meta["thinking"]["round"] == 3
    assert meta["thinking"]["max_round"] == 10
    assert len(meta["tasks"]) == 1
    assert meta["tasks"][0]["name"] == "1+1计算"
    assert meta["tasks"][0]["status"] == "success"
    assert meta["tasks"][0]["tool"] == "execute_python"


def test_snapshot_tool_results_status_mapping(env):
    """tool_results 的 success 字段映射为 status。"""
    ctx = _make_ctx(
        tool_results=[
            {"task": "成功任务", "success": True},
            {"task": "失败任务", "success": False},
            {"task": "未知任务"},
        ],
        final_answer="工具结果状态映射测试",
    )
    rc._append_execution_flow_snapshot(ctx, "测试任务", "completed_with_answer")

    entries = cl.session_entries("s1", "u1")
    meta = entries[0]["meta"]
    statuses = [t["status"] for t in meta["tasks"]]
    assert statuses == ["success", "failed", "unknown"]


def test_snapshot_session_isolation(env):
    """snapshot 条目只返回对应 session_id 的数据，不同会话不串门。"""
    ctx1 = _make_ctx(_session_id="s1", session_id="s1", user_id="u1",
                     final_answer="会话1答案")
    ctx2 = _make_ctx(_session_id="s2", session_id="s2", user_id="u1",
                     final_answer="会话2答案")
    rc._append_execution_flow_snapshot(ctx1, "任务1", "completed_with_answer")
    rc._append_execution_flow_snapshot(ctx2, "任务2", "completed_with_answer")

    s1_entries = cl.session_entries("s1", "u1")
    s2_entries = cl.session_entries("s2", "u1")
    assert len(s1_entries) == 1
    assert len(s2_entries) == 1
    assert s1_entries[0]["meta"]["task_name"] == "任务1"
    assert s1_entries[0]["content"] == "会话1答案"
    assert s2_entries[0]["meta"]["task_name"] == "任务2"
    assert s2_entries[0]["content"] == "会话2答案"


def test_snapshot_different_users_isolated(env):
    """不同 user_id 的 snapshot 条目相互隔离。"""
    ctx_a = _make_ctx(user_id="user_a", _session_id="s1", session_id="s1",
                      final_answer="A 的答案")
    ctx_b = _make_ctx(user_id="user_b", _session_id="s1", session_id="s1",
                      final_answer="B 的答案")
    rc._append_execution_flow_snapshot(ctx_a, "任务A", "completed_with_answer")
    rc._append_execution_flow_snapshot(ctx_b, "任务B", "completed_with_answer")

    assert len(cl.session_entries("s1", "user_a")) == 1
    assert cl.session_entries("s1", "user_a")[0]["content"] == "A 的答案"
    assert len(cl.session_entries("s1", "user_b")) == 1
    assert cl.session_entries("s1", "user_b")[0]["content"] == "B 的答案"


def test_snapshot_empty_tool_results(env):
    """tool_results 为空时，tasks 为空列表，不报错。"""
    ctx = _make_ctx(tool_results=[], final_answer="无工具调用的任务")
    rc._append_execution_flow_snapshot(ctx, "纯对话任务", "no_progress_8_rounds")

    entries = cl.session_entries("s1", "u1")
    assert len(entries) == 1
    assert entries[0]["meta"]["tasks"] == []
    assert entries[0]["meta"]["session_status"] == "no_progress_8_rounds"


def test_snapshot_memory_inject_defaults(env):
    """context_compactor 不可用时，memory_inject 使用默认全零值。"""
    ctx = _make_ctx(final_answer="测试")
    rc._append_execution_flow_snapshot(ctx, "测试任务", "completed_with_answer")

    entries = cl.session_entries("s1", "u1")
    mi = entries[0]["meta"]["memory_inject"]
    assert mi == {"total_chars": 0, "short_term": 0, "profile": 0,
                  "agent_notes": 0, "vector": 0}


def test_snapshot_thinking_defaults(env):
    """spinner 不可用时，thinking 使用默认全零值。"""
    ctx = _make_ctx(final_answer="测试", react_depth=5)
    rc._append_execution_flow_snapshot(ctx, "测试任务", "completed_with_answer")

    entries = cl.session_entries("s1", "u1")
    th = entries[0]["meta"]["thinking"]
    assert th["think_s"] == 0
    assert th["tools"] == 0
    assert th["success"] == 0
    assert th["failed"] == 0
    assert th["subagent"] == 0
    assert th["round"] == 5
    assert th["max_round"] == 10
