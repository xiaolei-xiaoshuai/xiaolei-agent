"""回归守卫: DAG 状态机第三期③ 失败分类 + 重派策略绑定 (2026-11-17)。

背景: 旧 checker_fail 钩子 payload 只带 exit_reason, 无结构化失败类型; 状态机二分类
(NEEDS_REWORK/FAILED)回答不了"哪类失败、该用什么策略"。第三期③在不改 8 状态的前提下,
把 failure_class/strategy 落到回炉单, 供调度/审计读取; 核心重派仍走老路径。

守卫覆盖:
1. classify_failure 的 6 类映射正确（含仲裁类 metadata 优先）;
2. checker_fail 钩子端到端: 带分类 payload → ticket 真有 failure_class/strategy;
3. 向后兼容: 老 payload 无分类字段 → ticket 用默认 unknown/rework;
4. 门控默认关时 hook 不生效（负向对照）;
5. 源码接线点断言: orchestrator 确把 classify_failure(ar) 接进 hook_checker_fail,
   防"写了函数没接线"死代码回潮。
"""
from types import SimpleNamespace
from pathlib import Path

import pytest

from core.multi_agent_v2.orchestration import orchestrator
from core.multi_agent_v2.orchestration import state_machine as sm_mod
from core.multi_agent_v2.orchestration.state_machine import (
    DAGStateMachine, DAGEvent, EV_START, NEEDS_REWORK,
)

_ROOT = Path(__file__).resolve().parents[2]
_DAG = {"nodes": [{"label": "A"}, {"label": "B", "depends": ["A"]}]}


def _ar(reason, meta=None):
    return SimpleNamespace(exit_reason=reason, metadata=meta, success=False)


class TestClassifyFailure:
    @pytest.mark.parametrize("reason, fc, st", [
        ("completion_contract_unmet", "contract_mismatch", "rework"),
        ("no_progress", "contract_mismatch", "rework"),
        ("data_reference_missing", "dependency_missing", "wait_dependency"),
        ("required_file_missing", "dependency_missing", "wait_dependency"),
        ("subagent_verification_missing", "dependency_missing", "wait_dependency"),
        ("tool_timeout", "timeout_lost", "rework"),
        ("agent_timeout", "timeout_lost", "rework"),
        ("verification_failed", "artifact_verification_failed", "rework"),
        ("verification_claim_unbacked", "artifact_verification_failed", "rework"),
        ("zzz_unknown", "other_hard_failure", "fail_fast"),
        ("", "other_hard_failure", "fail_fast"),
    ])
    def test_reason_to_class_and_strategy(self, reason, fc, st):
        assert orchestrator.classify_failure(_ar(reason)) == {
            "failure_class": fc, "strategy": st}

    def test_arbitration_metadata_takes_priority(self):
        ar = _ar("completion_contract_unmet",
                 {"chair_arbitration": {"decision": "interrupt_peer"}})
        assert orchestrator.classify_failure(ar) == {
            "failure_class": "arbitration_dispute",
            "strategy": "escalate_arbitration"}

    def test_arbitration_non_decision_metadata_ignored(self):
        ar = _ar("tool_timeout", {"chair_arbitration": {"decision": "noop"}})
        assert orchestrator.classify_failure(ar)["failure_class"] == "timeout_lost"


class TestCheckerFailTicketCarriesClass:
    def test_ticket_has_class_and_strategy(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_START, "A"))
        sm_mod.set_dag_state_machine(sm)
        try:
            ar = _ar("data_reference_missing")
            payload = {"exit_reason": ar.exit_reason, **orchestrator.classify_failure(ar)}
            sm_mod.hook_checker_fail("A", payload)
            t = sm.tickets()["A"]
            assert sm.state("A") == NEEDS_REWORK
            assert t["reason"] == "checker_fail"
            assert t["failure_class"] == "dependency_missing"
            assert t["strategy"] == "wait_dependency"
            assert t["payload"]["exit_reason"] == "data_reference_missing"
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_legacy_payload_defaults(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_START, "A"))
        sm_mod.set_dag_state_machine(sm)
        try:
            sm_mod.hook_checker_fail("A", {"exit_reason": "completion_contract_unmet"})
            t = sm.tickets()["A"]
            assert t["failure_class"] == "unknown"
            assert t["strategy"] == "rework"
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_gate_off_no_ticket(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "0")
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_START, "A"))
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm_mod.hook_checker_fail("A", {"failure_class": "x"}) is None
            assert sm.tickets() == {}
        finally:
            sm_mod.set_dag_state_machine(None)


class TestWiringInSource:
    def test_orchestrator_wires_classify_failure(self):
        src = (_ROOT / "core/multi_agent_v2/orchestration/orchestrator.py").read_text(encoding="utf-8")
        assert "**classify_failure(ar)" in src, "hook_checker_fail 未接失败分类"
        assert "_FAILURE_CLASS_BY_REASON" in src
        assert "_STRATEGY_BY_CLASS" in src

    def test_state_machine_ticket_has_top_level_fields(self):
        src = (_ROOT / "core/multi_agent_v2/orchestration/state_machine.py").read_text(encoding="utf-8")
        assert '"failure_class": _pl.get("failure_class"' in src
        assert '"strategy": _pl.get("strategy"' in src
