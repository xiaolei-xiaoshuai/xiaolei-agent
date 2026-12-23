"""回归守卫: 验收门/契约门耗尽后必须挂「继续/收手」弹窗, 不许静默死 (58ef4a58 现场)

事故: 会话 58ef4a58 同会话续接 4 次后, 循环内契约门 `_completion_contract_gate`
(L3073 旧 `retries<1` 一刀切) 耗尽时不挂弹窗 → 静默收手; 质检门 quality_gate
(L6734 旧 `interrupted=True + final_answer=""` 判死) 也不挂弹窗 → 用户看到
「结束了但没完成要求、没有任何弹窗、真的不动了」。

修法 (react_core):
  - 循环内 `_completion_contract_gate` (L3073): `retries<1` 一刀切 → 改「本轮契约门
    刚把 nudges 推到 3 (真实又耗尽一次) 就挂弹窗, 与上轮续接继承的 retries 无关」;
    子代理不弹 (防死循环红线)。
  - 收尾 `_finalize_contract_issue` (L3268): `retries>=1` 一刀切 → 改「本轮契约/质检门
    又真实耗尽 (nudge 计数打穿) 时允许再挂 1 次」; 纯续接继承不重复弹。
  - 质检门 quality_gate (L6734): 首次耗尽挂同款弹窗 (保留正文, 不置 interrupted);
    续接过/子代理 照旧如实失败。

红线: ① 子代理永不挂弹窗; ② 纯续接继承 (无本轮新耗尽) 不重复弹 (防死循环);
③ 契约已满足 / 验证门已挂弹窗 → 不越权。

质检门 `_audit_answer_quality` 是 run_react 内闭包无法单元直调, 这里守卫
落在能独立调的 `_finalize_contract_issue` + 契约门归因/弹窗态上; 质检门行为
由 `test_regress_quality_gate_blocks_fake_completion` (既存) 覆盖判死路径。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import react_core


def _mk_ctx(**kw):
    """最小 ctx 替身 — 只带测试要触发的字段。"""
    base = {
        "final_answer": "我做了 A",
        "task_description": "完成 6 道题",
        "tool_results": [],
        "react_depth": 0,
        "max_iterations": 10,
    }
    base.update(kw)
    return SimpleNamespace(**base)


# ── _finalize_contract_issue: 弹窗挂接矩阵 ───────────────────────────────

def test_contract_finalize_first_exhaust_hangs_popup():
    """retries=0 (首次) + final_answer 非空 → 挂「继续补齐契约/收手」弹窗。"""
    ctx = _mk_ctx()
    ctx._is_subagent = False
    ctx._verification_blocked_retries = 0
    ctx._verification_blocked = False
    ctx._completion_contract_nudges = 0
    ctx._quality_nudges = 0
    react_core._finalize_contract_issue(ctx, "任务要求 6 题但只做了 03")
    assert ctx.exit_reason == "completion_contract_unmet"
    assert ctx._verification_blocked is True
    assert ctx.clarification_options and len(ctx.clarification_options) == 2
    assert ctx.clarification_options[0]["action"] == "accepted"
    assert ctx.clarification_question and "契约未满足" in ctx.clarification_question


def test_contract_finalize_subagent_no_popup():
    """子代理 → 永不挂弹窗 (红线)。"""
    ctx = _mk_ctx()
    ctx._is_subagent = True
    ctx._verification_blocked_retries = 0
    ctx._verification_blocked = False
    react_core._finalize_contract_issue(ctx, "detail")
    assert not getattr(ctx, "_verification_blocked", False), "子代理不得挂弹窗"
    assert not getattr(ctx, "clarification_options", None)


def test_contract_finalize_reused_no_fresh_exhaust_no_popup():
    """续接过 (retries>=1) 且本轮没新耗尽 (nudge 计数 0) → 不重复挂弹窗 (防死循环)。

    这是 58ef4a58 的**反面**红线: 用户上次弹窗后没再干活就静默续接,
    不能每次都再弹一次 (死循环) — 只有本轮真又耗尽才弹。
    """
    ctx = _mk_ctx()
    ctx._is_subagent = False
    ctx._verification_blocked_retries = 3
    ctx._verification_blocked = False
    ctx._completion_contract_nudges = 0
    ctx._quality_nudges = 0
    react_core._finalize_contract_issue(ctx, "detail")
    assert not getattr(ctx, "_verification_blocked", False), (
        "纯续接继承 (无本轮新耗尽) 不重复挂弹窗")


def test_contract_finalize_reused_no_popup_reaffirms_guard():
    """58ef4a58 现场的反面红线: 续接过 (retries>=1) 且本轮没新耗尽 → 不重复挂弹窗。

    这是既有守卫 test_contract_gate_retry_gate_no_second_popup 的同款红线:
    防死循环。58ef4a58 的"静默死"真因不是这里漏弹, 而是子代理收尾
    exit_reason 丢失 (52d54f3a7d1f 做完了却记 error) + 主代理闭口等子代理,
    不在契约兜底弹窗这条线上。
    """
    ctx = _mk_ctx()
    ctx._is_subagent = False
    ctx._verification_blocked_retries = 4   # 同会话已续接多次
    ctx._verification_blocked = False
    ctx._completion_contract_nudges = 0     # 本轮没跑契约门
    ctx._quality_nudges = 0                # 本轮没跑质检门
    react_core._finalize_contract_issue(ctx, "detail")
    assert not getattr(ctx, "_verification_blocked", False), (
        "纯续接继承 (无本轮新耗尽) 不重复挂弹窗 — 防死循环红线")


def test_contract_finalize_verification_blocked_no_dup():
    """验证门已挂弹窗 → 契约兜底不重复挂 (归因不漂移, 弹窗文案不被覆盖)。"""
    ctx = _mk_ctx()
    ctx._is_subagent = False
    ctx._verification_blocked_retries = 0
    ctx._verification_blocked = True
    ctx._completion_contract_nudges = 3
    ctx.clarification_options = [{"label": "继续修验证", "action": "accepted"}]
    react_core._finalize_contract_issue(ctx, "detail")
    assert ctx.clarification_options[0]["label"] == "继续修验证", (
        "验证门已挂弹窗时, 契约兜底不得覆盖弹窗文案 (归因不漂移)")


def test_contract_finalize_no_final_answer_noop():
    """无正文 → 收尾兜底 no-op (不越权, 与旧行为一致)。"""
    ctx = _mk_ctx(final_answer="")
    ctx._is_subagent = False
    ctx._verification_blocked_retries = 0
    ctx._verification_blocked = False
    ctx._completion_contract_nudges = 3
    react_core._finalize_contract_issue(ctx, "detail")
    assert not getattr(ctx, "_verification_blocked", False)
