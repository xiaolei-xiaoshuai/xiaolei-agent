"""回归守卫: spec 跨轮 diff 与快照冻结 (2026-12-04 P0)。

来源: 做/质检失衡与规格逃逸 — 任务书规格不是一等公民，agent 可在跨轮
中悄悄砍掉/篡改 spec token，各门只查各自对象 → 假绿收尾。

修法 (middleware.py + react_core.py):
  - build_spec_snapshot 冻结用户原始任务文本，带 spec_hash (sha256 内容哈希);
  - spec_diff(prev, curr) 比较两轮快照 → {added, removed, changed};
  - react_core 入口保留上轮快照到 ctx._spec_snapshot_prev，本轮 diff 后若
    removed/changed 非空 → 注入 forced_instructions 提醒回头核对，禁止擅自裁剪。
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    build_spec_snapshot,
    spec_diff,
    spec_trim_signal,
)


S7_TASK = "实现 uv_task.py：list/check/run 子命令。run <name> --dry 只打印命令不真跑。"
S7_TASK_TAMPERED = "实现 uv_task.py：list/check 子命令。"  # --dry 被砍


class TestSpecHash:
    """spec_hash: 内容哈希，检测 spec 被篡改/砍掉。"""

    def test_hash_deterministic(self):
        snap = build_spec_snapshot(S7_TASK)
        assert build_spec_snapshot(S7_TASK)["spec_hash"] == snap["spec_hash"]

    def test_hash_changes_when_items_sand(self):
        a = build_spec_snapshot(S7_TASK)
        b = build_spec_snapshot(S7_TASK_TAMPERED)
        assert a["spec_hash"] != b["spec_hash"], "砍掉 --dry 必须改 hash"

    def test_hash_absent_for_empty(self):
        assert build_spec_snapshot("")["spec_hash"] == build_spec_snapshot("")["spec_hash"]


class TestSpecDiff:
    """spec_diff: 两轮快照比较，返回 {added, removed, changed}。"""

    def test_detects_removed_token(self):
        prev = build_spec_snapshot(S7_TASK)          # 含 --dry
        curr = build_spec_snapshot(S7_TASK_TAMPERED)  # --dry 被砍
        d = spec_diff(prev, curr)
        assert "--dry" in d["removed"], f"必须检出 removed --dry, got {d}"
        assert d["added"] == []

    def test_detects_added_token(self):
        prev = build_spec_snapshot(S7_TASK_TAMPERED)
        curr = build_spec_snapshot(S7_TASK)  # 新增 --dry
        d = spec_diff(prev, curr)
        assert "--dry" in d["added"], f"必须检出 added --dry, got {d}"
        assert d["removed"] == []

    def test_detects_changed_raw(self):
        prev = build_spec_snapshot("写一份部署说明。")
        curr = build_spec_snapshot("写一份运维部署说明。")  # raw 被改
        d = spec_diff(prev, curr)
        assert d["changed"] == ["spec_hash"], f"raw 内容改必须标 changed, got {d}"

    def test_none_prev_no_misfire(self):
        """首次 run 时 prev 为 None，不误杀（不应有 removed/changed；added 是初始 spec，允许非空）。"""
        curr = build_spec_snapshot(S7_TASK)
        d = spec_diff(None, curr)
        assert d["removed"] == []
        assert d["changed"] == []

    def test_none_curr_safe(self):
        """curr 为 None：把上轮全部 items 当 removed（视为被砍），不误报 added/changed。"""
        prev = build_spec_snapshot(S7_TASK)
        d = spec_diff(prev, None)
        assert d["removed"] == ["--dry"]
        assert d["added"] == []
        assert d["changed"] == []


class TestReactCoreSpecSnapshotPrev:
    """react_core 入口: 保留上轮快照到 ctx._spec_snapshot_prev，构建新快照。"""

    def test_run_react_saves_prev_and_builds_new(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/react_core.py",
                   encoding="utf-8").read()
        assert "_spec_snapshot_prev" in src, "必须保留上轮快照供跨轮 diff"
        assert "spec_diff(getattr(ctx, \"_spec_snapshot_prev\", None), ctx.spec_snapshot)" in src, \
            "必须对比两轮快照"

    def test_removed_or_changed_injects_forced_instructions(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/react_core.py",
                   encoding="utf-8").read()
        assert "_spec_diff[\"removed\"] or _spec_diff[\"changed\"]" in src, \
            "removed/changed 非空才注入提醒"
        assert "【spec 跨轮变更提醒】" in src, "注入的提醒必须点名规格变更"
        assert "不要擅自裁剪需求" in src, "必须禁止擅自裁剪"


class TestSpecTrimSignalStillWorks:
    """确定性门: 自我合理化 + token 缺席 → 判 FAIL（与 diff 互补，不误杀正常表述）。"""

    def test_detects_s7_cut(self):
        snap = build_spec_snapshot(S7_TASK)
        deliverable = ("设计来源：先出基础版再迭代，仅 list/run 为最小核心。"
                       "def main(): parse argv[1]; cmd_run: subprocess.run(...)").lower()
        verdict = spec_trim_signal(snap, deliverable)
        assert verdict and "--dry" in verdict

    def test_normal_basic_version_no_signal(self):
        """「先出基础版」但全部 spec 都落地 → 无缺项，不判 (避免误杀)。"""
        snap = build_spec_snapshot(S7_TASK)
        assert spec_trim_signal(snap, "先出基础版；list/run 已实现，--dry 只打印不执行也做好了") == ""

    def test_no_spec_no_signal(self):
        assert spec_trim_signal(None, "anything") == ""
