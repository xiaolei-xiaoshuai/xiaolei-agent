"""回归守卫: DAG 快照 reader 端 union 兜底（2026-12-06 8001 监控 tab 全空现场, C1）.

## 现场

监控服务泄漏了 hermetic 测试 env（ps eww 实证）:
  - XIAOLEI_TEST_MODE=1
  - XIAOLEI_STATE_DIR=/tmp/xiaolei_test_state_hovs557k
  - XIAOLEI_DAG_SNAPSHOTS_DIR=/tmp/xiaolei_test_state_hovs557k/workflow_runs（无数据）
  - XIAOLEI_DAG_MONITOR_BASE=http://127.0.0.1:9999

reader 端（dag_state_view / list_dag_sm_snapshots / get_dag_sm_snapshot /
WS 磁盘桥）旧实现只读 dag_snapshots_dir()（= XIAOLEI_DAG_SNAPSHOTS_DIR 覆盖），
那个 /tmp 目录无数据 → 快照 API 恒 has_data=false，监控 tab 全空；
而 CLI 写端（无泄漏 env）把快照落到真实 ~/.xiaolei/workflow_runs → 两端劈叉。

## 修法（reader union 兜底, writer 语义不变）

state_machine_snapshot.snapshot_search_dirs():
  - 无 XIAOLEI_DAG_SNAPSHOTS_DIR 覆盖 → [默认目录]（~/.xiaolei/workflow_runs）;
  - hermetic（XIAOLEI_STATE_DIR 已设 = conftest 沙盒标记）→ 仅 [override]，
    **绝不读生产目录**（既有「空目录 → has_data=False」hermetic 断言不破、零生产泄漏）;
  - 非 hermetic + override 有 */dag_sm.json 数据 → 仅 [override]（正常隔离部署不变）;
  - 非 hermetic + override 无数据（空/不存在）→ [override, 默认] union
    （override 优先, run_id 去重）+ 进程级一次性 WARNING。

find_snapshot(run_id, base_dir=None):
  - base_dir=None（reader）→ 按 search_dirs union 找, override 优先;
  - 显式 base_dir（writer / 崩溃恢复 load()）→ 只查那一个目录, 不参与 union。

api/extensions.py 三个 reader 切到 union 搜索（_latest_dag_sm_snapshot /
list_dag_sm_snapshots / get_dag_sm_snapshot）。

守卫点（行为, hermetic 隔离）:
  - hermetic: override 被搜, 生产默认目录不被搜（回归不破）;
  - 非 hermetic: override 空 + 默认有数据 → union 读到默认;
  - 非 hermetic: override 有数据 → 不 union, 同 run_id 两侧都有时 override 优先;
  - 无 override → 只搜默认;
  - find_snapshot 显式 base_dir 不参与 union; 两侧无该 run → None;
  - get_dag_sm_snapshot / list_dag_sm_snapshots / _latest_dag_sm_snapshot 经 union 读到数据。
"""
from __future__ import annotations

import json

from core.multi_agent_v2.orchestration import state_machine_snapshot as snap


def _write_sm(directory, run_id: str, node_states=None) -> None:
    """直接落 dag_sm.json（version=1 最小 schema），不依赖 DAGStateMachine 实例。"""
    d = directory / run_id
    d.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "dag": {"nodes": ["A", "B"], "up": {"B": ["A"]}, "down": {"A": ["B"]}},
        "states": node_states or {"A": "done", "B": "done"},
        "roles": {}, "budget": {}, "tickets": {}, "arbitrations": {},
        "budget_view": {}, "default_budget": 1, "transition_count": 0,
        "max_transitions": 0,
    }
    (d / "dag_sm.json").write_text(json.dumps(payload, ensure_ascii=False),
                                   encoding="utf-8")


# ── 环境助手：切到「非 hermetic 生产」口径（去掉 conftest 的沙盒标记）──
def _make_production_like(monkeypatch, ovr_dir, default_dir):
    """非 hermetic：del XIAOLEI_STATE_DIR；override→ovr_dir；默认目录 monkeypatch→default_dir。"""
    monkeypatch.delenv("XIAOLEI_STATE_DIR", raising=False)
    monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)
    if ovr_dir is None:
        monkeypatch.delenv("XIAOLEI_DAG_SNAPSHOTS_DIR", raising=False)
    else:
        monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(ovr_dir))
    monkeypatch.setattr(snap, "_default_snapshots_dir", lambda: default_dir)
    snap._reset_union_warned()


# ── 1. 无 override → 只搜默认目录 ─────────────────────────────────────
def test_no_override_searches_default_only(monkeypatch, tmp_path):
    _make_production_like(monkeypatch, ovr_dir=None, default_dir=tmp_path / "default")
    dirs = snap.snapshot_search_dirs()
    assert dirs == [tmp_path / "default"]


# ── 2. hermetic（XIAOLEI_STATE_DIR 已设）→ 仅 override, 绝不碰生产默认 ──
def test_hermetic_override_only_no_production_leak(monkeypatch, tmp_path):
    ovr = tmp_path / "ovr"
    ovr.mkdir()
    default = tmp_path / "default"
    _write_sm(default, "prod-run")  # 生产默认目录里有数据（模拟真实 ~ 目录）

    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(ovr))
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "state"))  # hermetic 标记
    monkeypatch.setattr(snap, "_default_snapshots_dir", lambda: default)
    snap._reset_union_warned()

    dirs = snap.snapshot_search_dirs()
    # hermetic：只 override, 不 union 进生产默认目录（零泄漏回归不破）
    assert dirs == [ovr]


# ── 3. 非 hermetic + override 空 + 默认有数据 → union 读到默认 ──────────
def test_production_empty_override_unions_default(monkeypatch, tmp_path):
    ovr = tmp_path / "ovr_empty"
    ovr.mkdir()  # 空 override（模拟泄漏测试 env 指向的空 /tmp 目录）
    default = tmp_path / "default"
    _write_sm(default, "cli-run")  # CLI 写端落在真实默认目录

    _make_production_like(monkeypatch, ovr_dir=ovr, default_dir=default)
    dirs = snap.snapshot_search_dirs()
    # union：override 优先, 默认兜底
    assert dirs == [ovr, default]

    p = snap.find_snapshot("cli-run")
    assert p is not None, "union 兜底后必须能读到 CLI 写进默认目录的快照"
    assert str(p).startswith(str(default))


# ── 4. 非 hermetic + override 有数据 → 不 union, 只 override ────────────
def test_production_override_with_data_no_union(monkeypatch, tmp_path):
    ovr = tmp_path / "ovr_data"
    default = tmp_path / "default"
    _write_sm(ovr, "ovr-run")
    _write_sm(default, "default-run")  # 默认也有数据, 但 override 有 → 不 union

    _make_production_like(monkeypatch, ovr_dir=ovr, default_dir=default)
    dirs = snap.snapshot_search_dirs()
    assert dirs == [ovr]
    # 同 run 两侧都有时 override 优先
    _write_sm(default, "ovr-run")
    p = snap.find_snapshot("ovr-run")
    assert str(p).startswith(str(ovr)), "override 优先于默认目录"


# ── 5. find_snapshot：显式 base_dir 不参与 union；两侧无该 run → None ─────
def test_find_snapshot_base_dir_bypasses_union(monkeypatch, tmp_path):
    ovr = tmp_path / "ovr"
    ovr.mkdir()
    default = tmp_path / "default"
    _write_sm(default, "only-default")

    _make_production_like(monkeypatch, ovr_dir=ovr, default_dir=default)
    # 显式 base_dir=ovr（空）→ 只查 ovr, 不 union → 找不到 default 里的 run
    p = snap.find_snapshot("only-default", base_dir=ovr)
    assert p is None, "显式 base_dir 不应参与 union 兜底"

    # reader 路径（base_dir=None）union → 找得到
    assert snap.find_snapshot("only-default") is not None
    # 两侧都没有的 run → None（404 语义不变）
    assert snap.find_snapshot("ghost-run") is None


# ── 6. get_dag_sm_snapshot 经 union 读到默认目录数据（API reader）───────
def test_get_dag_sm_snapshot_union_reads_default(monkeypatch, tmp_path):
    from api import extensions

    ovr = tmp_path / "ovr_empty"
    ovr.mkdir()
    default = tmp_path / "default"
    _write_sm(default, "cli-run", node_states={"A": "running", "B": "pending"})

    _make_production_like(monkeypatch, ovr_dir=ovr, default_dir=default)
    snap = extensions.get_dag_sm_snapshot("cli-run")
    assert snap is not None, "API get_dag_sm_snapshot 必须经 union 读到默认目录快照"
    assert snap["run_id"] == "cli-run"
    assert snap["data"]["states"]["A"] == "running"
    assert extensions.get_dag_sm_snapshot("ghost") is None


# ── 7. list_dag_sm_snapshots 经 union 读到数据, 去重 + note ─────────────
def test_list_dag_sm_snapshots_union_dedupe(monkeypatch, tmp_path):
    from api import extensions

    ovr = tmp_path / "ovr"
    ovr.mkdir()
    default = tmp_path / "default"
    _write_sm(default, "shared-run")   # 默认有
    _write_sm(default, "default-only")  # 默认独有

    _make_production_like(monkeypatch, ovr_dir=ovr, default_dir=default)
    lst = extensions.list_dag_sm_snapshots()
    assert lst["has_data"] is True
    ids = [s["run_id"] for s in lst["snapshots"]]
    assert "shared-run" in ids and "default-only" in ids
    # 非 hermetic override 空 → union note 提示
    assert "union" in lst["note"].lower() or "默认" in lst["note"]


# ── 8. _latest_dag_sm_snapshot 经 union 取最新（跨目录 mtime）──────────
def test_latest_dag_sm_snapshot_union_picks_newest(monkeypatch, tmp_path):
    from api import extensions

    ovr = tmp_path / "ovr_empty"
    ovr.mkdir()
    default = tmp_path / "default"
    _write_sm(default, "old-run")
    _write_sm(default, "new-run")
    # new-run 的 mtime 更新
    import os
    import time
    new_p = default / "new-run" / "dag_sm.json"
    os.utime(new_p, (time.time() + 10, time.time() + 10))

    _make_production_like(monkeypatch, ovr_dir=ovr, default_dir=default)
    best = extensions._latest_dag_sm_snapshot()
    assert best is not None
    assert best["run_id"] == "new-run", "union 后应取跨目录 mtime 最新一份"


# ── 9. union WARNING 进程级一次性 + 可复位 ─────────────────────────────
def test_union_warning_oneshot_and_reset(monkeypatch, tmp_path, caplog):
    import logging

    ovr = tmp_path / "ovr_empty"
    ovr.mkdir()
    default = tmp_path / "default"
    _write_sm(default, "r1")
    _write_sm(default, "r2")

    _make_production_like(monkeypatch, ovr_dir=ovr, default_dir=default)
    with caplog.at_level(logging.WARNING, logger="core.multi_agent_v2.orchestration.state_machine_snapshot"):
        snap.snapshot_search_dirs()  # 首次 → WARNING
        snap.snapshot_search_dirs()   # 第二次 → 不重复
    warned = [r for r in caplog.records if "union" in r.message or "回退" in r.message]
    assert len(warned) == 1, f"union WARNING 应进程级一次性, 实际 {len(warned)} 条"
    # 复位后再次触发仍会告警（测试可重置）
    snap._reset_union_warned()
    assert not snap._union_warned
