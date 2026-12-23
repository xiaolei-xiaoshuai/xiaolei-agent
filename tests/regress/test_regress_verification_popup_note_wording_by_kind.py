"""回归守卫: P1-C (2026-11-21) 验证证据门 弹窗+⚠️收尾注 按 kind 出文案。

## 现场

`react_core._attach_verification_blocked` 预算用尽落点：弹窗 option description
与 ⚠️ 收尾注对三种门结果共用一句「验证未通过」→ 用户分不清是验证器真红、
红了改文件没重跑、还是嘴上说通过无记录。

## 钉住的行为（本文件）

对每个 kind（failed / stale / unbacked）直接驱动 `_attach_verification_blocked`
（SimpleNamespace ctx，与 `test_regress_continue_silent_death` 同模式）：
1. 弹窗「继续修复验证」description 与 clarification_question 含**本 kind** 的归因一行句；
2. ⚠️ 收尾注（弹窗分支 / else 分支）含**本 kind** 的归因一行句；
3. 不串味：本 kind 的文案里不得出现其它 kind 的专属句；
4. 弹窗结构不变：两项 option、labels 含「继续」「收手」、action accepted/rejected
   （P0-A 拍板项：不加第三项「确认完成，标记成功」）；
5. **P0-A 协调红线**：不断言催改次数与「哪种 kind 会挂弹窗」——本文件只驱动
   文案层函数本身；unbacked 改 soft 后不再走弹窗，本文件仍全绿。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import react_core
from core.multi_agent_v2.agents.react_core import _verification_blocked_line


_KINDS = ("verification_failed", "verification_stale", "verification_claim_unbacked")


def _ctx(retries: int, final_answer: str = "验证通过"):
    """最小 ctx: 触发 `_attach_verification_blocked` 的弹窗/else 两个分支。"""
    return SimpleNamespace(
        final_answer=final_answer,
        last_error="",
        exit_reason="",
        interrupted=False,
        _verification_blocked_retries=retries,
        _verification_blocked=False,
        _is_subagent=False,
        clarification_options=None,
        clarification_question=None,
    )


def _line_of(kind: str) -> str:
    return _verification_blocked_line(kind)


# ── ① 弹窗分支 (retries=0, 主代理首次) ─────────────────────────────────

def test_popup_description_carries_kind_line():
    for kind in _KINDS:
        ctx = _ctx(0)
        react_core._attach_verification_blocked(ctx, kind, "3/5 仍红")
        opts = ctx.clarification_options
        assert opts and len(opts) == 2, f"{kind}: 弹窗必须仍是两项: {opts!r}"
        desc = opts[0]["description"]
        assert _line_of(kind) in desc, f"{kind}: 弹窗描述缺本 kind 文案: {desc!r}"
        assert "3/5 仍红" in desc, f"{kind}: 证据原文必须保留: {desc!r}"
        assert _line_of(kind) in ctx.clarification_question, \
            f"{kind}: 弹窗问句缺本 kind 文案: {ctx.clarification_question!r}"


def test_popup_note_carries_kind_line():
    """⚠️ 收尾注（弹窗分支）按 kind 出文案。"""
    for kind in _KINDS:
        ctx = _ctx(0)
        react_core._attach_verification_blocked(ctx, kind, "x")
        assert _line_of(kind) in (ctx.final_answer or ""), \
            f"{kind}: 收尾注缺本 kind 文案: ...{str(ctx.final_answer)[-150:]!r}"


def test_no_cross_kind_bleed_in_popup():
    """本 kind 的文案不许串进其它 kind（缺陷本体：一句盖三种）。"""
    lines = {_k: _line_of(_k) for _k in _KINDS}
    for kind in _KINDS:
        ctx = _ctx(0)
        react_core._attach_verification_blocked(ctx, kind, "x")
        for other, other_line in lines.items():
            if other == kind:
                continue
            # 三句互不相同 + 本 kind 命中 → 其它 kind 的专属句必须缺席
            assert other_line not in (ctx.clarification_question or "") + str(ctx.final_answer), \
                f"{kind}: 串味了 {other} 的文案"


def test_popup_options_structure_unchanged():
    """选项结构不变：labels 含「继续」「收手」、action 语义不变、不加第三项。"""
    for kind in _KINDS:
        ctx = _ctx(0)
        react_core._attach_verification_blocked(ctx, kind, "x")
        opts = ctx.clarification_options
        assert len(opts) == 2, f"{kind}: 弹窗仍是两项 (拍板: 不加第三项)"
        assert "继续" in opts[0]["label"] and opts[0]["action"] == "accepted"
        assert "收手" in opts[1]["label"] and opts[1]["action"] == "rejected"
        assert ctx.interrupted is False, f"{kind}: 弹窗态不立即判死"
        assert ctx.exit_reason == kind, f"{kind}: 归因先挂着"


def test_popup_note_not_appended_twice():
    """提示只追加一次 (门内耗尽 + 收尾兜底可能双调用)。"""
    ctx = _ctx(0)
    react_core._attach_verification_blocked(ctx, "verification_failed", "x")
    once = str(ctx.final_answer)
    react_core._attach_verification_blocked(ctx, "verification_failed", "x")
    assert str(ctx.final_answer).count(_line_of("verification_failed")) == 1, \
        "同一 kind 的收尾注双调用不得重复追加"


# ── ② else 分支 (retries>=1, 不挂弹窗, 如实失败) ───────────────────────

def test_else_branch_note_carries_kind_line():
    for kind in _KINDS:
        ctx = _ctx(1)
        react_core._attach_verification_blocked(ctx, kind, "x")
        assert ctx.interrupted is True
        assert ctx.clarification_options is None, "retries>=1 不挂弹窗"
        assert _line_of(kind) in (ctx.final_answer or ""), \
            f"{kind}: else 分支收尾注缺本 kind 文案: ...{str(ctx.final_answer)[-150:]!r}"


def test_else_branch_keeps_last_chance_sentence():
    """既有语义保留 (test_regress_continue_silent_death 同源): 续接用尽提示不丢。"""
    ctx = _ctx(1)
    react_core._attach_verification_blocked(ctx, "verification_failed", "x")
    _ans = str(ctx.final_answer)
    assert "1 次" in _ans, _ans
    assert "不会再有第二次弹窗" in _ans, _ans
