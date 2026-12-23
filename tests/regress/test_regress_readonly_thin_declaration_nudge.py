"""回归守卫: 只读子代理"话说到一半就宣布完工"不许用 write_file 死路驳回。

来源: 2026-10-28 19:22 cli.py 真实跑 (Run 4, orchestrate 双路并行) 会话 4fe9e790b52f:
explore 子代理读完 6 个文件后声明完成, 声明正文只有 ~70 字
("…6 个文件已全部读取…已具备输出完整报告素材的全部证据。"),
被完成门驳回: "⚠️ 未通过完成门：…（产出型任务需先用 write_file 落盘…）"
→ ctx.interrupted → run_react success=False 且 error 空 → spawn 兜底判
"子代理未返回有效结果" → 主代理侧任务 A 记 state=error。

"先用 write_file 落盘"对 explore/analyze 代理是**不可满足指令** (工具表里没有
write_file) — 逼续轮只有两种结局: 重读循环 (mini6) 或下一发 LLM 慢调用超时
(同场 d35d5f655b17, llm_timeout; 注: B 未被门驳回, 纯死于 LLM 超时, 不在本守卫范围)。

根因: `_PRODUCTION_KEYWORDS` 含 "分析/总结/梳理" → 分析类任务恒判产出型;
唯一出口 (readonly 豁免) 要求声明正文 ≥150 字, "话说到一半"的薄声明接不住。

修法 (三步, 全部只影响 _agent_cannot_write 的代理):
  ① 豁免判据看"最优可得正文" (完成声明 or 最后一条 assistant 正文);
  ② 薄声明 + 只读 + 有只读采集证据 → 注入 forced_instructions 要完整正文
     (仅一次), continue 不 break (与 interim_statement 同款极性);
  ③ nudge 用尽 / 无证据 → 驳回话术改"正文即交付物", 不再指挥它 write_file。
能写的代理 (writable) 零交付行为完全不变 (反向对照)。
"""

from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import _postcondition_gate

_THIN_DECLARATION = (
    "models 与 utils 两层 6 个文件已全部读取，并用 import 线索搜索确认了"
    "跨层引用关系，已具备输出完整报告素材的全部证据。"
)

_RUN4_TASK = (
    "分析 Python 项目 /tmp/webshop_proj 的 models 和 utils 两层架构，"
    "给出模块职责与依赖关系"
)

_LONG_ANALYSIS = (
    "## models 与 utils 层分析\n\n"
    "`models/user.py` 定义 `User` 数据类与 `UserStore` 内存仓储；"
    "`models/order.py` 定义 `Order` 与状态机（pending→paid→shipped）。"
    "`utils/` 提供 `format_money` 与 `validators`，被 services 层复用。"
    "依赖方向: services → models/utils, models 不反向依赖 services。\n" * 3
)

_READONLY_DISALLOWED = ["write_file", "edit_file"]


def _read_result(path: str) -> dict:
    return {
        "success": True,
        "tool_call": {"name": "read_file"},
        "output": f"<file_content path={path!r}>...</file_content>",
    }


def _ctx(**kw):
    base = dict(
        task_description=_RUN4_TASK,
        disallowed_tools=None,
        _filtered_tools=None,
        tool_defs=None,
        plan=[],
        _agent_declared_complete=True,
        final_answer="",
        tool_results=[],
        task_progress=None,
        _pending_reply="",
        _agent_complete_reason=_THIN_DECLARATION,
        _blocked_streak=0,
        _deliverable_verified=False,
        _is_subagent=True,
        _conversation_history=[
            {"role": "assistant", "content": _THIN_DECLARATION},
        ],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _readonly_ctx(**kw):
    base = dict(disallowed_tools=list(_READONLY_DISALLOWED))
    base.update(kw)
    return _ctx(**base)


# ── Run 4 复现: 薄声明 + 只读 + 有采集证据 → 要全文, 不许 write_file 死路 ──

def test_readonly_thin_declaration_gets_full_text_nudge_not_rejection():
    ctx = _readonly_ctx(tool_results=[_read_result(f"/tmp/p{i}.py") for i in range(6)])
    should_continue, reason = _postcondition_gate(ctx)
    assert reason == "readonly_needs_full_text", f"Run 4 复现失败: {reason}"
    assert should_continue is True
    # continue 极性: 不许置 interrupted (那会 break, 复刻 Run 4 的死法)
    assert not getattr(ctx, "interrupted", False)
    # 迁移注记 (2026-11-16, P1 forced_instructions 转事后诊断): 只读代理的
    # "正文即交付物" 改由 system prompt (explore/analyze 角色描述) 承担,
    # 循环内不再硬注 forced_instructions —— 只置 _readonly_text_nudged 诊断标记。
    # 核心语义不变: 薄声明 + 只读 + 有采集证据 → 放行续跑要全文, 不许用
    # write_file 死路驳回 (reason 仍 readonly_needs_full_text, 不 interrupted)。
    assert getattr(ctx, "_readonly_text_nudged", False) is True
    assert "需先用 write_file 落盘" not in (ctx.final_answer or ""), (
        "对只读代理不许再指挥它 write_file (不可满足指令)")
    # 允许下一轮重新声明完成
    assert ctx._agent_declared_complete is False


def test_readonly_thin_declaration_full_text_already_in_history_passes():
    """完整分析已在最后一条 assistant 正文里 → 直接放行, 不折腾。"""
    ctx = _readonly_ctx(
        _conversation_history=[{"role": "assistant", "content": _LONG_ANALYSIS}],
    )
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is False
    assert reason == "readonly_agent_text_answer"
    assert ctx.final_answer.startswith("## models 与 utils 层分析")
    assert ctx.exit_reason == "completed_with_answer"


def test_readonly_nudge_only_once_then_terminal_rejection():
    """nudge 用尽后必须终态拒收 (防死循环), 但话术改成'正文即交付物'。"""
    ctx = _readonly_ctx(tool_results=[_read_result("/tmp/a.py")], _readonly_text_nudged=True)
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is True
    assert reason == "zero_deliverable_blocked"
    assert getattr(ctx, "interrupted", False) is True
    assert "需先用 write_file 落盘" not in (ctx.final_answer or ""), (
        "对只读代理不许再指挥它 write_file (不可满足指令)"
    )


def test_readonly_without_evidence_no_free_nudge():
    """没读过任何东西就薄声明完工 → 没资格要 nudge, 照旧终态拒收。"""
    ctx = _readonly_ctx(tool_results=[])
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is True
    assert reason == "zero_deliverable_blocked"


def test_writable_agent_thin_declaration_unchanged():
    """能写的代理薄声明零交付 → 老逻辑照旧拦截 (本修复不许顺手放水)。"""
    ctx = _ctx()
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is True
    assert reason == "zero_deliverable_blocked"
    assert "需先用 write_file 落盘" in (ctx.final_answer or "")
