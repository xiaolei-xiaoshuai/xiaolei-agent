"""回归守卫: DAG 状态机升级"接线端到端" (2026-11-16)。

背景教训: 初版只写了 save/load/hook_verified 函数但零生产调用点 = 死代码,
形同"没接电的开关面板"。本守卫验证【真正接进生产路径 + 端到端生效】:

1. 快照端到端: 建机→跑几步→save→模拟崩溃(reset活动机)→load→继续, 行为与对照机一致;
2. verified 接线: orchestrator B7 钩子确有"证据通过才升 VERIFIED"判定;
3. 快照接线: orchestrator 节点终局确有 save、js_workflow 建机点确有 load 优先;
4. run_id: js_workflow.run() 确实设置、exec_context 确实提供读写;
5. 门控默认开: save 门控 XIAOLEI_DAG_SM_SNAPSHOT 默认开（0/false/off/no 可关）；
"""
import inspect
from pathlib import Path

import pytest

import core.multi_agent_v2.agents.react_core  # noqa: F401  确保依赖可导入
from core.multi_agent_v2.orchestration import state_machine as sm_mod
from core.multi_agent_v2.orchestration import state_machine_snapshot as snap
from core.multi_agent_v2.orchestration import exec_context
from core.multi_agent_v2.orchestration.state_machine import (
    DAGStateMachine, DAGEvent, EV_START, EV_NODE_DONE, EV_NODE_FAILED,
    hook_node_start,
)

_ROOT = Path(__file__).resolve().parents[2]

_DAG = {"nodes": [
    {"label": "A"}, {"label": "B", "depends": ["A"]},
    {"label": "C", "depends": ["A"]}, {"label": "D", "depends": ["B", "C"]},
]}


def _run_two_steps(sm):
    sm.transition(DAGEvent(EV_START, "A"))
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    sm.transition(DAGEvent(EV_START, "B"))
    return sm


class TestSnapshotEndToEnd:
    def test_save_crash_reload_continue_matches_control(self, tmp_path):
        """端到端: 落盘→进程重启(reset)→恢复→继续, 行为必须与从未中断的对照机一致。"""
        # 对照机: 一路跑到底, 不中断
        control = _run_two_steps(DAGStateMachine(_DAG))
        control.transition(DAGEvent(EV_NODE_FAILED, "B"))

        # 实验机: 跑同样两步 → save → 模拟崩溃(活动机丢失) → load → 跑同样失败事件
        sm = _run_two_steps(DAGStateMachine(_DAG))
        assert snap.save(sm, "e2e-run", base_dir=tmp_path) is True
        sm_mod.set_dag_state_machine(None)  # 模拟进程重启: 全局活动机丢失
        restored = snap.load("e2e-run", base_dir=tmp_path)
        assert restored is not None, "崩溃后应能从磁盘恢复"
        sm_mod.set_dag_state_machine(restored)
        assert sm_mod.get_dag_state_machine() is restored, "恢复机必须登记为活动实例"
        restored.transition(DAGEvent(EV_NODE_FAILED, "B"))

        assert restored.states() == control.states()
        assert restored.state("D") == "skipped", "恢复后级联跳过必须正确"

    def test_run_id_roundtrip(self):
        exec_context.set_run_id("abc-123")
        assert exec_context.current_run_id() == "abc-123"
        exec_context.set_run_id("")
        assert exec_context.current_run_id() == ""


class TestWiringInSource:
    """防"写了函数没接线"死代码回潮 —— 断言生产源码确有调用点。"""

    def test_orchestrator_wires_verified_and_save(self):
        src = (_ROOT / "core/multi_agent_v2/orchestration/orchestrator.py").read_text(encoding="utf-8")
        assert "_sm.hook_verified(" in src, "B7 钩子未接 hook_verified"
        assert 'verification_pass") is True' in src or "verification_pass' is True" in src, \
            "verified 升级未绑定 verification_pass 证据判定"
        assert "_save_dag_sm_snapshot_if_enabled(" in src, "节点终局未接快照 save"

    def test_js_workflow_wires_load_and_run_id(self):
        src = (_ROOT / "core/multi_agent_v2/workflow/js_workflow.py").read_text(encoding="utf-8")
        assert "_snap.load(" in src, "建机点未接快照 load（无崩溃恢复）"
        assert "_exec_ctx.set_run_id(" in src, "run() 未设置 run_id"

    def test_snapshot_gate_default_on(self):
        """门控默认开: 未显式关闭时, 生产代码路径会写盘（XIAOLEI_DAG_SM_SNAPSHOT 默认 "1"，0/false/off/no 可关）。"""
        src = (_ROOT / "core/multi_agent_v2/orchestration/orchestrator.py").read_text(encoding="utf-8")
        # 门控必须对 XIAOLEI_DAG_SM_SNAPSHOT 做黑名单 opt-out 判定，默认不传则落盘
        assert 'os.environ.get("XIAOLEI_DAG_SM_SNAPSHOT", "1")' in src
        assert 'in ("0", "false", "off", "no")' in src

    def test_hook_verified_exported(self):
        assert "hook_verified" in sm_mod.__all__

    def test_hook_verified_actually_upgrades_active_machine(self, monkeypatch):
        """门控开 + 活动机在 → hook_verified 经 _fire 真能把 DONE 升到 VERIFIED
        （验证接线后的完整调用链，不只是函数存在）。"""
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = DAGStateMachine(_DAG)
        sm.transition(DAGEvent(EV_START, "A"))
        sm.transition(DAGEvent(EV_NODE_DONE, "A"))
        assert sm.state("A") == "done"
        sm_mod.set_dag_state_machine(sm)
        try:
            result = sm_mod.hook_verified("A", {"verification_pass": True})
            assert result is not None, "门控开时 hook 应返回结果"
            assert sm.state("A") == "verified", "hook_verified 未真正升级状态"
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_build_and_arm_empty_dag_hook_node_done_self_registers(self, monkeypatch, tmp_path):
        """build_and_arm(空 DAG) 应建机，hook_node_done 对未知节点应自注册并落盘快照。

        回归守卫：JS 自由脚本不走 $dag() → _extract_dag_static 返回 None →
        roster 为空 → build_and_arm 仍应建机（空状态机），随后 hook_node_done
        对未知节点应自注册而非抛 ValueError，且快照可落盘供监控页查询。
        """
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        _sm = sm_mod.build_and_arm({"nodes": [], "edges": []})
        assert _sm is not None, "空 DAG 应能建机"
        assert sm_mod.get_dag_state_machine() is _sm

        # hook_node_done 对未知节点应自注册并进入 DONE（不再抛 ValueError）
        sm_mod.hook_node_done("arch_design")
        assert _sm.state("arch_design") == "done"

        # 快照可落盘（供监控页按 runId 查询）
        assert snap.save(_sm, "empty-dag-run", base_dir=tmp_path) is True

    def test_hook_node_start_exported(self):
        """hook_node_start 必须导出，供 orchestrator 调用。"""
        assert "hook_node_start" in sm_mod.__all__

    def test_hook_node_start_actually_starts_node(self, monkeypatch):
        """门控开 + 活动机在 → hook_node_start 经 _fire 真能把 READY 升到 RUNNING。"""
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = DAGStateMachine(_DAG)
        sm_mod.set_dag_state_machine(sm)
        try:
            assert sm.state("A") == "ready", "A 应初始为 ready（无上游）"
            result = sm_mod.hook_node_start("A")
            assert result is not None, "门控开时 hook 应返回结果"
            assert sm.state("A") == "running", "hook_node_start 未真正将节点置为 running"
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_hook_node_start_self_registers_unknown_node(self, monkeypatch):
        """hook_node_start 对未在 DAG 中预声明的节点应自注册并进入 RUNNING（JS 自由脚本兼容）。"""
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        sm = DAGStateMachine({"nodes": [], "edges": []})
        sm_mod.set_dag_state_machine(sm)
        try:
            result = sm_mod.hook_node_start("free_script_agent")
            assert result is not None
            assert sm.state("free_script_agent") == "running"
            assert "free_script_agent" in sm.node_ids()
        finally:
            sm_mod.set_dag_state_machine(None)

    def test_orchestrator_wires_hook_node_start(self):
        """orchestrator._execute_agent 必须在 agent 真正起跑前调用 hook_node_start，
        否则前端监控页永远看不到「运行中」状态。"""
        src = (_ROOT / "core/multi_agent_v2/orchestration/orchestrator.py").read_text(encoding="utf-8")
        assert "hook_node_start(" in src, "_execute_agent 未调用 hook_node_start"
        # hook_node_start 必须在 pool_agent.execute 之前（节点起跑前），不是之后
        idx_start = src.index("hook_node_start(")
        idx_execute = src.index("pool_agent.execute(task)")
        assert idx_start < idx_execute, \
            "hook_node_start 必须在 pool_agent.execute(task) 之前调用"

    # ── 单 Agent 脚本（无 $dag()）节点预声明（2026-11-24 DAG 监控空→跳变） ──

    def test_extract_agent_labels_static(self):
        """无 $dag() 脚本里 agent() 的 label 被提取，状态机能预声明节点。"""
        from core.multi_agent_v2.workflow.js_workflow import _extract_agent_labels_static
        # LLM 直接调 agent() 不用 $dag()
        script = (
            'export default async function() {\n'
            '  await agent("task", { label: "dev", timeout: 300 })\n'
            '  await agent("task2", { label: "qa", timeout: 300 })\n'
            '}\n'
        )
        assert _extract_agent_labels_static(script) == ["dev", "qa"]

    def test_extract_agent_labels_empty_script(self):
        """没有 agent() 调用的脚本返回空列表。"""
        from core.multi_agent_v2.workflow.js_workflow import _extract_agent_labels_static
        assert _extract_agent_labels_static("export default async function() {}") == []
        assert _extract_agent_labels_static("") == []
        assert _extract_agent_labels_static(None) == []

    def test_js_workflow_fallback_uses_agent_labels(self):
        """_extract_dag_static 返回 None 时，js_workflow 用 _extract_agent_labels_static
        兜底预声明节点，初始快照不再为空（源码结构守卫）。"""
        import inspect
        from core.multi_agent_v2.workflow import js_workflow
        src = inspect.getsource(js_workflow)
        assert "_extract_agent_labels_static" in src, "js_workflow 必须调用 _extract_agent_labels_static 兜底"
        assert '_labels = _extract_agent_labels_static(_script_for_dag)' in src, (
            "兜底路径必须提取 agent labels 建合成 DAG"
        )

    def test_run_entry_saves_early_snapshot(self):
        """run() 入口必须提前落盘初始快照（_extract_agent_labels_static + DAGStateMachine
        直建 + _snap_early.save），监控页打开即见 PENDING/READY 节点（源码结构守卫）。"""
        import inspect
        from core.multi_agent_v2.workflow import js_workflow
        src = inspect.getsource(js_workflow)
        # 提前快照必须在 run() 方法内（不是 IPC handler）
        assert "_labels_early = _extract_agent_labels_static(script)" in src, (
            "run() 入口必须提取 agent labels 用于提前快照"
        )
        assert "_sm_early = DAGStateMachine(_dag_early)" in src, (
            "run() 入口必须用 DAGStateMachine 直建（不 arm）"
        )
        assert "_snap_early.save(_sm_early, _run_id)" in src, (
            "run() 入口必须提前保存快照"
        )
