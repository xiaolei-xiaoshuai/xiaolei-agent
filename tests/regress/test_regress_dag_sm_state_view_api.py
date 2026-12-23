# tests/regress/test_regress_dag_sm_state_view_api.py
"""回归守卫: DAG 状态机实时视图端点 /extensions/dag-state（2026-11-18）。

根因/理由: 第三期功能（仲裁台账 / 预算视图 / QUEUED）只在状态机内部态里,
外部（网页看板 / 侧栏）拿不到 —— 状态机跑在 API 进程里, 却没有只读取数腿,
「单独开个网页看状态」的需求落不了地。

修法（api/extensions.py + api/routes/session_adapter.py）:
- extensions.dag_state_view(): live 优先（本进程活动状态机, 真实内部态）,
  无活动机 → 回落磁盘最新 dag_sm.json（静态, note 标注落盘时间）;
  两者都无 → has_data=False + note（降级不抛）;
- source 字段如实标注 live/snapshot, 不假装实时;
- 薄路由 GET /extensions/dag-state 直接复用该函数（单数据源, 不造第二份）。

风格: _hermetic_environment 重定向 state_dir()（生产 ~/.xiaolei 不碰）;
不真起 FastAPI app（薄路由是纯函数, 直接调用断言）。
"""
import json

import core.paths
from api import extensions
from api.routes import session_adapter
from core.multi_agent_v2.orchestration import state_machine as sm_mod

_DAG = {"nodes": [{"label": "A"}, {"label": "B", "depends": ["A"]}]}


def _write_snapshot(run_id: str, snap: dict) -> None:
    d = core.paths.state_dir() / "workflow_runs" / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "dag_sm.json").write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")


def test_no_machine_no_snapshot_degrades(_hermetic_environment, monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    sm_mod.reset_dag_state_machine()
    out = extensions.dag_state_view()
    assert out["has_data"] is False
    assert out["source"] == ""
    assert out["note"], "无数据必须给 note 说明原因（前端空态提示）"
    assert out["states"] == {} and out["queued"] == []


def test_live_machine_exposes_third_phase_state(_hermetic_environment, monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    sm = sm_mod.DAGStateMachine(_DAG)
    sm_mod.set_dag_state_machine(sm)
    try:
        sm.transition(sm_mod.DAGEvent(sm_mod.EV_BUDGET_BLOCK, "A",
                                      {"budget_total": 4, "budget_remaining": 0}))
        sm.transition(sm_mod.DAGEvent(sm_mod.EV_ARBITRATED, "B",
                                      {"decision": "interrupt_peer"}))
        out = extensions.dag_state_view()
        assert out["has_data"] is True
        assert out["source"] == "live", "有活动状态机时必须标 live"
        assert out["states"]["A"] == sm_mod.QUEUED
        assert out["queued"] == ["A"]
        assert out["arbitrations"]["B"]["decision"] == "interrupt_peer"
        assert out["budget_view"]["budget_total"] == 4
        assert out["roles"]["A"] == sm_mod.ROLE_EXECUTOR
    finally:
        sm_mod.reset_dag_state_machine()


def test_snapshot_fallback_when_no_live_machine(_hermetic_environment, monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    sm_mod.reset_dag_state_machine()
    sm = sm_mod.DAGStateMachine(_DAG)
    sm.transition(sm_mod.DAGEvent(sm_mod.EV_BUDGET_BLOCK, "A", {"in_flight": 1}))
    _write_snapshot("run-abc", sm.to_dict())

    out = extensions.dag_state_view()
    assert out["has_data"] is True
    assert out["source"] == "snapshot"
    assert out["run_id"] == "run-abc"
    assert out["states"]["A"] == sm_mod.QUEUED
    assert out["budget_view"]["in_flight"] == 1
    assert "非实时" in out["note"], "静态快照必须如实标注, 不得假装实时"


def test_live_wins_over_snapshot(_hermetic_environment, monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    _write_snapshot("run-old", sm_mod.DAGStateMachine(_DAG).to_dict())
    sm = sm_mod.DAGStateMachine(_DAG)
    sm_mod.set_dag_state_machine(sm)
    try:
        out = extensions.dag_state_view()
        assert out["source"] == "live"
    finally:
        sm_mod.reset_dag_state_machine()


def test_bad_snapshot_ignored(_hermetic_environment, monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    sm_mod.reset_dag_state_machine()
    d = core.paths.state_dir() / "workflow_runs" / "run-bad"
    d.mkdir(parents=True, exist_ok=True)
    (d / "dag_sm.json").write_text("{ not json", encoding="utf-8")
    out = extensions.dag_state_view()
    assert out["has_data"] is False
    assert out["note"], "坏快照必须降级为 note, 不抛"


def test_route_reuses_single_source(monkeypatch):
    fake = {"has_data": True, "source": "live", "states": {"A": "running"}}
    monkeypatch.setattr(extensions, "dag_state_view", lambda: fake)
    assert session_adapter.extensions_dag_state() == fake