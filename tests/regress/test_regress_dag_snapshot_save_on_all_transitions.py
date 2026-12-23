"""回归守卫: DAG 状态机快照在所有终态转移后落盘 (C2, 2026-12-06)。

## 现场

监控页执行期看不见节点状态、只在编排结束前才首次出现节点：
  - 节点起跑 (RUNNING) 不落快照 → 监控页「运行中」缺失
  - 节点终态 (DONE/FAILED/NEEDS_REWORK/AWAITING_PEER) 不落快照 → 监控页全空
  - repair_peer 唤醒回炉后的终态不落快照 → 监控页停在旧态

## 修法 (orchestrator.py C2, 7 处插槽)

`_save_dag_sm_snapshot_if_enabled(_dag_node_label/_lbl)` 单一来源入口，在
每条终态/过渡路径后落盘:
  1. 节点起跑 → hook_node_start + save
  2. 节点成功 → hook_node_done + save
  3. 节点契约/验证失败 → hook_checker_fail + save
  4. 节点硬失败 → hook_node_failed + save
  5. 节点异常 → hook_node_failed + save
  6. 节点超时 → hook_node_done/hook_node_failed + save
  7. 进入 standby → hook_await_peers (守护) + save
  8. repair_peer 自修 → hook_rework_done/checker_fail/node_failed + save

守卫点: 每条路径调用后，tmp 目录下的 dag_sm.json 必须存在且状态与预期一致。
"""

from __future__ import annotations

import json
import os

from core.multi_agent_v2.orchestration import exec_context
from core.multi_agent_v2.orchestration import state_machine as sm
from core.multi_agent_v2.orchestration import state_machine_snapshot as snap
from core.multi_agent_v2.orchestration.orchestrator import (
    _save_dag_sm_snapshot_if_enabled,
)

_NODES = [
    {"label": "n_start", "role": "executor"},
    {"label": "n_done", "role": "executor"},
    {"label": "n_fail", "role": "executor"},
    {"label": "n_await", "role": "executor"},
]


def _build_machine(tmp_path, monkeypatch, run_id: str = "run-c2") -> str:
    """把快照根重定向到 tmp_path，建机并设 run_id，返回快照文件路径。"""
    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(tmp_path))
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")  # C2 守卫需启用状态机门控
    snap._reset_union_warned()
    exec_context.set_run_id(run_id)
    sm.reset_dag_state_machine()
    sm.build_and_arm({"nodes": _NODES, "edges": []})
    return str(tmp_path / run_id / "dag_sm.json")


def _read_state(snap_path: str) -> dict:
    with open(snap_path, encoding="utf-8") as f:
        return json.load(f)["states"]


# ── 1. 节点起跑 → RUNNING + 快照落盘 ──────────────────────────────────
def test_snapshot_saved_on_node_start(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_start")
    _save_dag_sm_snapshot_if_enabled("n_start")
    assert os.path.isfile(sp), "节点起跑后必须落盘 dag_sm.json"
    assert _read_state(sp)["n_start"] == "running"


# ── 2. 节点成功 → DONE + 快照落盘 ─────────────────────────────────────
def test_snapshot_saved_on_node_done(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_done")
    sm.hook_node_done("n_done")
    _save_dag_sm_snapshot_if_enabled("n_done")
    assert _read_state(sp)["n_done"] == "done"


# ── 3. 节点硬失败 → FAILED + 快照落盘 ─────────────────────────────────
def test_snapshot_saved_on_node_failed(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_fail")
    sm.hook_node_failed("n_fail")
    _save_dag_sm_snapshot_if_enabled("n_fail")
    assert _read_state(sp)["n_fail"] == "failed"


# ── 4. 节点契约/验证失败 → NEEDS_REWORK + 快照落盘 ────────────────────
def test_snapshot_saved_on_checker_fail(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_fail")
    sm.hook_checker_fail("n_fail", {"exit_reason": "quality_check_failed"})
    _save_dag_sm_snapshot_if_enabled("n_fail")
    assert _read_state(sp)["n_fail"] == "needs_rework"


# ── 5. 进入 standby → AWAITING_PEER (DONE 基础上) + 快照落盘 ─────────
def test_snapshot_saved_on_standby_await_peers(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_await")
    sm.hook_node_done("n_await")
    # C2 Edit 6: standby 前喂 hook_await_peers，DONE → AWAITING_PEER
    sm.hook_await_peers("n_await")
    _save_dag_sm_snapshot_if_enabled("n_await")
    assert _read_state(sp)["n_await"] == "awaiting_peer"


# ── 6. hook_await_peers 在 NEEDS_REWORK 态抛 ValueError，不得崩溃 ──
def test_await_peers_on_needs_rework_does_not_crash(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_fail")
    sm.hook_checker_fail("n_fail", {"exit_reason": "quality_check_failed"})
    # C2 Edit 6: orchestrator standby 路径把 hook_await_peers 包在 try/except 里。
    # NEEDS_REWORK 态的 raw hook 会抛 ValueError，被吞掉，状态保持 needs_rework，
    # 之后的 save 仍须正常落盘。
    try:
        sm.hook_await_peers("n_fail")
    except ValueError:
        pass
    _save_dag_sm_snapshot_if_enabled("n_fail")
    assert os.path.isfile(sp)
    assert _read_state(sp)["n_fail"] == "needs_rework"


# ── 7. repair_peer 自修成功 → hook_rework_done + 快照落盘 ────────────
def test_snapshot_saved_on_repair_rework_done(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_fail")
    sm.hook_checker_fail("n_fail", {"exit_reason": "quality_check_failed"})
    # C2 Edit 7: repair_peer 成功 → hook_rework_done: NEEDS_REWORK → DONE
    sm.hook_rework_done("n_fail")
    _save_dag_sm_snapshot_if_enabled("n_fail")
    assert _read_state(sp)["n_fail"] == "done"


# ── 8. repair_peer 自修失败 → hook_checker_fail / node_failed + 落盘 ─
def test_snapshot_saved_on_repair_fail(monkeypatch, tmp_path):
    sp = _build_machine(tmp_path, monkeypatch)
    sm.hook_node_start("n_fail")
    sm.hook_checker_fail("n_fail", {"exit_reason": "quality_check_failed"})
    # C2 Edit 7: repair_peer 走非 REWORK 失败 → hook_node_failed
    sm.hook_node_failed("n_fail")
    _save_dag_sm_snapshot_if_enabled("n_fail")
    assert _read_state(sp)["n_fail"] == "failed"


# ── 9. 无 run_id 时不落盘，不崩溃 ─────────────────────────────────────
def test_no_run_id_no_crash(monkeypatch, tmp_path):
    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(tmp_path))
    snap._reset_union_warned()
    sm.reset_dag_state_machine()
    sm.build_and_arm({"nodes": _NODES, "edges": []})
    exec_context.set_run_id("")
    sm.hook_node_start("n_start")
    # current_run_id 为空 → _save_dag_sm_snapshot_if_enabled 直接返回，不落盘也不抛
    assert _save_dag_sm_snapshot_if_enabled("n_start") is None
