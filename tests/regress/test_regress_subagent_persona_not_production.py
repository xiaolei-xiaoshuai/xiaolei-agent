# tests/regress/test_regress_subagent_persona_not_production.py
"""回归: 子代理的 persona 提示词不许冒充"任务要求" (2026-10-28 真机).

## 现场

```
$ python cli.py /task "只回答一个字：好。不要调用任何工具"

  ⚠️ 子代理未按预期收尾: 无输出 —— 以下是已拿到的内容
  ⚠️ 你声明任务完成，但系统中没有交付物写入记录。完成声明需要证据：
     先用 write_file 把交付物写入磁盘，然后调用 update_goal(action='complete') 结束。
```

模型第 0 轮就答了「好」（session bbceaa185408 seq 2 的 update_goal reason 原文：
"任务明确要求只回答一个字「好」且不写任何文件"），但用户屏幕上一个字的答案都没有。

## 两个根因

**根因 1（分类污染）**：`spawn_subagent` 传给 `run_react` 的 `task_description` 是
**persona 提示词 + 用户任务** 的拼接体（`full_task`），里面写满
`write` / `create` / `generate` / `report` / `output`。完成门拿它跑
`_PRODUCTION_KEYWORDS` 关键词判定 → **任何子代理任务都被判成"产出型"** →
纯问答也被要求写交付物 → 写不出（或不肯违背"不要调用任何工具"）→ 零交付驳回。
修复：分类统一走 `_classification_task(ctx)`，它优先 `_goal_anchor`
（spawn 传入的原始任务原文，非拼接体）。

**根因 2（答案被系统话术顶掉）**：`zero_deliverable_blocked` 分支直接把
`ctx.final_answer` 写成**给模型看的指令文本**，模型说过的话全丢。
修复：保留模型最后一条非空正文（`_last_assistant_text`，跳过系统驳回话术），
后面追加一行驳回说明；`exit_reason` 仍是 `missing_deliverable`（绝不假完成）。

守的是：**真正的产出型任务照旧被拦**（不许被本修复顺手放水）。
"""

from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _GATE_NUDGE_PREFIXES,
    _classification_task,
    _last_assistant_text,
    _postcondition_gate,
)

_PERSONA = (
    "You are a general-purpose developer agent.\n"
    "Your strengths:\n"
    "- Executing end-to-end workflows autonomously — research → plan → build → verify\n"
    "- Writing code, creating files, generating reports, saving output\n"
    "\n=== 用户任务 ===\n"
)

_QA_TASK = "只回答一个字：好。不要调用任何工具"
_PROD_TASK = "生成一份 gateway 目录分析报告，用 write_file 写到 /tmp/gateway.md"


def _ctx(**kw):
    base = dict(
        task_description=_PERSONA + _QA_TASK,
        _goal_anchor=_QA_TASK,
        _is_subagent=True,
        _agent_declared_complete=True,
        final_answer="",
        _pending_reply="",
        tool_results=[],
        task_progress=None,
        disallowed_tools=None,
        _filtered_tools=None,
        tool_defs=None,
        plan=[],
        _blocked_streak=0,
        exit_reason="",
        _deliverable_verified=False,
        _conversation_history=[
            {"role": "user", "content": _PERSONA + _QA_TASK},
            {"role": "assistant", "content": "好"},
        ],
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ── ① 分类只看用户原任务 ─────────────────────────────────────

def test_classification_uses_goal_anchor_not_persona():
    """persona 里的 write/create/report/output 不许参与任务分类。"""
    ctx = _ctx()
    assert _classification_task(ctx) == _QA_TASK
    assert "developer agent" not in _classification_task(ctx)


def test_qa_task_under_persona_is_not_production():
    """纯问答 + persona 拼接体 → 不许被判成产出型, 更不许被完成门驳回。"""
    ctx = _ctx()
    should_continue, reason = _postcondition_gate(ctx)

    assert should_continue is False, (
        f"纯问答任务被 persona 判成产出型而驳回: reason={reason!r}"
    )
    assert reason in ("non_production", "readonly_agent_text_answer", ""), reason
    assert ctx.exit_reason != "missing_deliverable"


def test_real_production_task_still_blocked():
    """反向对照: 真·产出型任务 (原始任务里有 write_file/报告) 照旧被拦。"""
    ctx = _ctx(
        task_description=_PERSONA + _PROD_TASK,
        _goal_anchor=_PROD_TASK,
        _conversation_history=[
            {"role": "user", "content": _PROD_TASK},
            {"role": "assistant", "content": "我已经分析完三个模块，结论如下：……"},
        ],
    )
    should_continue, reason = _postcondition_gate(ctx)

    assert should_continue is True
    assert reason == "zero_deliverable_blocked"
    assert ctx.exit_reason == "missing_deliverable", "不许假完成"


# ── ② 驳回时不许丢掉模型的答案 ───────────────────────────────

def test_blocked_gate_keeps_model_answer():
    """驳回说明是给用户看的补充, 不能顶掉模型真正说过的话。"""
    ctx = _ctx(
        task_description=_PERSONA + _PROD_TASK,
        _goal_anchor=_PROD_TASK,
        _conversation_history=[
            {"role": "user", "content": _PROD_TASK},
            {"role": "assistant", "content": "我已经分析完三个模块，结论如下：认证走 JWT。"},
        ],
    )
    _postcondition_gate(ctx)

    assert "认证走 JWT" in ctx.final_answer, (
        f"模型的答案被系统话术顶掉了: {ctx.final_answer!r}"
    )
    assert "未通过完成门" in ctx.final_answer


def test_gate_nudge_never_treated_as_answer():
    """系统驳回话术本身不许被当成"模型的答案"回放 (否则屏幕上只剩它)。"""
    nudge = "⚠️ 你声明任务完成，但系统中没有交付物写入记录。"
    ctx = _ctx(_conversation_history=[
        {"role": "assistant", "content": "好"},
        {"role": "assistant", "content": nudge},
    ])

    assert _last_assistant_text(ctx) == "好"
    assert nudge.startswith(_GATE_NUDGE_PREFIXES), "驳回话术前缀表没覆盖这条话术"


def test_last_assistant_text_handles_segmented_content():
    """content 为分段列表 (Anthropic 风格) 时也要取到正文。"""
    ctx = _ctx(_conversation_history=[
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "…"},
            {"type": "text", "text": "分段里的正文"},
        ]},
    ])
    assert _last_assistant_text(ctx) == "分段里的正文"


# ── ③ 所有分类函数都只看原任务 ───────────────────────────────

def test_task_demands_write_ignores_persona():
    """persona 里的 "Writing code, creating files" 不许被判成"任务要求写文件"。

    2026-10-28: `_task_demands_write` 直读 `ctx.task_description` → 子代理恒为 True
    → `_promote_soft_stop` 永不提升 → 有正文也落 idle_round_limit → success=False
    → spawn 判"未返回有效结果" → 用户屏幕上一个字都没有。
    """
    from core.multi_agent_v2.agents.react_core import _task_demands_write

    assert _task_demands_write(_ctx()) is False, "persona 的写入动词被当成任务要求"
    # 反向对照: 真要求写文件的任务照旧识别
    assert _task_demands_write(
        _ctx(task_description=_PERSONA + _PROD_TASK, _goal_anchor=_PROD_TASK)
    ) is True


def test_soft_stop_promoted_for_qa_subagent():
    """子代理有正文的软收尾 → 提升为完成 (不再因为没调 update_goal 判失败)。"""
    from core.multi_agent_v2.agents.react_core import _promote_soft_stop

    assert _promote_soft_stop("idle_round_limit", "好", _ctx()) == "completed_with_answer"
