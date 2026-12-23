"""回归守卫: DAG 状态机协作角色态（功能②, 2026-11-17）。

角色是与节点生命周期态【正交】的维度: 状态回答"跑到哪", 角色回答"在指挥/干活/等表决/仲裁"。
守卫:
  1. 角色正交性（set_role 不算状态迁移, 不改 state）;
  2. 建机时 roles 映射生效（协调者 vs 执行者）;
  3. 快照恢复后角色不丢（防"恢复丢角色"死数据）;
  4. hook_set_role 门控 + 真实升级;
  5. 源码接线点断言（建机传 roles / 仲裁切角色）—— 防死代码回潮。
"""
from pathlib import Path

import pytest

from core.multi_agent_v2.orchestration import state_machine as sm
from core.multi_agent_v2.orchestration import state_machine_snapshot as snap
from core.multi_agent_v2.orchestration.state_machine import (
    DAGStateMachine, DAGEvent, EV_START, EV_NODE_DONE,
)

_ROOT = Path(__file__).resolve().parents[2]
_DAG = {"nodes": [
    {"label": "chair", "role": "coordinator"},
    {"label": "arch", "role": "architect", "depends": ["chair"]},
    {"label": "qa", "role": "qa", "depends": ["arch"]},
]}


@pytest.fixture(autouse=True)
def _reset():
    sm.reset_dag_state_machine()
    yield
    sm.reset_dag_state_machine()


class TestRoleOrthogonality:
    def test_default_all_executor(self):
        m = DAGStateMachine({"nodes": ["A", "B"]})
        assert m.roles() == {"A": sm.ROLE_EXECUTOR, "B": sm.ROLE_EXECUTOR}

    def test_init_roles_applied(self):
        m = DAGStateMachine(_DAG, roles={"chair": sm.ROLE_COORDINATOR})
        assert m.role("chair") == sm.ROLE_COORDINATOR
        assert m.role("arch") == sm.ROLE_EXECUTOR

    def test_set_role_does_not_change_state_or_count(self):
        m = DAGStateMachine({"nodes": ["A"]})
        m.transition(DAGEvent(EV_START, "A"))
        assert m.state("A") == sm.RUNNING
        before = m.transition_count()
        m.set_role("A", sm.ROLE_ARBITRATING)
        assert m.role("A") == sm.ROLE_ARBITRATING
        assert m.state("A") == sm.RUNNING, "角色切换不得改节点状态"
        assert m.transition_count() == before, "角色切换不得计入状态迁移（正交）"

    def test_set_role_rejects_bad(self):
        m = DAGStateMachine({"nodes": ["A"]})
        with pytest.raises(ValueError):
            m.set_role("A", "bogus")
        with pytest.raises(ValueError):
            m.set_role("Z", sm.ROLE_EXECUTOR)


class TestRoleSurvivesSnapshot:
    def test_roles_in_to_dict(self):
        m = DAGStateMachine(_DAG, roles={"chair": sm.ROLE_COORDINATOR})
        m.set_role("arch", sm.ROLE_AWAIT_DECISION)
        assert "roles" in m.to_dict()

    def test_roles_restored(self, tmp_path):
        m = DAGStateMachine(_DAG, roles={"chair": sm.ROLE_COORDINATOR})
        m.set_role("arch", sm.ROLE_AWAIT_DECISION)
        snap.save(m, "role-run", base_dir=tmp_path)
        restored = snap.load("role-run", base_dir=tmp_path)
        assert restored is not None
        assert restored.role("chair") == sm.ROLE_COORDINATOR
        assert restored.role("arch") == sm.ROLE_AWAIT_DECISION

    def test_old_snapshot_without_roles_defaults_executor(self):
        old = DAGStateMachine({"nodes": ["A"]}).to_dict()
        old.pop("roles", None)  # 模拟旧快照无 roles 字段
        restored = DAGStateMachine.from_dict(old)
        assert restored.role("A") == sm.ROLE_EXECUTOR


class TestRoleHooks:
    def test_hook_set_role_gated_off_noop(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_DAG_STATE_MACHINE", raising=False)
        m = DAGStateMachine({"nodes": ["A"]})
        sm.set_dag_state_machine(m)
        assert sm.hook_set_role("A", sm.ROLE_ARBITRATING) is False
        assert m.role("A") == sm.ROLE_EXECUTOR

    def test_hook_set_role_actually_upgrades(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
        m = DAGStateMachine({"nodes": ["A"]})
        sm.set_dag_state_machine(m)
        assert sm.hook_set_role("A", sm.ROLE_AWAIT_DECISION) is True
        assert m.role("A") == sm.ROLE_AWAIT_DECISION
        assert sm.hook_set_role("A", sm.ROLE_EXECUTOR) is True
        assert m.role("A") == sm.ROLE_EXECUTOR


class TestWiringInSource:
    """防死代码: 建机传 roles / 仲裁切角色必须在生产源码里有调用点。"""

    def test_build_wires_roles(self):
        src = (_ROOT / "core/multi_agent_v2/workflow/js_workflow.py").read_text(encoding="utf-8")
        assert "build_and_arm(_dag, roles=_roles)" in src, "建机点未传 roles"

    def test_arbitration_wires_role_switch(self):
        src = (_ROOT / "core/multi_agent_v2/orchestration/orchestrator.py").read_text(encoding="utf-8")
        assert "hook_set_role(label, _sm_role.ROLE_AWAIT_DECISION)" in src
        assert "hook_set_role(label, _sm_role.ROLE_ARBITRATING)" in src
        assert "finally:" in src and "hook_set_role(label, _sm_role.ROLE_EXECUTOR)" in src, \
            "仲裁结束未复位执行者"

    def test_role_constants_exported(self):
        for name in ("ROLE_EXECUTOR", "ROLE_COORDINATOR", "ROLE_AWAIT_DECISION",
                     "ROLE_ARBITRATING", "hook_set_role"):
            assert name in sm.__all__
