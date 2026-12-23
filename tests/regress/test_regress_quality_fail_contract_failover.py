"""回归守卫：质检失败进契约白名单 + 定向重派带判词（跨会话"唤醒"通道）。

来源：2026-11-20 超级玛丽「游戏对象」现场（会话 bd329a16, XIAOLEI_QUALITY_GATE=1）。

根因（跨会话层）：子代理会话内 3 次质检预算耗尽 → exit_reason=quality_check_failed
→ 编排 failover 循环（orchestrator._execute_agent）里：
  · 不在 LLM 白名单（llm_timeout/llm_unavailable_suspended/llm_error/agent_timeout）
  · 不在契约白名单 _CONTRACT_FAILOVER_REASONS
→ `if not (_reason_is_llm or _reason_is_contract): break` 立即退出，**不重派**。
判词只落在 ctx.last_error（"质检未通过: {判词}"）+ 账本一行；DAG 节点 failed、
下游 集成 级联 skip（4/6 done）。"质检发现问题后唤醒执行 Agent"这条链路在
跨会话层根本不存在。

修法（orchestrator.py, 单一事实源三处接线）：
  1. quality_check_failed ∈ _CONTRACT_FAILOVER_REASONS（独立预算, 默认 1 次,
     同失败早停照旧 —— 判词进 diagnostic, 签名相同即停, 不烧满预算）;
  2. classify_failure: quality_check_failed → artifact_verification_failed / rework
     （不再是 other_hard_failure / fail_fast）;
  3. _with_retry_directive: 从 ar.diagnostic/error 剥出 "质检未通过:" 判词,
     随重派指令带进新会话 prompt —— 新会话带着"上轮质检判了什么"起跑,
     不再是盲跑。

配套守卫: 会话内的反馈断链（_quality_last_feedback 死变量）由
test_regress_quality_feedback_reaches_next_prompt.py 钉住, 本文件钉跨会话层。
"""
import sys

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

from core.multi_agent_v2.orchestration import orchestrator as orch
from core.multi_agent_v2.orchestration.orchestrator import AgentResult

VERDICT = "输出只是询问用户选方案，没有实质交付"


def _qc_ar(**kw):
    """质检耗尽的 AgentResult 形状（与 run_react 出口 + WorkAgent 透传一致）：
    error/diagnostic 同源 ctx.last_error = "质检未通过: {判词}"。"""
    base = dict(
        success=False,
        exit_reason="quality_check_failed",
        error=f"质检未通过: {VERDICT}",
        diagnostic=f"质检未通过: {VERDICT}",
        label="游戏对象",
    )
    base.update(kw)
    return AgentResult(**base)


# ── 1. 白名单 ─────────────────────────────────────────────────────────────


def test_quality_fail_in_contract_whitelist():
    """quality_check_failed 必须进契约白名单 —— 否则 failover 循环立即 break,
    判词永远到不了执行侧（本守卫的红现场: 2026-11-20 超级玛丽 4/6 done）。"""
    assert "quality_check_failed" in orch._CONTRACT_FAILOVER_REASONS


def test_llm_whitelist_untouched():
    """LLM 类白名单是 _execute_agent 内局部量（对齐 429 冷却等语义）,
    契约类扩白名单不得顺手改 LLM 类口径 —— 用契约白名单内容钉住边界。"""
    for reason in ("llm_timeout", "llm_unavailable_suspended", "llm_error",
                   "agent_timeout"):
        assert reason not in orch._CONTRACT_FAILOVER_REASONS, (
            f"{reason} 属 LLM 类, 不得混进契约白名单（预算口径不同）"
        )


# ── 2. 失败分类 ───────────────────────────────────────────────────────────


def test_classify_quality_fail_as_rework():
    """质检失败 = 产物没过关 → artifact_verification_failed / rework,
    不再是 other_hard_failure / fail_fast（回炉单台账口径）。"""
    out = orch.classify_failure(_qc_ar())
    assert out == {"failure_class": "artifact_verification_failed",
                   "strategy": "rework"}, out


def test_classify_unknown_reason_still_fail_fast():
    """负向对照: 未知 reason 仍保守 fail_fast（不误伤既有分类口径）。"""
    ar = AgentResult(success=False, exit_reason="something_new", label="x")
    out = orch.classify_failure(ar)
    assert out == {"failure_class": "other_hard_failure", "strategy": "fail_fast"}


# ── 3. 定向重派指令带判词 ─────────────────────────────────────────────────


def test_retry_directive_carries_qc_verdict():
    """核心断言: 重派 prompt 必须含上轮质检判词 —— 新会话带着"错在哪"起跑。
    旧实现（判词只落账本）下本断言必红。"""
    prompt = orch._with_retry_directive("实现超级玛丽游戏对象模块", _qc_ar())
    assert "重派指令" in prompt
    assert "quality_check_failed" in prompt
    assert VERDICT in prompt, f"判词没带进重派 prompt:\n{prompt}"
    assert "上轮质检判词" in prompt
    # 定向指令本体（不许裸重派）
    assert "针对判词实质修改" in prompt


def test_retry_directive_verdict_prefers_diagnostic():
    """error 已标 deprecated: diagnostic 有判词时以 diagnostic 为准。"""
    ar = _qc_ar(error="（空）", diagnostic=f"质检未通过: {VERDICT}")
    prompt = orch._with_retry_directive("任务", ar)
    assert VERDICT in prompt


def test_retry_directive_no_verdict_no_crash():
    """判词缺失（旧路径/异常）: 仍给通用定向指令, 不崩、不造假判词。"""
    ar = AgentResult(success=False, exit_reason="quality_check_failed",
                     error="未知错误", diagnostic="未知错误", label="x")
    prompt = orch._with_retry_directive("任务", ar)
    assert "重派指令" in prompt
    assert "上轮质检判词" not in prompt, "没有判词时不许伪造判词行"


def test_retry_directive_truncates_long_verdict():
    """超长判词截断到 200 字（防重派 prompt 膨胀）。"""
    long_verdict = "输出只是询问" * 100  # 800 字
    ar = AgentResult(success=False, exit_reason="quality_check_failed",
                     error=f"质检未通过: {long_verdict}",
                     diagnostic=f"质检未通过: {long_verdict}", label="x")
    prompt = orch._with_retry_directive("任务", ar)
    assert long_verdict not in prompt, "超长判词必须截断"
    assert "上轮质检判词" in prompt


def test_retry_directive_untouched_for_other_reasons():
    """负向对照: 其它契约类 reason 的重派 prompt 不得混入质检判词行。"""
    ar = AgentResult(success=False, exit_reason="no_progress",
                     error="质检未通过: 不该被带过来", diagnostic="零产出",
                     label="x")
    prompt = orch._with_retry_directive("任务", ar)
    assert "上轮质检判词" not in prompt
    assert "质检未通过" not in prompt


def test_failure_sig_distinguishes_verdicts():
    """同失败早停口径: 判词进 diagnostic → 同判词两次失败签名相同（早停,
    不烧满重派预算）; 不同判词签名不同（允许再试一次）。"""
    a1 = orch._failure_sig(_qc_ar())
    a2 = orch._failure_sig(_qc_ar())
    assert a1 == a2, "同判词必须同签名（早停依赖它）"
    b = orch._failure_sig(_qc_ar(diagnostic="质检未通过: 另一个问题",
                                 error="质检未通过: 另一个问题"))
    assert b != a1, "不同判词必须不同签名"
