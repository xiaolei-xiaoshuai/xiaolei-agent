"""回归守卫: 有正文的软收尾必须提升为完成类 (2026-10-27 端到端真机)

## 现场 (1793106171 /orchestrate)

JS 工作流两节点 DAG: `write_verify` 成功写入文件 (57.1s), `check_verify` 逐字
比对了文件内容并给出正确答案 —— 但模型没调 `update_goal(complete)`, 空转到
`idle_round_limit`:

```
node: check_verify | status: failed | err: idle_round_limit
编排完成但无结果: Error: idle_round_limit
验证结论：**验证通过** ✅ ... (答案其实已经打印在屏幕上)
```

节点被判失败 → 整条编排显示"无结果"。而 `_goal_completed` 早在 2026-10-26 就
把"有正文的软收尾"判为完成了 (为了清 goal 快照), 两条裁决互相矛盾:
`goal` 说做完了, `exit_reason` 还是失败类 → `_result_success` 判 False。

## 修法

`_promote_soft_stop(exit_reason, final_answer, ctx)` —— 复用 `_goal_completed`
的裁决 (含"产出型零交付不算完成 / 分析型零交付不算完成"两条护栏), 把
`idle_round_limit` / `loop_check_force_stop` 改写成 `completed_with_answer`。
**不改** `_result_success` 本身 (A1 决策点: 失败类 reason 即使有正文也判 False,
守卫见 test_regress_success_exit_reason_contradiction.py), 只在收尾定稿前
改写 reason, 让两者重新一致。

## 守卫点

1. idle + 实质正文 (非产出型任务) → 提升为 completed_with_answer
2. idle + 空正文 → 不提升 (仍留断点可续接)
3. 产出型任务 ("写一份报告") + 零交付物 + 正文 → **不提升** (护栏 1)
4. 分析型任务 ("分析/梳理..." ) + 零交付物 + 正文 → **不提升** (护栏 2)
5. 产出型任务 + 真写了文件 → 提升 (护栏满足)
6. 完成类/失败类 reason 不受影响 (幂等)
7. 源码守卫: 提升必须发生在 `_persist_run_state` 之前 (否则快照仍记"未完成")
"""
import types
from pathlib import Path

from core.multi_agent_v2.agents.react_core import _promote_soft_stop


def _ctx(task="检查文件 ~/Desktop/x.txt 是否存在，并确认内容是否等于 hello",
         tool_results=None):
    return types.SimpleNamespace(
        task_description=task,
        final_answer="",
        tool_results=tool_results or [],
    )


_ANSWER = (
    "验证结论：**验证通过** ✅\n\n"
    "我刚刚重新读回 /Users/Admin/Desktop/verify_write.txt 作为证据，逐项确认：\n"
    "- 文件存在：是，读取成功\n"
    "- 实际内容：多Agent链路P4修复验证通过\n"
    "- 期望内容：多Agent链路P4修复验证通过\n"
    "- 比对结果：逐字完全一致，匹配"
)


def test_idle_with_substantive_answer_is_promoted():
    """验证型任务 (非产出型) + 正确正文 → completed_with_answer。"""
    ctx = _ctx()
    got = _promote_soft_stop("idle_round_limit", _ANSWER, ctx)
    assert got == "completed_with_answer", f"应提升为完成类, 实际 {got!r}"


def test_loop_check_force_stop_also_promoted():
    ctx = _ctx()
    assert _promote_soft_stop("loop_check_force_stop", _ANSWER, ctx) == "completed_with_answer"


def test_idle_without_answer_not_promoted():
    """空正文 → 不提升 (必须留断点供 -c 续接)。"""
    ctx = _ctx()
    assert _promote_soft_stop("idle_round_limit", "", ctx) == "idle_round_limit"
    assert _promote_soft_stop("idle_round_limit", "   ", ctx) == "idle_round_limit"


def test_production_task_without_deliverable_not_promoted():
    """产出型任务零交付 → 不提升 (idle 的正文可能只是兜底总结, 不能当交付)。"""
    ctx = _ctx(task="写一份量子纠缠分析报告，保存到 ~/Desktop/report.md")
    got = _promote_soft_stop("idle_round_limit", _ANSWER, ctx)
    assert got == "idle_round_limit", f"零交付不应提升, 实际 {got!r}"


def test_production_task_with_deliverable_promoted():
    """产出型任务真写了文件 → 提升。"""
    ctx = _ctx(
        task="写一份量子纠缠分析报告，保存到 ~/Desktop/report.md",
        tool_results=[{"tool_call": {"name": "write_file"}, "success": True}],
    )
    assert _promote_soft_stop(
        "idle_round_limit", "报告已写入 ~/Desktop/report.md", ctx
    ) == "completed_with_answer"


def test_analytic_task_without_deliverable_not_promoted():
    """分析型任务零交付 → 不提升 (停在提纲不是做完)。"""
    ctx = _ctx(task="分析一下这个项目的架构，并梳理调用链")
    got = _promote_soft_stop("idle_round_limit", _ANSWER, ctx)
    assert got == "idle_round_limit", f"分析型零交付不应提升, 实际 {got!r}"


def test_completion_and_failure_reasons_untouched():
    """完成类/失败类 reason 幂等, 不会被误改。"""
    ctx = _ctx()
    for er in ("completed_with_answer", "deliverable_complete",
               "completion_contract_unmet", "missing_deliverable",
               "llm_timeout", "user_aborted", ""):
        assert _promote_soft_stop(er, _ANSWER, ctx) == er, f"{er!r} 被误改"


def test_promotion_runs_before_persist():
    """源码守卫: 提升必须在 _persist_run_state 之前 (否则快照仍记未完成)。"""
    src = (Path(__file__).resolve().parents[2]
           / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(encoding="utf-8")
    i_promo = src.index("_new_exit = _promote_soft_stop(")
    i_persist = src.index("_persist_run_state(ctx, task_description)")
    assert i_promo < i_persist, (
        "软收尾提升必须在 _persist_run_state 之前, 否则 runs/<sid>/notes.md "
        "仍会记成 idle_round_limit（未完成快照）")


def test_synthetic_answer_not_promoted():
    """合成正文 (LLM 总结 / 单条工具输出 / 机械交代) 不算模型给的答案 → 不提升。

    真实约束来源: `test_regress_no_answer_control_plane_receipt.py` ——
    "机械交代不等于任务成功" (屏幕上必须有话可说 ≠ 任务做完)。
    """
    import types

    for flag in ("_final_answer_synthetic",):
        ctx = _ctx()
        setattr(ctx, flag, True)
        got = _promote_soft_stop("idle_round_limit", _ANSWER, ctx)
        assert got == "idle_round_limit", (
            f"{flag}=True 时不应提升为完成, 实际 {got!r}")


def test_pending_reply_answer_still_promoted():
    """对照面: 非合成 (模型自己的收尾答复) 仍要提升, 防止上一刀砍过头。"""
    import types

    ctx = _ctx()
    ctx._final_answer_synthetic = False
    assert _promote_soft_stop(
        "idle_round_limit", _ANSWER, ctx) == "completed_with_answer"


def test_synthetic_flag_set_at_all_three_fallbacks():
    """源码守卫: 三条收尾兜底都必须打合成标记 (漏一条就会假完成)。"""
    src = (Path(__file__).resolve().parents[2]
           / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(encoding="utf-8")
    assert src.count("_final_answer_synthetic = True") >= 3, (
        "LLM 总结 / 单条工具结果 / 机械交代 三条兜底都要打标, "
        f"实际只找到 {src.count('_final_answer_synthetic = True')} 处")


# ────────────────────────────────────────────────────────────────────────
# 边界: 节点级分不清"上游已产出"和"自己没产出" —— 所以不做验证型特批
#   2026-10-27 试过"验证型任务 + 读过 + 有结论 → 提升", 结果把
#   「写一份分析报告保存到 ~/Desktop/r.md，并确认格式正确」(零交付) 也放行了
#   = 假完成。宁可让混合了"写+确认"的验证节点如实判失败 (答案仍会打印给用户),
#   也不松产出型门槛。
# ────────────────────────────────────────────────────────────────────────


def test_mixed_write_and_verify_task_without_deliverable_stays_failed():
    """混合"写 + 确认"的产出型任务零交付 → 不提升 (防假完成)。"""
    ctx = _ctx(task="写一份分析报告保存到 ~/Desktop/r.md，并确认格式正确")
    ctx.tool_results = [{"tool_call": {"name": "read_file"}, "success": True}]
    got = _promote_soft_stop("idle_round_limit", _ANSWER, ctx)
    assert got == "idle_round_limit", f"产出型零交付不应提升, 实际 {got!r}"


def test_pure_verify_task_without_write_word_promoted():
    """纯验证任务 (文本里没有写入动词) → 正文即交付, 提升。"""
    ctx = _ctx(task="检查 /tmp/out.txt 是否存在，并确认内容是否等于 hello")
    got = _promote_soft_stop("idle_round_limit", _ANSWER, ctx)
    assert got == "completed_with_answer", f"纯验证任务应提升, 实际 {got!r}"


def test_edit_task_without_deliverable_not_promoted():
    """编辑类任务 ("把 README 标题改一下") 零交付 → 不提升。

    2026-10-27 复核发现的漏洞: `_TASK_WRITE_VERBS` 起初只收"写/生成/创建"，
    "改/修改/编辑"这类同样是"要动文件"的动词漏了 → 模型答一句"改好了"就能被
    提升为完成 = 假完成。补上编辑类动词后锁死。
    """
    for task in (
        "把 README 的标题改一下",
        "修改 config/default.yml 的超时值",
        "更新一下这个函数的注释",
        "把 a.py 里的 print 替换成 logger",
        "删掉无用的 import",
        "refactor the parser module",
        "update the changelog",
    ):
        ctx = _ctx(task=task)
        got = _promote_soft_stop("idle_round_limit", _ANSWER, ctx)
        assert got == "idle_round_limit", f"{task!r} 零交付不应提升, 实际 {got!r}"


def test_edit_task_with_real_edit_promoted():
    """编辑类任务真做了 edit_file → 提升 (护栏满足)。"""
    ctx = _ctx(
        task="把 README 的标题改一下",
        tool_results=[{"tool_call": {"name": "edit_file"}, "success": True}],
    )
    assert _promote_soft_stop(
        "idle_round_limit", "已把标题改为 XXX（README.md）", ctx
    ) == "completed_with_answer"
