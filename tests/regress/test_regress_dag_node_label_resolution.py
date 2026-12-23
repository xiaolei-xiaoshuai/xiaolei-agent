"""回归守卫: 状态机钩子把 agent label 解析成 DAG 节点名（2026-11-21）。

Bug 现场（run 快照 1795224901_d140ab32）:
  JS $dag 用中文节点名（"总体设计"/"引擎模块"/"集成"）建图，但 agent(opts.label)
  是英文（designer/engine/integrator/...）。orchestrator 终局钩子把英文 label
  直接喂给 hook_node_done → 状态机 self-register 7 个英文节点：快照 14 节点、
  中文节点全卡 running、transition_count 虚高、无终态、监控页显示"进行中"。

守卫点:
  1. 钩子（done/start/checker_fail/node_failed/verified/arbitrated/budget/role）
     命中中文节点，不再生成英文 label 节点；
  2. 无别名时回退原值，兼容非 DAG 场景自注册；
  3. 门控关时零变化（广播仍是原 label）。
"""

import pytest

from core.multi_agent_v2.orchestration import state_machine as sm
from core.multi_agent_v2.orchestration.roster import resolve_label, set_active_dag

# 与 bug 现场的 $dag 同构：中文节点名 + 英文 agent label 别名
_DAG = {
    "nodes": [
        {"label": "总体设计", "role": "architect", "aliases": ["designer"]},
        {"label": "引擎模块", "role": "coder", "aliases": ["engine"]},
        {"label": "集成", "role": "integrator", "aliases": ["integrator"]},
    ],
    "edges": [
        {"from": "总体设计", "to": "引擎模块"},
        {"from": "引擎模块", "to": "集成"},
    ],
}


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    sm.reset_dag_state_machine()
    set_active_dag(None)
    yield
    sm.reset_dag_state_machine()
    set_active_dag(None)


def _arm():
    set_active_dag(_DAG)
    machine = sm.build_and_arm(_DAG)
    assert machine is not None
    return machine


class TestAliasResolution:
    """agent label → 中文节点名；中文节点名是合法的，不做 ASCII 过滤。"""

    def test_alias_maps_to_chinese_node_name(self):
        assert resolve_label(_DAG, "designer") == "总体设计"
        assert resolve_label(_DAG, "engine") == "引擎模块"
        assert resolve_label(_DAG, "integrator") == "集成"

    def test_node_name_maps_to_itself(self):
        assert resolve_label(_DAG, "总体设计") == "总体设计"

    def test_no_alias_falls_back_to_original(self):
        assert resolve_label(_DAG, "free_agent") == "free_agent"
        assert resolve_label(None, "designer") == "designer"


class TestTerminalHooks:
    def test_hook_node_done_resolves_alias_without_creating_label_node(self):
        """hook_node_done('designer') 让 '总体设计' 变 done，且不自注册 'designer'。"""
        machine = _arm()
        assert sm.hook_node_start("designer") is not None
        assert machine.state("总体设计") == "running"

        assert sm.hook_node_done("designer") is not None
        assert machine.state("总体设计") == "done"
        assert "designer" not in machine.node_ids(), "英文 agent label 被错误自注册成节点"
        assert len(machine.node_ids()) == 3, "节点数应为 3，不应翻倍到 6+"
        assert machine.transition_count() == 2, "虚高的迁移计数（每节点被计两次）"
        assert not machine.is_terminal()  # 引擎/集成仍 pending，不是缺失终态

    def test_checker_fail_and_node_failed_resolve_alias(self):
        machine = _arm()
        sm.hook_node_start("designer")
        sm.hook_node_done("designer")
        sm.hook_node_start("engine")
        assert sm.hook_checker_fail("engine", {"failure_class": "compile"}) is not None
        assert machine.state("引擎模块") == "needs_rework"
        assert "引擎模块" in machine.tickets()
        assert "engine" not in machine.node_ids()

        machine2 = _arm()
        sm.hook_node_failed("integrator")
        assert machine2.state("集成") == "failed"
        assert "integrator" not in machine2.node_ids()

    def test_hook_verified_resolves_alias(self):
        machine = _arm()
        sm.hook_node_done("designer")
        assert sm.hook_verified("designer", {"verification_pass": True}) is not None
        assert machine.state("总体设计") == "verified"
        assert "designer" not in machine.node_ids()

    def test_role_and_budget_and_arbitrated_hooks_resolve_alias(self):
        machine = _arm()
        # 角色（仲裁路径 set_role）
        assert sm.hook_set_role("designer", sm.ROLE_ARBITRATING) is True
        assert machine.role("总体设计") == sm.ROLE_ARBITRATING
        # 仲裁台账
        assert sm.hook_arbitrated("designer", {"decision": "continue"}) is True
        assert "总体设计" in machine.arbitrations()
        assert "designer" not in machine.arbitrations()
        # 预算挡/放
        assert sm.hook_budget_block("integrator", {"budget": 0}) is True
        assert machine.state("集成") == "queued"
        assert sm.hook_budget_release("integrator") is True
        assert machine.state("集成") == "ready"
        assert "integrator" not in machine.node_ids()


class TestFallbackAndGateOff:
    def test_unknown_label_self_registers_as_before(self):
        """无别名 → 回退原值，非 DAG 场景自注册老行为不变。"""
        machine = _arm()
        assert sm.hook_node_done("free_agent") is not None
        assert machine.state("free_agent") == "done"
        assert "free_agent" in machine.node_ids()

    def test_gate_off_keeps_raw_label_zero_change(self, monkeypatch):
        """门控关 → 钩子广播的仍是原 agent label，状态机不迁移。"""
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "0")
        machine = sm.DAGStateMachine(_DAG)
        sm.set_dag_state_machine(machine)
        set_active_dag(_DAG)

        seen = []
        cb = lambda event: seen.append(event)  # noqa: E731
        sm.broadcaster.subscribe(cb)
        try:
            assert sm.hook_node_done("designer") is None
        finally:
            sm.broadcaster.unsubscribe(cb)

        assert seen and seen[-1].node_id == "designer", "门控关时 label 不应被改写"
        assert "designer" not in machine.node_ids(), "门控关时不应触发迁移"
        assert machine.state("总体设计") != "done"


class TestOrchestratorWiring:
    """源码接线守卫：终局/角色钩子都传解析后的节点名，不是裸 label。"""

    def test_orchestrator_passes_resolved_label_to_hooks(self):
        src = (
            __import__("pathlib").Path(__file__).resolve().parents[2]
            / "core/multi_agent_v2/orchestration/orchestrator.py"
        ).read_text(encoding="utf-8")
        assert "_dag_node_label = _sm_resolve_label(" in src
        for call in (
            "hook_node_start(_dag_node_label)",
            "hook_node_done(_dag_node_label)",
            "hook_verified(_dag_node_label,",
            "hook_node_failed(_dag_node_label)",
            "hook_arbitrated(_dag_node_label,",
        ):
            assert call in src, f"orchestrator 未用解析后的节点名: {call}"
        assert "hook_checker_fail(\n                        _dag_node_label," in src
