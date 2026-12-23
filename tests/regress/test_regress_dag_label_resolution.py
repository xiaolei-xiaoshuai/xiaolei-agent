"""回归守卫: DAG 节点标签匹配 + 非 JS 路径建机 (2026-11-19)

覆盖两个遗留问题的修复:
1. 标签匹配: JS $dag() 静态提取的节点 key 与运行时 agent label 可能不同
   (如 key "arch" + label "架构设计")。resolve_label 经别名表把运行时 label
   映射回节点 key，避免状态机自注册重复节点导致监控页出现重复/错位节点。
2. 非 JS 路径建机: agent()/parallel()/pipeline() 直调 _execute_agent 时，
   若无活动状态机但 XIAOLEI_DAG_STATE_MACHINE=1，先为单节点建极简机，
   避免监控页打开时为空。
"""

import os

import pytest

from core.multi_agent_v2.orchestration import state_machine as sm_mod
from core.multi_agent_v2.orchestration.roster import resolve_label
from core.multi_agent_v2.orchestration.state_machine import (
    build_and_arm,
    dag_state_machine_enabled,
    get_dag_state_machine,
    reset_dag_state_machine,
    set_dag_state_machine,
)

_DAG = {
    "nodes": [
        {"label": "arch", "aliases": ["架构设计", "architecture"]},
        {"label": "design", "aliases": ["设计", "design_review"]},
        {"label": "code", "aliases": []},
    ],
    "edges": [{"from": "arch", "to": "design"}, {"from": "design", "to": "code"}],
}


class TestResolveLabel:
    """别名解析: 运行时 label → DAG 节点 key。"""

    def test_alias_maps_to_node_key(self):
        """运行时 label "架构设计" 解析成节点 key "arch"。"""
        assert resolve_label(_DAG, "架构设计") == "arch"
        assert resolve_label(_DAG, "architecture") == "arch"

    def test_node_key_maps_to_itself(self):
        """节点 key 原样返回。"""
        assert resolve_label(_DAG, "arch") == "arch"
        assert resolve_label(_DAG, "design") == "design"
        assert resolve_label(_DAG, "code") == "code"

    def test_unknown_label_returns_itself(self):
        """找不到别名时原样返回 label，安全降级。"""
        assert resolve_label(_DAG, "nonexistent") == "nonexistent"
        assert resolve_label(_DAG, "") == ""

    def test_none_dag_returns_label(self):
        """dag 为 None 时原样返回 label。"""
        assert resolve_label(None, "anything") == "anything"

    def test_empty_dag_returns_label(self):
        """空 DAG 时原样返回 label。"""
        assert resolve_label({"nodes": [], "edges": []}, "foo") == "foo"


class TestOrchestratorWiring:
    """源码接线检查: orchestrator.py 确有 resolve_label 调用 + 非 JS 建机。"""

    def test_orchestrator_imports_resolve_label(self):
        src = (
            __import__("pathlib").Path(__file__).resolve().parents[2]
            / "core/multi_agent_v2/orchestration/orchestrator.py"
        ).read_text(encoding="utf-8")
        assert "resolve_label" in src, "orchestrator 未导入/调用 resolve_label"
        assert "_resolve_dag_label(" in src or "resolve_label(" in src

    def test_orchestrator_builds_machine_for_nonjs_path(self):
        src = (
            __import__("pathlib").Path(__file__).resolve().parents[2]
            / "core/multi_agent_v2/orchestration/orchestrator.py"
        ).read_text(encoding="utf-8")
        assert "get_dag_state_machine() is None" in src, "缺少非 JS 路径无机判断"
        assert "dag_state_machine_enabled()" in src, "缺少环境门控检查"
        assert "build_and_arm(" in src, "缺少非 JS 路径建机调用"


class TestNonJSPathBuildsMachine:
    """非 JS 路径：无活动机但门控开时，_execute_agent 先建极简机。"""

    def setup_method(self):
        reset_dag_state_machine()
        os.environ["XIAOLEI_DAG_STATE_MACHINE"] = "1"

    def teardown_method(self):
        reset_dag_state_machine()
        os.environ.pop("XIAOLEI_DAG_STATE_MACHINE", None)

    def test_nonjs_path_builds_machine_then_hook_node_start(self):
        """非 JS 路径模拟：无活动机 + 门控开，先 build_and_arm 极简机，
        然后 hook_node_start 能把节点置为 RUNNING（监控页可见）。

        这是 _execute_agent 中 B7 分支的实际行为：建机 → hook_node_start。
        """
        assert get_dag_state_machine() is None
        assert dag_state_machine_enabled()

        # 模拟 _execute_agent B7: 先建极简机
        sm = build_and_arm({"nodes": [{"label": "单节点", "role": "executor"}], "edges": []})
        assert sm is not None
        assert get_dag_state_machine() is sm

        # 再 hook_node_start → RUNNING
        result = sm_mod.hook_node_start("单节点")
        assert result is not None
        assert sm.state("单节点") == "running"
        assert "单节点" in sm.node_ids()
        reset_dag_state_machine()

    def test_build_and_arm_creates_minimal_machine(self):
        """build_and_arm(单节点 DAG) 能建机并登记。"""
        sm = build_and_arm({"nodes": [{"label": "solo", "role": "executor"}], "edges": []})
        assert sm is not None
        assert get_dag_state_machine() is sm
        assert sm.state("solo") == "ready"
