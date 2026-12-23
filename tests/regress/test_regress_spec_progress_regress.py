"""回归守卫: spec_progress 跨轮回退检测 (2026-12-04 P0)。

来源: 做/质检失衡与规格逃逸 — 上轮交付已覆盖的规格 token，本轮交付
不再出现 = 规格被悄悄砍掉，必须在 QC 轮末被检出并注入提醒。

修法 (react_core.py _audit_answer_quality):
  - 每轮算 spec_progress(_spec_snap, deliverable_text)，带 done_items;
  - 对比 _spec_progress_prev: 上轮 done ∩ 本轮 missing = regressed (已落地→缺项);
  - regressed 非空 → 注入【spec 跨轮回退】forced_instructions，禁止换措辞重交。
"""
import asyncio
import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    build_spec_snapshot,
    spec_progress,
)


def _norm(rel_path):
    src = (PROJECT_ROOT / rel_path).read_text(encoding="utf-8")
    return re.sub(r"\s+", " ", src)


SPEC_TASK = "实现 run --dry 子命令，支持 --verbose 选项，输出 JSON 格式。"


class TestSpecProgress:
    """spec_progress 本身：done/total/ratio/missing + done_items。"""

    def test_counts_present_tokens(self):
        snap = build_spec_snapshot(SPEC_TASK)
        p = spec_progress(snap, "实现了 run --dry 子命令，输出 JSON")
        assert p["done"] >= 1
        assert p["total"] >= 1
        assert 0 <= p["ratio"] <= 1
        assert "--verbose" in p["missing"] or p["missing"], "未覆盖的 token 应在 missing"

    def test_all_done_ratio_one(self):
        snap = {"raw": "", "items": ["--dry", "--verbose"]}
        p = spec_progress(snap, "run --dry --verbose 都实现了，输出 JSON")
        assert p["done"] == 2 and p["ratio"] == 1.0 and p["missing"] == []

    def test_no_spec_degrades(self):
        assert spec_progress(None, "anything")["ratio"] == 0.0


class TestReactCoreSpecProgressRegress:
    """react_core: 已落地→缺项 跨轮回退 → 注入 forced_instructions。"""

    def test_detects_done_to_missing_regress(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/react_core.py",
                   encoding="utf-8").read()
        assert "_spec_progress_prev" in src, "必须保存本轮进展供下一轮比较"
        src_norm = _norm("core/multi_agent_v2/agents/react_core.py")
        assert "spec_progress(_spec_snap, _deliverable_text(ctx), repo_root=os.getcwd(), evidence=_spec_evidence_now)" in src_norm, \
            "每轮必须算当前进展（含证据面对账）"
        assert "_spec_regress" in src, "必须做已落地→缺项的跨轮对比"
        assert "【spec 跨轮回退】" in src, "回退必须注入提醒"
        assert "禁止仅换措辞重交" in src, "必须禁止换措辞重交"

    def test_no_regress_first_round(self):
        """首轮 _spec_progress_prev 为 None，不误杀。"""
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/react_core.py",
                   encoding="utf-8").read()
        assert "if _spec_prog_prev and _spec_prog_prev.get(\"total\", 0) > 0:" in src, \
            "首轮 prev 为 None 或 total 为 0 时必须跳过回退判定"
