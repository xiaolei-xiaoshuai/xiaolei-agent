"""回归守卫：core.multi_agent_v2.agents.loop_manager.LoopManager（外层循环）。

覆盖：
1. start_loop 返回 loop_id，状态正确；
2. add_task / add_condition 追加；
3. run_iteration 对每个 pending task 调用 run_react_fn（MagicMock 模拟）；
4. check_all_conditions 全满足返回 True（部分满足返回 False）；
5. stop_loop 设置 exit_reason="user_stopped"；
6. persist 写入 kind="outer_loop" 账本条目（mock append_entry，不落盘）。

外层循环每轮为每个 pending 任务启动一次内层 ReAct，轮末检查全部验收条件；
全部任务 done 且全部条件 satisfied 才结束，否则进入下一轮直至 max_iterations
或用户 /goal stop。
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from core.multi_agent_v2.agents.loop_manager import LoopManager


def _make_manager() -> LoopManager:
    m = LoopManager(user_id="u_test", session_id="s_test")
    m.start_loop(["任务 A", "任务 B"], ["条件 1", "条件 2"], max_iterations=5)
    return m


def test_start_loop_returns_loop_id_and_status():
    """start_loop 返回 loop_id，状态初始正确。"""
    m = _make_manager()
    assert m.loop_id is not None
    status = m.get_status()
    assert status["loop_id"] == m.loop_id
    assert status["iteration"] == 0
    assert status["max_iterations"] == 5
    assert status["done"] is False
    assert status["exit_reason"] is None
    assert [t["desc"] for t in status["tasks"]] == ["任务 A", "任务 B"]
    assert all(not t["done"] for t in status["tasks"])
    assert [c["desc"] for c in status["conditions"]] == ["条件 1", "条件 2"]
    assert all(not c["satisfied"] for c in status["conditions"])


def test_add_task_and_condition_append():
    """add_task / add_condition 向当前循环追加。"""
    m = _make_manager()
    n_tasks = len(m.tasks)
    n_conds = len(m.conditions)
    m.add_task("新增任务")
    m.add_condition("新增条件")
    assert len(m.tasks) == n_tasks + 1
    assert m.tasks[-1]["desc"] == "新增任务"
    assert m.tasks[-1]["done"] is False
    assert len(m.conditions) == n_conds + 1
    assert m.conditions[-1]["desc"] == "新增条件"
    assert m.conditions[-1]["satisfied"] is False


def test_run_iteration_calls_run_react_for_each_pending_task():
    """run_iteration 对每个 pending task 调用 run_react_fn 并标记 done/failed。"""
    m = _make_manager()
    results = {"任务 A": {"success": True}, "任务 B": {"success": False}}
    fn = MagicMock(side_effect=lambda desc: results[desc])
    out = asyncio.run(m.run_iteration(fn))
    assert fn.call_count == 2
    fn.assert_any_call("任务 A")
    fn.assert_any_call("任务 B")
    assert m.tasks[0]["done"] is True
    assert m.tasks[1]["done"] is False
    assert out["tasks_done"] == 1
    assert out["tasks_total"] == 2
    assert out["conditions_satisfied"] is False
    assert out["conditions_total"] == 2
    assert out["all_done"] is False
    assert out["exit_reason"] is None


def test_run_iteration_does_not_recall_done_tasks():
    """已 done 的任务不再重复调用 run_react_fn。"""
    m = _make_manager()
    fn = MagicMock(return_value={"success": True})
    asyncio.run(m.run_iteration(fn))
    assert fn.call_count == 2
    asyncio.run(m.run_iteration(fn))
    assert fn.call_count == 2  # 未增加：两个任务均已 done


def test_check_all_conditions_all_satisfied_true():
    """全部条件满足时 check_all_conditions 返回 True。"""
    m = _make_manager()
    assert m.check_all_conditions() is False
    for c in m.conditions:
        c["satisfied"] = True
    assert m.check_all_conditions() is True


def test_check_all_conditions_partial_false():
    """任一条件未满足时返回 False。"""
    m = _make_manager()
    m.conditions[0]["satisfied"] = True
    m.conditions[1]["satisfied"] = False
    assert m.check_all_conditions() is False


def test_check_all_conditions_empty_true():
    """条件列表为空时按空集判定返回 True。"""
    m = LoopManager(user_id="u", session_id="s")
    m.start_loop(["任务"], [], max_iterations=3)
    assert m.check_all_conditions() is True


def test_stop_loop_sets_user_stopped():
    """stop_loop 设置 exit_reason="user_stopped" 并返回它。"""
    m = _make_manager()
    reason = m.stop_loop()
    assert reason == "user_stopped"
    assert m.exit_reason == "user_stopped"
    assert m.done is True


def test_persist_writes_outer_loop_entry(monkeypatch):
    """persist 写入 kind="outer_loop" 的账本条目，不落真实生产目录。"""
    captured = {}

    def fake_append_entry(user_id, session_id, role, content, task="",
                          tool="", tool_success=None, tool_args="",
                          *, full=False, kind="", meta=None):
        captured["user_id"] = user_id
        captured["session_id"] = session_id
        captured["role"] = role
        captured["content"] = content
        captured["task"] = task
        captured["kind"] = kind
        captured["meta"] = meta

    monkeypatch.setattr(
        "core.multi_agent_v2.agents.loop_manager.append_entry", fake_append_entry)

    m = _make_manager()
    m.conditions[0]["satisfied"] = True
    m.conditions[1]["satisfied"] = True
    m.exit_reason = "all_done"
    m.done = True
    m.persist()

    assert captured["kind"] == "outer_loop"
    assert captured["task"] == m.loop_id
    assert captured["user_id"] == "u_test"
    assert captured["session_id"] == "s_test"
    assert captured["role"] == "system"
    meta = captured["meta"]
    assert meta["loop_id"] == m.loop_id
    assert meta["iteration"] == m.iteration
    assert meta["exit_reason"] == "all_done"
    assert len(meta["tasks"]) == 2
    assert len(meta["conditions"]) == 2


def test_run_iteration_all_done_ends_loop():
    """全部任务 done 且全部条件 satisfied 时循环结束，exit_reason=all_done。"""
    m = _make_manager()
    m.conditions[0]["satisfied"] = True
    m.conditions[1]["satisfied"] = True
    fn = MagicMock(return_value={"success": True})
    out = asyncio.run(m.run_iteration(fn))
    assert out["all_done"] is True
    assert out["exit_reason"] == "all_done"
    assert m.done is True


def test_run_iteration_max_iterations_stops():
    """达到 max_iterations 时循环结束，exit_reason=max_iterations_reached。"""
    m = LoopManager(user_id="u", session_id="s")
    m.start_loop(["永不成功"], [], max_iterations=2)
    fn = MagicMock(return_value={"success": False})
    out1 = asyncio.run(m.run_iteration(fn))
    assert out1["all_done"] is False
    assert out1["exit_reason"] is None
    assert m.iteration == 1
    out2 = asyncio.run(m.run_iteration(fn))
    assert out2["all_done"] is False
    assert out2["exit_reason"] == "max_iterations_reached"
    assert m.done is True
    assert m.iteration == 2
