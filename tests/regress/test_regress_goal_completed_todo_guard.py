"""P0-1 守卫: _goal_completed 有未完成 todo 不得判"已完成" (2026-11-30, 10e5011d 现场)。

根因: idle_round_limit + 有正文 时, 旧逻辑只看 _production_gate(write_file 是否成功),
3/7 todo 却判 completed → 判定被写进便签"状态: 已完成" → 下一 run 开场没地图, 重读打转。
修法: 软收尾分支里, active_todos 有 pending/in_progress → 一律不判完成(先于 prod 门短路)。

红线:
- 完成类 exit_reason (plan_completed 等) 不受影响 —— 完成门自有语义。
- 无 todos / todos 全 completed → 走旧 prod 门逻辑, 行为不变。
"""
from __future__ import annotations

import types

import pytest

from core.multi_agent_v2.agents import react_core


def _ctx(active_todos=None):
    c = types.SimpleNamespace()
    c.active_todos = active_todos
    return c


@pytest.fixture
def _gate():
    """把 _production_gate 打桩成'旧逻辑会放行'(is_production=False → 不拦)。

    pending 用例里新逻辑必须在调门之前就短路返回 False —— 这里让'门被调用'直接炸,
    证明 pending 判定不依赖 prod 门。
    """
    calls = {"n": 0}

    def _fake(ctx):
        calls["n"] += 1
        raise AssertionError("pending todos 时不应走到 _production_gate")

    monkey = pytest.MonkeyPatch()
    monkey.setattr(react_core, "_production_gate", _fake)
    yield calls
    monkey.undo()


class TestIdleRoundTodoGuard:
    def test_idle_round_pending_todo_not_completed(self, _gate):
        c = _ctx([{"content": "A", "status": "completed"},
                  {"content": "B", "status": "pending"}])
        assert react_core._goal_completed("idle_round_limit", "干了点活", c) is False

    def test_idle_round_in_progress_todo_not_completed(self, _gate):
        c = _ctx([{"content": "A", "status": "completed"},
                  {"content": "B", "status": "in_progress"}])
        assert react_core._goal_completed("idle_round_limit", "干了点活", c) is False

    def test_loop_check_force_stop_pending_todo_not_completed(self, _gate):
        c = _ctx([{"content": "B", "status": "pending"}])
        assert react_core._goal_completed("loop_check_force_stop", "有正文", c) is False

    def test_gate_not_called_when_todos_pending(self, _gate):
        c = _ctx([{"content": "B", "status": "pending"}])
        react_core._goal_completed("idle_round_limit", "有正文", c)
        assert _gate["n"] == 0


class TestOldBehaviorKept:
    def test_idle_round_all_todos_completed_still_promotes(self, monkeypatch):
        monkeypatch.setattr(
            react_core, "_production_gate", lambda ctx: (False, False, False))
        c = _ctx([{"content": "A", "status": "completed"},
                  {"content": "B", "status": "done"}])
        assert react_core._goal_completed("idle_round_limit", "有正文", c) is True

    def test_idle_round_no_todos_keeps_prod_gate(self, monkeypatch):
        monkeypatch.setattr(
            react_core, "_production_gate", lambda ctx: (False, False, False))
        assert react_core._goal_completed("idle_round_limit", "有正文", _ctx(None)) is True

    def test_prod_gate_still_blocks_when_file_demanded(self, monkeypatch):
        """要文件却没写 → 旧拦截保留 (todos 全完成时仍走 prod 门)。"""
        monkeypatch.setattr(
            react_core, "_production_gate", lambda ctx: (True, False, False))
        c = _ctx([{"content": "A", "status": "completed"}])
        assert react_core._goal_completed("idle_round_limit", "有正文", c) is False

    def test_completed_class_exit_reason_unaffected_by_pending_todos(self):
        """plan_completed 等完成类不走软收尾分支, pending todos 不改变其判定。"""
        c = _ctx([{"content": "B", "status": "pending"}])
        assert react_core._goal_completed("plan_completed", "done", c) is True

    def test_non_soft_exit_reason_still_false(self):
        c = _ctx([{"content": "B", "status": "pending"}])
        assert react_core._goal_completed("round_limit", "有正文", c) is False
