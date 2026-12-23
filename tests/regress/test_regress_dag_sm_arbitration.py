"""回归守卫: DAG 状态机第三期⑤ 仲裁结果回写状态机 (2026-11-17)。

背景: B6 仲裁(lm_arbitrate_stuck)旧实现是黑盒旁路 —— 裁决只写 ar.metadata,
状态机谱系里查不到"裁了什么、裁在哪节点"。第三期⑤新增 EV_ARBITRATED 纯记录事件,
把裁决回写成状态机显式台账; 与生命周期态、协作角色态三者正交。

守卫覆盖:
1. 裁决回写落到 arbitrations() 台账, 不改节点状态、不计迁移（正交性）;
2. 终态节点也允许记录（仲裁常发生在失败终局）;
3. 快照 to_dict/from_dict 往返保留仲裁台账, 兼容无该字段的旧快照;
4. hook 门控关/无机/未知节点无副作用且不抛;
5. 源码接线点断言: orchestrator 仲裁区确有 hook_arbitrated 调用（防死代码回潮）。
"""
from pathlib import Path

import pytest

from core.multi_agent_v2.orchestration import state_machine as sm_mod
from core.multi_agent_v2.orchestration.state_machine import (
    DAGStateMachine, DAGEvent, EV_START, EV_NODE_FAILED, FAILED,
)

_ROOT = Path(__file__).resolve().parents[2]
_DAG = {"nodes": [{"label": "A"}, {"label": "B", "depends": ["A"]}]}
_VERDICT = {"decision": "interrupt_peer", "source": "llm", "reason": "two agents stuck"}


def _failed_a(sm):
    sm.transition(DAGEvent(EV_START, "A"))
    sm.transition(DAGEvent(EV_NODE_FAILED, "A"))
    return sm


class TestArbitrationRecord:
    def test_record_is_orthogonal_to_state_and_transitions(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = _failed_a(DAGStateMachine(_DAG))
        before_count = sm.transition_count()
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm_mod.hook_arbitrated("A", _VERDICT) is True
            assert sm.arbitrations()["A"] == _VERDICT
            assert sm.state("A") == FAILED, "仲裁记录不得翻动生命周期态"
            assert sm.transition_count() == before_count, "仲裁记录不得计入迁移上限"
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_terminal_node_can_still_record(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = _failed_a(DAGStateMachine(_DAG))
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm_mod.hook_arbitrated("A", {"decision": "continue"}) is True
            assert sm.arbitrations()["A"]["decision"] == "continue"
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_latest_verdict_overwrites(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = _failed_a(DAGStateMachine(_DAG))
        sm_mod.set_dag_state_machine(sm)
        try:
            sm_mod.hook_arbitrated("A", {"decision": "continue"})
            sm_mod.hook_arbitrated("A", {"decision": "skip_edge"})
            assert sm.arbitrations()["A"]["decision"] == "skip_edge"
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_arbitrations_returns_shallow_copy(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = _failed_a(DAGStateMachine(_DAG))
        sm_mod.set_dag_state_machine(sm)
        try:
            sm_mod.hook_arbitrated("A", _VERDICT)
            snap = sm.arbitrations()
            snap["A"]["decision"] = "tampered"
            assert sm.arbitrations()["A"]["decision"] == "interrupt_peer"
        finally:
            sm_mod.set_dag_state_machine(None)


class TestSnapshotRoundtrip:
    def test_arbitrations_survive_snapshot(self):
        sm = _failed_a(DAGStateMachine(_DAG))
        sm.transition(DAGEvent("arbitrated", "A", _VERDICT))
        restored = DAGStateMachine.from_dict(sm.to_dict())
        assert restored.arbitrations() == sm.arbitrations()

    def test_old_snapshot_without_arbitrations(self):
        snap = DAGStateMachine(_DAG).to_dict()
        snap.pop("arbitrations", None)
        restored = DAGStateMachine.from_dict(snap)
        assert restored.arbitrations() == {}


class TestGateAndSafety:
    def test_gate_off_no_record(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "0")
        sm = DAGStateMachine(_DAG)
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm_mod.hook_arbitrated("A", _VERDICT) is False
            assert sm.arbitrations() == {}
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_no_machine_no_record(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm_mod.set_dag_state_machine(None)
        assert sm_mod.hook_arbitrated("A", _VERDICT) is False

    def test_unknown_node_no_throw(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = DAGStateMachine(_DAG)
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm_mod.hook_arbitrated("NOPE", _VERDICT) is False
        finally:
            sm_mod.set_dag_state_machine(None)


class TestWiringInSource:
    def test_orchestrator_wires_arbitrated(self):
        src = (_ROOT / "core/multi_agent_v2/orchestration/orchestrator.py").read_text(encoding="utf-8")
        assert "_sm_role.hook_arbitrated(" in src, "仲裁区未接 hook_arbitrated"

    def test_event_and_hook_exported(self):
        assert "EV_ARBITRATED" in sm_mod.__all__
        assert "hook_arbitrated" in sm_mod.__all__
