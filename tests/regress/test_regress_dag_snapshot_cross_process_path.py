"""回归守卫: DAG 快照目录跨进程一致 (2026-11-21 国际象棋监控页现场)。

## 现场

- CLI 进程（写快照）: 无 XIAOLEI_STATE_DIR 覆盖 → state_machine_snapshot 把
  dag_sm.json 写到真实 ~/.xiaolei/workflow_runs/<run>/。
- API 服务进程（读快照, Electron 拉起, PID 59136）: 泄漏了测试 env
  XIAOLEI_STATE_DIR=/var/folders/.../xiaolei_test_state_* + XIAOLEI_TEST_MODE=1
  → api/extensions.py 用 state_dir()/workflow_runs 去临时目录读 → 404
  → 监控页显示"暂无 DAG 数据"，虽 WS 已连接、snapshot 实际存在。

## 修法

引入单一来源 dag_snapshots_dir()（state_machine_snapshot.py）:
  - 默认 ~/.xiaolei/workflow_runs，**刻意不读** XIAOLEI_STATE_DIR；
  - 专用覆盖 XIAOLEI_DAG_SNAPSHOTS_DIR 供测试隔离（conftest 设置）。
writer 与三个 reader（_latest_dag_sm_snapshot / list_dag_sm_snapshots /
get_dag_sm_snapshot）全部改用它，读写两端永不分叉。

守卫点:
  - dag_snapshots_dir 默认路径不随 XIAOLEI_STATE_DIR 漂移；
  - XIAOLEI_DAG_SNAPSHOTS_DIR 覆盖生效；
  - 三个 reader 都不再拼 state_dir()/workflow_runs（源码守卫 + 行为守卫）；
  - 泄漏 XIAOLEI_STATE_DIR 时仍能按 runId 读到快照（事故复现）。
"""
from __future__ import annotations

import json


def _write_snapshot(directory, run_id: str) -> None:
    d = directory / run_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "dag_sm.json").write_text(
        json.dumps({"version": 1, "dag": {"nodes": ["A"], "up": {}, "down": {}},
                    "states": {"A": "ready"}, "roles": {}, "budget": {},
                    "tickets": {}, "arbitrations": {}, "budget_view": {},
                    "default_budget": 1, "transition_count": 0,
                    "max_transitions": 0}, ensure_ascii=False),
        encoding="utf-8",
    )


class TestCanonicalPath:
    def test_default_ignores_state_dir_override(self, monkeypatch, tmp_path):
        from core.multi_agent_v2.orchestration.state_machine_snapshot import (
            dag_snapshots_dir,
        )

        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "generic_state"))
        monkeypatch.delenv("XIAOLEI_DAG_SNAPSHOTS_DIR", raising=False)
        assert ".xiaolei" in str(dag_snapshots_dir()), \
            "默认 DAG 快照目录不能随 XIAOLEI_STATE_DIR 漂到临时目录"

    def test_dedicated_override_wins(self, monkeypatch, tmp_path):
        from core.multi_agent_v2.orchestration.state_machine_snapshot import (
            dag_snapshots_dir,
        )

        custom = tmp_path / "dag_snaps"
        monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(custom))
        assert dag_snapshots_dir() == custom


class TestReadersUseCanonicalPath:
    def test_snapshot_readable_despite_leaked_state_dir(self, monkeypatch, tmp_path):
        """事故复现: XIAOLEI_STATE_DIR 指向空临时目录, 快照在专用目录 → 仍可读。"""
        from api import extensions
        from core.multi_agent_v2.orchestration import state_machine as sm_mod

        sm_mod.reset_dag_state_machine()
        dag_dir = tmp_path / "canonical_dag"
        monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(dag_dir))
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "leaked_empty"))
        _write_snapshot(dag_dir, "run-xyz")

        snap = extensions.get_dag_sm_snapshot("run-xyz")
        assert snap is not None, "按 runId 必须能跨 state_dir 差异读到快照"
        assert snap["data"]["dag"]["nodes"] == ["A"]

        v = extensions.dag_state_view()
        assert v["has_data"] is True and v["source"] == "snapshot"
        assert v["run_id"] == "run-xyz"

        lst = extensions.list_dag_sm_snapshots()
        assert lst["has_data"] is True
        assert any(s["run_id"] == "run-xyz" for s in lst["snapshots"])

    def test_readers_source_no_state_dir_workflow_runs(self):
        """源码守卫: DAG 快照 reader 不得再拼 state_dir()/workflow_runs。

        迁移（2026-12-06 C1 reader union 兜底）：旧断言「必须用 dag_snapshots_dir
        helper」→ 现三个 reader 走 union 搜索 helper（snapshot_search_dirs /
        find_snapshot，内部仍单一来源于 state_machine_snapshot 的目录约定），
        语义换防：helper 名迁移 + 旧的 state_dir 拼接永不再回来。
        """
        import inspect

        from api import extensions

        for fn in (extensions._latest_dag_sm_snapshot,
                   extensions.list_dag_sm_snapshots,
                   extensions.get_dag_sm_snapshot):
            src = inspect.getsource(fn)
            assert ("snapshot_search_dirs" in src or "find_snapshot" in src), \
                f"{fn.__name__} 没有走统一快照搜索 helper (state_machine_snapshot)"
            assert 'state_dir() / "workflow_runs"' not in src, \
                f"{fn.__name__} 仍在用旧的 state_dir()/workflow_runs 路径"
