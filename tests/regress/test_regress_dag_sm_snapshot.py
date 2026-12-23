"""回归守卫: DAG 状态机可恢复快照 (多agent协作状态机升级 第一期功能④)。

红线: state_machine.py 核心纯逻辑零磁盘 I/O；磁盘边界只在 state_machine_snapshot.py。
守卫往返一致性 / 原子落盘恢复 / 损坏容错 / 默认路径合规 / 状态机核心不 import 磁盘模块。
"""
import json

import pytest

from core.multi_agent_v2.orchestration.state_machine import (
    DAGStateMachine, DAGEvent, EV_START, EV_NODE_DONE, EV_CHECKER_FAIL,
    EV_VERIFIED, VERIFIED, DONE, FAILED,
)
from core.multi_agent_v2.orchestration import state_machine_snapshot as snap


_DAG = {"nodes": [
    {"label": "A"},
    {"label": "B", "depends": ["A"]},
    {"label": "C", "depends": ["B"]},
]}


def _wound_machine():
    """造一台"跑到一半"的机器：A done / B 在飞 / C pending + 一次回炉单。"""
    sm = DAGStateMachine(_DAG, default_rework_budget=2)
    sm.start()
    sm.transition(DAGEvent(EV_START, "A"))
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    sm.transition(DAGEvent(EV_START, "B"))
    sm.transition(DAGEvent(EV_CHECKER_FAIL, "B"))
    return sm


class TestSnapshotRoundTrip:
    def test_to_dict_json_serializable(self):
        sm = _wound_machine()
        d = sm.to_dict()
        assert json.loads(json.dumps(d, ensure_ascii=False)) == d  # 纯数据, 可 JSON

    def test_from_dict_restores_exact_state(self):
        sm = _wound_machine()
        before = (sm.states(), sm.tickets(), sm.transition_count(), sm.ready_nodes())
        restored = DAGStateMachine.from_dict(json.loads(json.dumps(sm.to_dict())))
        after = (restored.states(), restored.tickets(), restored.transition_count(), restored.ready_nodes())
        assert after == before

    def test_restored_can_continue(self):
        sm = _wound_machine()
        restored = DAGStateMachine.from_dict(sm.to_dict())
        # 恢复后可继续迁移: B 回炉完成 → C 就绪
        restored.transition(DAGEvent("rework_done", "B"))
        assert restored.state("B") == "done"
        assert "C" in restored.ready_nodes()

    def test_from_dict_restores_topology_and_cascade(self):
        """回归真 bug: from_dict 曾只用 nodes 重建, 丢了 up/down 拓扑 ——
        states 看着对, 但一旦触发 _cascade_skip 下游行为全错。
        守卫: 恢复后拓扑必须逐字一致, 且级联失败行为与原机器一致。
        """
        diamond = {"nodes": [
            {"label": "A"}, {"label": "B", "depends": ["A"]},
            {"label": "C", "depends": ["A"]}, {"label": "D", "depends": ["B", "C"]},
        ]}

        def wound():
            sm = DAGStateMachine(diamond)
            sm.transition(DAGEvent(EV_START, "A"))
            sm.transition(DAGEvent(EV_NODE_DONE, "A"))
            sm.transition(DAGEvent(EV_START, "B"))
            sm.transition(DAGEvent(EV_CHECKER_FAIL, "B"))
            return sm

        orig = wound()
        restored = DAGStateMachine.from_dict(orig.to_dict())
        assert restored._up == orig._up, "恢复机器上游拓扑丢失"
        assert restored._down == orig._down, "恢复机器下游拓扑丢失"
        # 行为对比: B 硬失败 → 下游 D 必须级联 SKIPPED（这需要真拓扑）
        orig.transition(DAGEvent("node_failed", "B"))
        restored.transition(DAGEvent("node_failed", "B"))
        assert restored.state("D") == "skipped"
        assert restored.states() == orig.states()

    def test_from_dict_rejects_garbage(self):
        with pytest.raises(ValueError):
            DAGStateMachine.from_dict({"version": 1})
        with pytest.raises(ValueError):
            DAGStateMachine.from_dict("not a dict")


class TestDiskBoundary:
    def test_save_then_load(self, tmp_path):
        sm = _wound_machine()
        assert snap.save(sm, "run-1", base_dir=tmp_path) is True
        p = tmp_path / "run-1" / "dag_sm.json"
        assert p.exists()
        restored = snap.load("run-1", base_dir=tmp_path)
        assert restored is not None
        assert restored.states() == sm.states()

    def test_load_missing_returns_none(self, tmp_path):
        assert snap.load("no-such-run", base_dir=tmp_path) is None

    def test_load_corrupt_returns_none(self, tmp_path):
        p = tmp_path / "run-x" / "dag_sm.json"
        p.parent.mkdir(parents=True)
        p.write_text("{broken json", encoding="utf-8")
        assert snap.load("run-x", base_dir=tmp_path) is None

    def test_load_wrong_version_returns_none(self, tmp_path):
        p = tmp_path / "run-v" / "dag_sm.json"
        p.parent.mkdir(parents=True)
        p.write_text(json.dumps({"version": 99, "dag": {}, "states": {}}), encoding="utf-8")
        assert snap.load("run-v", base_dir=tmp_path) is None

    def test_atomic_write_no_tmp_leftover(self, tmp_path):
        sm = _wound_machine()
        snap.save(sm, "run-a", base_dir=tmp_path)
        leftovers = list((tmp_path / "run-a").glob("*.tmp"))
        assert leftovers == []


class TestDoneVerifiedSeparation:
    """功能⑥: DONE（做完）与 VERIFIED（验过）分离, 纯加法不改默认流程。"""

    def test_verified_upgrades_done(self):
        sm = DAGStateMachine(_DAG)
        sm.start()
        sm.transition(DAGEvent(EV_START, "A"))
        sm.transition(DAGEvent(EV_NODE_DONE, "A"))
        assert sm.state("A") == DONE
        sm.transition(DAGEvent(EV_VERIFIED, "A"))
        assert sm.state("A") == VERIFIED

    def test_verified_rejects_unfinished_node(self):
        sm = DAGStateMachine(_DAG)
        sm.start()
        # A 还 READY/RUNNING, 没 DONE → verified 须拒绝（防跳步）
        with pytest.raises(ValueError):
            sm.transition(DAGEvent(EV_VERIFIED, "A"))

    def test_verified_is_terminal_and_idempotent(self):
        sm = DAGStateMachine(_DAG)
        sm.start()
        sm.transition(DAGEvent(EV_START, "A"))
        sm.transition(DAGEvent(EV_NODE_DONE, "A"))
        sm.transition(DAGEvent(EV_VERIFIED, "A"))
        before = sm.transition_count()
        # 重复 verified no-op
        sm.transition(DAGEvent(EV_VERIFIED, "A"))
        assert sm.state("A") == VERIFIED
        assert sm.transition_count() == before

    def test_existing_done_flow_unchanged(self):
        """默认流程: node_done 后仍是 DONE（不被自动升级）——零行为变化。"""
        sm = DAGStateMachine(_DAG)
        sm.start()
        sm.transition(DAGEvent(EV_START, "A"))
        sm.transition(DAGEvent(EV_NODE_DONE, "A"))
        assert sm.state("A") == DONE
        assert "B" in sm.ready_nodes()  # 下游照常就绪


class TestRedLine:
    def test_core_machine_has_no_disk_import(self):
        """状态机核心不得 import 磁盘模块/pathlib 或做文件写（设计红线）。

        只查真正的 import 语句与写盘调用, 不查注释/文档字符串里提到的模块名。
        """
        import ast
        import inspect
        from core.multi_agent_v2.orchestration import state_machine as core
        src = inspect.getsource(core)
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name != "state_machine_snapshot"
                    assert a.name != "pathlib"
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "state_machine_snapshot" not in mod
                assert mod != "pathlib"
        # 真实写盘调用（排除注释/字符串）：源码里不应出现 .write_text(/.write( 调用
        assert ".write_text(" not in src and "write_bytes(" not in src
