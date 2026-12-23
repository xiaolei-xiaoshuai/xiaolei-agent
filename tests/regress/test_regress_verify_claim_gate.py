"""守卫: 「已验证」口头声称门 — completion 证据门查不出口头验证 (2026-10-21 真机)。

## 真实事故

任务明确要求"写完用 read_file 读回来确认内容"。模型写完直接
`update_goal(complete)`，最终答复"✅ 已写入并验证通过（65 字节）"——
但整个会话没有一次 read_file/运行。update_goal 门只查"文件存在"；
完成门还有 `声明完成 + 有实质回答` 豁免 → 口头验证畅通。

## 守卫面

- 声称 + 未验证 → 催真验证 (返回续轮文本, 不放行)
- 声称 + **验证过** (tool_results 里有 read_file/运行记录) → 放行
- 没声称 → 不催 ("应该没问题"这种不确定语气不算声称)
- 没写过交付物 → 不催 (避免误伤纯分析任务)
- 有界: 催 3 次后放行, 不死循环烧配额 (2026-11-11: MAX_NUDGES 2→3)
- 判定与完成门同口径 (_check_deliverable_verified), 不另立标准
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.verify_claim import (  # noqa: E402
    claims_verification,
    gate_verification_claim,
)


def _tool_call(name, path=""):
    return {"tool_call": {"name": name, "arguments": {"path": path}},
            "result": {"success": True}}


def _ctx(written, tool_results=None, **kw):
    """鸭子类型 RunContext: 只需门用到的属性。"""
    from types import SimpleNamespace
    c = SimpleNamespace(_written_files=written, tool_results=tool_results or [])
    for k, v in kw.items():
        setattr(c, k, v)
    return c


# ── 声称识别 ──────────────────────────────────────────────────────────

def test_claims_verification_matches():
    for t in ("已写入并验证通过（65 字节）", "已验证文件内容完整",
              "read_file 回读确认无误", "verified successfully"):
        assert claims_verification(t), t


def test_hedged_phrases_not_claims():
    """不确定语气不算声称 — 宁可漏不滥收, 避免催验噪音。"""
    assert not claims_verification("应该没问题")
    assert not claims_verification("大致完成了")
    assert not claims_verification("这是分析结果")


# ── 门行为 ────────────────────────────────────────────────────────────

def test_claim_without_any_read_gets_nudged(tmp_path):
    """口头声称 + 全程无验证器运行 → 第一次门调用必须拦下并给可执行指令。

    语义迁移 (2026-11-21 P0-A, 测试未删): 本场景（零验证器 + 无任务测试
    要求）的拦截现在走 P0-A soft 档轻推文案（回读/贴真实输出, 不再要求
    "真跑一次验证器"）—— 「read_file + 目标路径」的可执行指令语义不变。
    hard 档 3 次预算仍由 test_nudge_budget_is_bounded 按旧口径钉住。
    """
    f = tmp_path / "hello.md"
    f.write_text("待办", encoding="utf-8")
    ctx = _ctx([str(f)])  # tool_results 空: 写过但从未读过
    gate = gate_verification_claim(ctx, "✅ 已写入并验证通过（65 字节）")
    assert gate is not None, "口头验证必须被拦下"
    assert "read_file" in gate and str(f) in gate, f"催验文本要给可执行指令: {gate}"


def test_real_verification_passes_through(tmp_path):
    f = tmp_path / "hello.md"
    f.write_text("待办", encoding="utf-8")
    ctx = _ctx([str(f)], [_tool_call("read_file", str(f))])
    assert gate_verification_claim(ctx, "已验证内容完整") is None


def test_run_evidence_passes_through(tmp_path):
    """execute 类运行也是验证 (与完成门同口径: 命令含文件名)。"""
    f = tmp_path / "sum.py"
    f.write_text("print(1)", encoding="utf-8")
    ctx = _ctx([str(f)], [{"tool_call": {"name": "execute_shell",
                                         "arguments": {"command": f"python3 {f}"}},
                           "result": {"success": True}}])
    assert gate_verification_claim(ctx, "运行成功，输出正确") is None


def test_no_claim_no_nudge(tmp_path):
    f = tmp_path / "hello.md"
    f.write_text("待办", encoding="utf-8")
    ctx = _ctx([str(f)])
    assert gate_verification_claim(ctx, "已完成，文件在 ~/hello.md") is None


def test_no_written_deliverable_no_nudge():
    """没写过文件的任务不该被催 (纯分析/问答结束说'汇总已确认'是正常话术)。"""
    ctx = _ctx([])
    assert gate_verification_claim(ctx, "分析已确认如上") is None


def test_nudge_budget_is_bounded(tmp_path):
    """口头验证门与验证器证据门共用 MAX_NUDGES（2026-11-11: 2 → 3）——
    语义迁移（测试未删）：硬类纠正预算统一为 3 次，用尽后放行给完成门裁决。"""
    f = tmp_path / "hello.md"
    f.write_text("待办", encoding="utf-8")
    ctx = _ctx([str(f)])
    for i in range(3):
        assert gate_verification_claim(ctx, "已验证") is not None, f"第{i+1}次仍应催"
    assert gate_verification_claim(ctx, "已验证") is None, "催 3 次后放行, 防死循环"
