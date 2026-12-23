"""回归: LLM 全后端不可用收尾必须落 exit_reason（goal-continue P0-A 判词行可达）

## 现场（2026-12-18 e2e 实跑，无 pty 真 CLI 驱动 oil-pipe 任务）

`ReActCoreMiddleware.on_llm_invoke` 的 `router.is_available()=False` 分支旧实现只置
`ctx.interrupted=True` + `ctx.last_error="LLM 不可用"`，**exit_reason 留空（""）**。
而 LLM 不可用是 goal-continue 弹窗最自然的触发路径之一：

  exit_reason="" → 弹窗 P0-A 归因表 _GOAL_CONTINUE_EXIT_LINES 查空键 → 「未完成原因」
  判词行丢失 → 用户只看到「任务「…」未完成，是否继续执行？」（P0-A 要治的老病
  在这条路径上原样复现）。实跑 transcript 三次 MOUNT 全部 exit=''、opt0_desc=''。

## 修法（一行，单一口径）

该分支补 `ctx.exit_reason = "llm_error"` —— 与 mock 退避耗尽收尾
（on_llm_invoke 下游 `if _is_mock_reply(reply)` 分支主代理路径，同置 llm_error）
同一口径：主代理 LLM 拿不到回复 = 模型调用失败。

## 红验证

删该分支的 `ctx.exit_reason = "llm_error"` → test 1 红（exit_reason 断言得 ""）。
"""
import asyncio

from core.engine import llm_backend as _lb
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents import react_core as _rc


class _UnavailableRouter:
    """is_available()=False; 其余属性不应被触达。"""

    def is_available(self):
        return False

    def __getattr__(self, k):
        raise AttributeError(k)


def test_llm_unavailable_exit_sets_reason(monkeypatch):
    """is_available()=False 收尾: interrupted + last_error + **exit_reason=llm_error**。"""
    monkeypatch.setattr(_lb, "get_llm_router", lambda *a, **k: _UnavailableRouter())
    ctx = RunContext("查一下服务端口状态")
    asyncio.run(_rc.ReActCoreMiddleware().on_llm_invoke(ctx))
    assert ctx.interrupted is True
    assert ctx.last_error == "LLM 不可用"
    assert ctx.exit_reason == "llm_error", (
        f"LLM 不可用收尾必须落 exit_reason (旧: 留空 → 弹窗判词丢失), 实得 {ctx.exit_reason!r}")


def test_exit_lines_map_covers_llm_error():
    """归因表必须收录 llm_error（人话归因「模型调用失败」），弹窗判词行才有来源。"""
    assert _rc._GOAL_CONTINUE_EXIT_LINES.get("llm_error") == "模型调用失败"


def test_popup_verdict_reachable_for_llm_error():
    """exit_reason=llm_error 时, goal-continue 弹窗 accepted 选项 description 带判词行。

    与 test_regress_goal_continue_popup_verdict 的 _Vctx 同构最小 ctx。"""

    class _C:
        task_description = "查一下服务端口状态"
        final_answer = ""
        _is_subagent = False
        _verification_blocked = False
        _claim_mismatch_reasons = None
        active_todos = []
        clarification_options = None
        clarification_question = None
        _goal_continue_reason = ""
        _goal_continue_pending = []
        _goal_continue_last_line = ""

    ctx = _C()
    flag, _label, _retries = _rc._mount_goal_continue_confirm(ctx, "llm_error")
    assert flag is True
    _opt0 = ctx.clarification_options[0]
    assert "未完成原因：模型调用失败" in (_opt0.get("description") or ""), (
        f"llm_error 收尾的弹窗必须带「未完成原因」判词行: {_opt0!r}")
    assert ctx._goal_continue_reason == "模型调用失败"
