"""回归: goal_continue 弹窗判词通道（2026-12-18 P0-A，治"敷衍弹窗"）

## 现场

会话 30a3f407 / oil-pipe 9c50ab1e 弹窗：「任务「/Users/Admin/Desktop/oil-pipe 你看看
怎么打开这个…」未完成，是否继续执行？」—— 只显示用户原话（40 字 label），不显示
**具体哪条没通过**。用户批评"非常敷衍"。

## 根因（三位一体分析，见 Hermes 2026-12-18 战略修复方案）

- `_goal_completed` 账本对账 mismatch 只置 `ctx._claim_mismatch=True` + logger.warning，
  **reasons 从不进弹窗**；
- 弹窗问句模板写死 `f"任务「{_label}」未完成，是否继续执行？"`，选项无 description；
- 出口 meta 无判词槽，CLI 续跑只能拿 label 盲续；
- `XIAOLEI_CHECKPOINT_TRUTH` 默认 0，账本对账在生产根本不开 → mismatch 连日志都不打。

## 改法（本文件守卫三条可单测链）

1. **`_goal_continue_reasons(ctx, exit_reason)`**（react_core 单一来源）：
   ① `_claim_mismatch_reasons`（账本对账，最高语义）；② exit_reason 人话归因表；
   ③ active_todos 未 done 项（各截 24 字、最多 6 条）。全空 → ("", [])，弹窗退旧文案。
2. **`_mount_goal_continue_confirm`**：判词 + pending 拼进 question 尾部 + 选项
   description + `ctx._goal_continue_reason/_goal_continue_pending`（出口 meta 槽）。
   **无判词时 question/options 逐字等于旧文案**（老断言不破）。
3. **chat_handler `_gc_continuation_instruction(task, meta)`**：有判词 →
   `「{task}（用户确认继续，把上次没做完的补齐）。上次未完成原因：…。剩余未做：…」`；
   无判词 → 逐字等于旧文案。

## 红验证

删 react_core 判词通道（`_goal_continue_reasons` 恒返回 ("", [])）或删 chat_handler
helper 的判词拼接 → 本文件断言红。
"""
import asyncio
import ast
import re

from core.multi_agent_v2.agents.react_core import (
    _mount_goal_continue_confirm,
    _goal_continue_reasons,
    _GOAL_CONTINUE_EXIT_LINES,
)
from core.multi_agent_v2.agents.base.models import Task
from core.multi_agent_v2.agents.base.work_agent import WorkAgent

import cli.handlers.chat_handler as _ch


class _Vctx:
    """goal_continue 判词通道用最小 ctx（比 test_regress_goal_continue_confirm_popup
    的 _FakeCtx 多账本/pending 槽位）。"""

    def __init__(self, task="写一个排序脚本", final_answer="还没做完",
                 is_subagent=False, verification_blocked=False,
                 mismatch_reasons=None, todos=None):
        self.task_description = task
        self.final_answer = final_answer
        self._is_subagent = is_subagent
        self._verification_blocked = verification_blocked
        self.clarification_options = None
        self.clarification_question = None
        self._claim_mismatch_reasons = list(mismatch_reasons) if mismatch_reasons else None
        self.active_todos = todos or []
        self._goal_continue_reason = ""
        self._goal_continue_pending = []


# ── 1. _goal_continue_reasons 单一来源 ─────────────────────────

def test_reasons_mismatch_first():
    """账本对账 reasons 优先于 exit 归因。"""
    ctx = _Vctx(mismatch_reasons=["端口 9200 声称已开但无跑绿探活回执"])
    reason, pending = _goal_continue_reasons(ctx, "no_progress_8_rounds")
    assert "端口 9200 声称已开但无跑绿探活回执" in reason
    assert "连续 8 轮" not in reason


def test_reasons_fallback_exit_line_when_no_mismatch():
    """无账本对账 → 用 exit_reason 人话归因表。"""
    ctx = _Vctx()
    reason, _ = _goal_continue_reasons(ctx, "no_progress_8_rounds")
    assert reason == _GOAL_CONTINUE_EXIT_LINES["no_progress_8_rounds"]
    assert reason == "连续 8 轮无实质进展"


def test_reasons_unknown_exit_empty():
    """未收录的 exit_reason 不瞎编归因（返回空串）。"""
    ctx = _Vctx()
    reason, _ = _goal_continue_reasons(ctx, "some_future_exit_reason")
    assert reason == ""


def test_pending_from_active_todos():
    """active_todos 未 done 项进判词清单；done 项不进。"""
    todos = [
        {"content": "启动 9200 服务", "status": "pending"},
        {"content": "写自检脚本", "status": "in_progress"},
        {"content": "已完成的项", "status": "completed"},
    ]
    ctx = _Vctx(todos=todos)
    _, pending = _goal_continue_reasons(ctx, "round_limit")
    assert "启动 9200 服务" in pending
    assert "写自检脚本" in pending
    assert "已完成的项" not in pending


def test_pending_truncation_and_cap():
    """pending 每项截 24 字 + 最多 6 条。"""
    long_content = "这是一个非常非常非常非常长的待办事项内容超过二十四字"
    todos = [{"content": long_content, "status": "pending"}] + [
        {"content": f"第{i}项", "status": "pending"} for i in range(10)
    ]
    ctx = _Vctx(todos=todos)
    _, pending = _goal_continue_reasons(ctx, "round_limit")
    assert len(pending) == 6, f"pending 上限 6: {pending!r}"
    assert pending[0].endswith("…")
    assert len(pending[0]) == 25  # 24 + 省略号


def test_reason_all_empty_returns_empty_tuple():
    """全空 → ("", [])，弹窗退旧文案。"""
    ctx = _Vctx()
    assert _goal_continue_reasons(ctx, "some_future_exit_reason") == ("", [])


# ── 2. _mount_goal_continue_confirm 弹窗判词 ─────────────────────

def test_popup_question_contains_reason_and_pending():
    """有判词 + pending 时，question 带「未完成原因」「剩余未做」。"""
    ctx = _Vctx(mismatch_reasons=["端口 9200 无探活回执"],
                todos=[{"content": "启动服务", "status": "pending"}])
    flag, label, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is True
    q = ctx.clarification_question or ""
    assert "任务「" + label + "」未完成，是否继续执行？" in q
    assert "未完成原因：端口 9200 无探活回执" in q
    assert "剩余未做 1 项" in q and "启动服务" in q
    # 选项 description 带判词（TUI 方块渲染路径）
    _opt0 = ctx.clarification_options[0]
    assert "未完成原因" in (_opt0.get("description") or "")


def test_popup_no_verdict_keeps_legacy_question():
    """无判词（未知 exit + 无 todos + 无对账 + **无收尾句**）→ question 逐字等于旧文案。

    2026-12-18 P0-B 迁移：P0-B 给 question 尾部加「停在：「末句」」段（final_answer
    非空时），本测试语义从"无判词"收窄为"无判词且无收尾句" → final_answer=""。
    末句段的正向断言在 test_regress_goal_continue_user_reply_channel.py。"""
    ctx = _Vctx(task="写一个排序脚本", final_answer="")
    flag, label, _ = _mount_goal_continue_confirm(ctx, "some_future_exit_reason")
    assert flag is True
    assert ctx.clarification_question == f"任务「{label}」未完成，是否继续执行？"
    # 选项 description 非空（rejected 项固定说明）但 accepted 项无判词段
    _acc = ctx.clarification_options[0]
    assert "未完成原因" not in (_acc.get("description") or "")
    assert "停在" not in (_acc.get("description") or "")


def test_popup_no_verdict_rejected_desc_kept():
    """收手选项的 description 是固定说明（与判词无关）。"""
    ctx = _Vctx()
    flag, _, _ = _mount_goal_continue_confirm(ctx, "round_limit")
    assert flag is True
    _rej = [o for o in ctx.clarification_options if o.get("action") == "rejected"][0]
    assert "保留改动" in (_rej.get("description") or "")


def test_popup_stores_meta_slots():
    """ctx._goal_continue_reason/_goal_continue_pending 留槽供出口 meta。"""
    ctx = _Vctx(mismatch_reasons=["r1", "r2"],
                todos=[{"content": "做A", "status": "pending"},
                       {"content": "做B", "status": "in_progress"}])
    _, _, _ = _mount_goal_continue_confirm(ctx, "round_limit")
    assert ctx._goal_continue_reason
    assert "r1" in ctx._goal_continue_reason and "r2" in ctx._goal_continue_reason
    assert ctx._goal_continue_pending == ["做A", "做B"]


def test_popup_meta_slots_empty_when_no_verdict():
    ctx = _Vctx()
    _, _, _ = _mount_goal_continue_confirm(ctx, "some_future_exit_reason")
    assert ctx._goal_continue_reason == ""
    assert ctx._goal_continue_pending == []


# ── 3. chat_handler 续跑指令判词 ─────────────────────────────────

def test_chat_handler_instruction_with_verdict():
    meta = {
        "goal_continue_reason": "端口 9200 声称已开但无探活回执",
        "goal_continue_pending": ["启动服务", "写自检脚本"],
    }
    out = _ch._gc_continuation_instruction("打开 oil-pipe", meta)
    assert out.startswith("打开 oil-pipe（用户确认继续，把上次没做完的补齐）")
    assert "上次未完成原因：端口 9200 声称已开但无探活回执" in out
    assert "剩余未做：启动服务；写自检脚本" in out


def test_chat_handler_instruction_without_verdict_legacy():
    """无判词 → 逐字等于旧文案（老行为不破）。"""
    out = _ch._gc_continuation_instruction("打开 oil-pipe", {})
    assert out == "打开 oil-pipe（用户确认继续，把上次没做完的补齐）"


def test_chat_handler_instruction_pending_capped_at_6():
    meta = {"goal_continue_reason": "", "goal_continue_pending": [f"p{i}" for i in range(10)]}
    out = _ch._gc_continuation_instruction("t", meta)
    assert "p5" in out and "p6" not in out


# ── 4. 出口 meta dict 判词槽（源码结构守卫）──────────────────────

def test_run_react_meta_dict_has_verdict_slots():
    """react_core 出口 meta 必须挂 goal_continue_reason/pending 两键，
    且值来自 ctx 槽位（不是凭空写死）。"""
    src = open("core/multi_agent_v2/agents/react_core.py", encoding="utf-8").read()
    m = re.search(r'"goal_continue_reason":\s*([^,\n]+),', src)
    assert m, "出口 meta 缺 goal_continue_reason 键"
    assert "ctx" in m.group(1), f"值未来自 ctx 槽: {m.group(1)!r}"
    m2 = re.search(r'"goal_continue_pending":\s*([^,\n]+),', src)
    assert m2, "出口 meta 缺 goal_continue_pending 键"
    assert "ctx" in m2.group(1), f"值未来自 ctx 槽: {m2.group(1)!r}"


def test_chat_handler_followup_sites_use_helper():
    """chat_handler 两处 goal_continue 续跑点都走 _gc_continuation_instruction，
    不再裸拼 f-string（判词丢失的老病）。"""
    src = open("cli/handlers/chat_handler.py", encoding="utf-8").read()
    assert src.count("_gc_continuation_instruction(_gc_task, meta)") == 2, \
        "两处续跑点必须都走判词 helper"
    # helper 自身存在且被 import 可见（模块级函数）
    ast.parse(src)


def test_work_agent_passes_verdict_metadata(monkeypatch):
    """work_agent 透传白名单含 goal_continue_reason/pending（判词到 CLI 的最后一跳）。"""
    from core.multi_agent_v2.agents import unified_agent

    _ctrl = {
        "success": False,
        "answer": "还没做完",
        "error": "",
        "exit_reason": "no_progress_8_rounds",
        "iterations": 3,
        "goal_continue": True,
        "goal_continue_task": "打开 oil-pipe",
        "goal_continue_retries": 1,
        "goal_continue_reason": "端口 9200 声称已开但无探活回执",
        "goal_continue_pending": ["启动 9200"],
    }
    async def _fake_run_unified(*a, **k):
        return dict(_ctrl)
    monkeypatch.setattr(unified_agent, "run_unified", _fake_run_unified)

    wa = WorkAgent()
    task = Task(task_id="t3", type="code", description="打开 oil-pipe")
    ar = asyncio.run(wa._execute_fast(task))
    md = ar.metadata
    assert md.get("goal_continue_reason") == "端口 9200 声称已开但无探活回执"
    assert md.get("goal_continue_pending") == ["启动 9200"]


def test_existing_popup_guard_still_green():
    """老守卫口径不破：有判词时 question 前段仍是旧问句（断言兼容）。"""
    ctx = _Vctx(mismatch_reasons=["x"])
    flag, label, _ = _mount_goal_continue_confirm(ctx, "round_limit")
    assert flag is True
    q = ctx.clarification_question
    assert "未完成" in q, f"老守卫断言「未完成」必须在 question 里: {q!r}"
