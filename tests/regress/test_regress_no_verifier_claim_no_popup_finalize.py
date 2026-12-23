"""回归守卫: 无验证器 soft 档在收尾兜底/软收尾提升处不挂弹窗 (P0-A 收口, 2026-11-21)。

## 为什么单独一个文件

门侧降级在 verify_claim.verification_issue（P0-A），但「不挂弹窗、放行」的
最后两处在 react_core：

1. `_finalize_verification_issue`（收尾兜底）：预算用尽时按
   `_VERIFICATION_HARD_KINDS[kind]` 挂「继续修/收手」弹窗 —— 只看 kind 不看
   severity，soft unbacked_claim（含**既有的**交付物正文 soft 档）预算耗尽
   时仍会挂弹窗（实测复现：既有 soft 路径收尾也弹窗，latent 缺陷）。
   要求：severity=soft → 打 `_verification_unverified_claim` 标记后直接放行，
   不挂弹窗、不改写 exit_reason。
2. `_promote_soft_stop`（软收尾提升）：验证器 issue 在场时按 kind 拦提升
   （注释声称「软类不拦」，但 kind 元组含 unbacked_claim，severity 未参与
   判定）→ P0-A 降 soft 的任务会被 idle_round_limit 记成失败（-c 续跑循环）。
   要求：severity=soft 不拦提升 → completed_with_answer（AGENTS.md soft 档
   「轻推 1 次，再不改放行并打标记」）。

控制例（不许回归）：failed 真红在收尾兜底照挂弹窗、在提升处照拦。

TDD: 本文件先红后绿；弹窗层两处依赖 react_core 的 severity 感知修复
（P1-C 工作线，主会话协调）。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import (  # noqa: E402
    _finalize_verification_issue,
    _postcondition_gate,
    _promote_soft_stop,
)
from core.multi_agent_v2.agents.verify_claim import (  # noqa: E402
    MAX_NUDGES,
    consume_verification_nudge,
)


def _shell(cmd, text, success=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


def _write(path, content=""):
    return {
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": content}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }


_VERIFY_FAIL = _shell(
    "bash verify/verify.sh",
    "[本地] 返回码 1\n=== 9/10 checks passed ===\n  cluster_format: FAIL",
)


def _no_verifier_ctx():
    """8614b72b 形状: 下载任务全程无验证器族命令, 收尾转述系统回执。"""
    ctx = RunContext(task_description="用 github-mcp 查 Univer 并下载到本地")
    ctx.tool_results = [
        _shell("git clone --depth 1 https://github.com/dream-num/univer.git",
               "Cloning into 'univer'...\ndone"),
        _write("/Users/Admin/Desktop/univer_report.md",
               "# Univer 下载报告\n来源: github"),
    ]
    ctx.final_answer = "下载完成（3350 字节，验证通过）"
    ctx._agent_declared_complete = True
    return ctx


def _written_only_soft_ctx():
    """既有 soft 档: 声称只在交付物正文（报告转述验收标准），答复本身不声称。"""
    ctx = RunContext(task_description="写报告")
    ctx.tool_results = [
        _write("/tmp/report.md", "# 报告\n验收标准：所有测试通过"),
    ]
    ctx.final_answer = "已完成，报告见 /tmp/report.md"
    ctx._agent_declared_complete = True
    return ctx


# ── ① 收尾兜底：soft 不挂弹窗 ─────────────────────────────────────────

def test_finalize_no_verifier_soft_does_not_attach_popup():
    """P0-A 场景: 主循环轻推 1 次后放行 → 收尾兜底不许再挂「继续修/收手」弹窗。"""
    ctx = _no_verifier_ctx()
    ctx.exit_reason = "idle_round_limit"
    _postcondition_gate(ctx)          # 第一次轻推（soft 预算 1 次烧掉）
    ctx.final_answer = "下载完成（3350 字节，验证通过）"
    ctx._agent_declared_complete = True
    _postcondition_gate(ctx)          # 第二次放行 + 打标记
    _finalize_verification_issue(ctx)
    assert getattr(ctx, "clarification_options", None) is None, "soft 档不挂弹窗"
    assert getattr(ctx, "_verification_blocked", False) is False
    assert getattr(ctx, "_verification_unverified_claim", False), "标记照打留痕"
    assert not str(ctx.exit_reason or "").startswith("verification_"), \
        f"收尾兜底不许把 soft 档洗成 verification_* 失败归因: {ctx.exit_reason}"


def test_finalize_written_only_soft_does_not_attach_popup():
    """既有 soft 档（声称只在交付物正文）同样不许在收尾挂弹窗（收口同一缺口）。"""
    ctx = _written_only_soft_ctx()
    ctx.exit_reason = "idle_round_limit"
    _postcondition_gate(ctx)
    ctx.final_answer = "已完成，报告见 /tmp/report.md"
    ctx._agent_declared_complete = True
    _postcondition_gate(ctx)
    _finalize_verification_issue(ctx)
    assert getattr(ctx, "clarification_options", None) is None
    assert getattr(ctx, "_verification_blocked", False) is False
    assert getattr(ctx, "_verification_unverified_claim", False)


def test_finalize_failed_hard_still_attaches_popup():
    """控制: 真验证器失败（failed, hard）预算用尽 → 收尾兜底照挂弹窗（不许误放）。"""
    ctx = RunContext(task_description="修复数据管道")
    ctx.tool_results = [_VERIFY_FAIL]
    ctx.final_answer = "全部修复完成，验证通过"
    ctx.exit_reason = "idle_round_limit"
    for _ in range(MAX_NUDGES):
        consume_verification_nudge(
            ctx, {"kind": "failed", "counter": "_verify_fail_nudges", "message": "x"})
    _finalize_verification_issue(ctx)
    assert ctx.exit_reason == "verification_failed", ctx.exit_reason
    assert getattr(ctx, "_verification_blocked", False) is True
    assert len(getattr(ctx, "clarification_options", None) or []) == 2


# ── ② 软收尾提升：soft 放行，hard 照拦 ────────────────────────────────

def test_promote_no_verifier_soft_goes_to_completed_with_answer():
    """P0-A 场景: 降 soft 后 idle_round_limit 必须可提升为 completed_with_answer，
    否则任务记成未完成 → -c 续跑循环（空转换了个形式回来）。"""
    ctx = _no_verifier_ctx()
    out = _promote_soft_stop("idle_round_limit", ctx.final_answer, ctx)
    assert out == "completed_with_answer", \
        f"soft 档不许拦提升: {out}"


def test_promote_failed_hard_stays_soft_stop():
    """控制: 真验证器失败（hard）→ 提升照拦，idle_round_limit 不许洗白成成功。"""
    ctx = RunContext(task_description="修复数据管道")
    ctx.tool_results = [_VERIFY_FAIL]
    out = _promote_soft_stop("idle_round_limit", "全部修复完成，验证通过", ctx)
    assert out == "idle_round_limit", f"hard 真红不许提升: {out}"
