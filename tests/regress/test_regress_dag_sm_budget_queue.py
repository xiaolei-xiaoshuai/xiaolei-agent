"""回归守卫: DAG 状态机第三期⑦ 全局预算联动 / QUEUED (2026-11-17)。

背景: 方案原设想"状态机调度循环消费 QUEUED", 但实测 js_workflow 无消费 ready_nodes()
的调度循环（JS 脚本才是驱动方）, 在飞 -1 唯一收尾点也在 js_workflow.py 而非 react_core。
故采用【旁路记账 + 门控默认关】模式: QUEUED 表示"因预算耗尽被挡在起跑线"的事实记录,
预算视图由运行层在消费/在飞收尾点同步进来; 不改既有失败回执语义。

守卫覆盖:
1. EV_BUDGET_BLOCK: READY/PENDING → QUEUED, 在飞(RUNNING)/终态不翻, 不计迁移;
2. EV_BUDGET_RELEASE: QUEUED → READY, 幂等, 不碰其它态;
3. 预算视图同步（sync_budget_view）与只读面（budget_view/queued_nodes）;
4. 快照.to_dict/from_dict 往返保留 QUEUED + 预算视图, 兼容旧快照;
5. hook 门控关/无机/未知节点无副作用;
6. 源码接线点断言: js_workflow 确有 block/release/view 三处调用 + exec_context.in_flight。
"""
from pathlib import Path

import pytest

from core.multi_agent_v2.orchestration import state_machine as sm_mod
from core.multi_agent_v2.orchestration.state_machine import (
    DAGStateMachine, DAGEvent, EV_START, EV_BUDGET_BLOCK, EV_BUDGET_RELEASE,
    READY, PENDING, RUNNING, QUEUED, FAILED,
)

_ROOT = Path(__file__).resolve().parents[2]
_DAG = {"nodes": [{"label": "A"}, {"label": "B", "depends": ["A"]}]}
_VIEW = {"budget_total": 4, "budget_remaining": 0, "in_flight": 2, "blocked_label": "A"}


class TestBudgetBlockRelease:
    def test_block_moves_ready_and_pending_to_queued(self):
        sm = DAGStateMachine(_DAG)
        assert sm.state("A") == READY
        assert sm.state("B") == PENDING
        before = sm.transition_count()
        sm.transition(DAGEvent(EV_BUDGET_BLOCK, "A", _VIEW))
        sm.transition(DAGEvent(EV_BUDGET_BLOCK, "B", _VIEW))
        assert sm.state("A") == QUEUED
        assert sm.state("B") == QUEUED
        assert sm.transition_count() == before, "预算记账不应计入迁移上限"

    def test_block_does_not_touch_running_or_terminal(self):
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_START, "A"))  # A → RUNNING
        sm.transition(DAGEvent("node_failed", "A"))  # A → FAILED
        sm.transition(DAGEvent(EV_BUDGET_BLOCK, "A", _VIEW))
        assert sm.state("A") == FAILED, "终态节点不得被预算记账改成 QUEUED"

    def test_release_queued_back_to_ready(self):
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_BUDGET_BLOCK, "A", _VIEW))
        assert sm.queued_nodes() == ["A"]
        sm.transition(DAGEvent(EV_BUDGET_RELEASE, "A"))
        assert sm.state("A") == READY
        assert sm.queued_nodes() == []

    def test_release_is_idempotent(self):
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_BUDGET_BLOCK, "A", _VIEW))
        sm.transition(DAGEvent(EV_BUDGET_RELEASE, "A"))
        count = sm.transition_count()
        sm.transition(DAGEvent(EV_BUDGET_RELEASE, "A"))
        assert sm.state("A") == READY
        assert sm.transition_count() == count

    def test_view_synced_on_block(self):
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_BUDGET_BLOCK, "A", _VIEW))
        assert sm.budget_view()["in_flight"] == 2
        assert sm.budget_view()["blocked_label"] == "A"


class TestBudgetViewSync:
    def test_sync_merges_keys(self):
        sm = DAGStateMachine(_DAG)
        sm.sync_budget_view({"budget_total": 4, "in_flight": 1})
        sm.sync_budget_view({"in_flight": 0})  # 只更新变化部分
        v = sm.budget_view()
        assert v["budget_total"] == 4
        assert v["in_flight"] == 0

    def test_view_is_shallow_copy(self):
        sm = DAGStateMachine(_DAG)
        sm.sync_budget_view({"in_flight": 1})
        v = sm.budget_view()
        v["in_flight"] = 999
        assert sm.budget_view()["in_flight"] == 1

    def test_non_dict_view_ignored(self):
        sm = DAGStateMachine(_DAG)
        sm.sync_budget_view("not-a-dict")  # 不抛
        assert sm.budget_view() == {}


class TestSnapshotRoundtrip:
    def test_queued_and_view_survive_snapshot(self):
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_BUDGET_BLOCK, "A", _VIEW))
        restored = DAGStateMachine.from_dict(sm.to_dict())
        assert restored.queued_nodes() == ["A"]
        assert restored.budget_view() == sm.budget_view()
        assert restored.state("A") == QUEUED

    def test_old_snapshot_without_budget_fields(self):
        snap = DAGStateMachine(_DAG).to_dict()
        snap.pop("budget_view", None)
        restored = DAGStateMachine.from_dict(snap)
        assert restored.budget_view() == {}
        assert restored.queued_nodes() == []


class TestGateAndSafety:
    def test_hooks_gate_off_no_effect(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "0")
        sm = DAGStateMachine(_DAG)
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm_mod.hook_budget_block("A", _VIEW) is False
            assert sm_mod.hook_budget_release("A") is False
            assert sm_mod.hook_sync_budget_view(_VIEW) is False
            assert sm.state("A") == READY
            assert sm.budget_view() == {}
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_hooks_no_machine_no_effect(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm_mod.set_dag_state_machine(None)
        assert sm_mod.hook_budget_block("A", _VIEW) is False
        assert sm_mod.hook_budget_release("A") is False
        assert sm_mod.hook_sync_budget_view(_VIEW) is False

    def test_unknown_node_no_throw(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = DAGStateMachine(_DAG)
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm_mod.hook_budget_block("NOPE", _VIEW) is False
        finally:
            sm_mod.set_dag_state_machine(None)


class TestWiringInSource:
    def test_js_workflow_wires_budget_hooks(self):
        src = (_ROOT / "core/multi_agent_v2/workflow/js_workflow.py").read_text(encoding="utf-8")
        assert "_sm_budget.hook_budget_block(" in src or "hook_budget_block(" in src, \
            "预算耗尽停发点未接 hook_budget_block"
        assert "hook_budget_release(" in src, "在飞收尾点未接 hook_budget_release"
        assert "hook_sync_budget_view(" in src, "未接预算视图同步"

    def test_exec_context_exposes_in_flight(self):
        from core.multi_agent_v2.orchestration import exec_context
        assert callable(exec_context.in_flight)

    def test_new_symbols_exported(self):
        for name in ("QUEUED", "EV_BUDGET_BLOCK", "EV_BUDGET_RELEASE",
                     "hook_budget_block", "hook_budget_release", "hook_sync_budget_view"):
            assert name in sm_mod.__all__, f"{name} 未导出"
