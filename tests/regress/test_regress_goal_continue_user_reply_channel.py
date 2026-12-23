"""回归: goal_continue 弹窗「末句 + 自定义输入通道」（2026-12-18 P0-B，治"弹窗只见原话 + 重驱后原样重问"）

## 现场

会话 48c6f585（oil-pipe）：agent 停在「给你 3 条路，回复数字就行（1/2/3）」菜单上
以 `completed_with_answer` 收尾、todos 0/5 未做 → goal-continue 弹窗只回显任务原话
（40 字 label 截断），没有判词、没有"停在哪"；用户选「继续」后重驱文本也不带
"别重问"约束 → 内层 agent 原样重列 1/2/3 菜单 → 弹窗再弹（A/B 两通道无共享状态）。

## 改法（本文件守卫四条可单测链）

1. **`_goal_continue_last_line(ctx)`**（react_core 单一来源）：final_answer 最后一条
   非空行（剥 markdown 装饰 + 40 字截断）→ 弹窗 question/选项 description 加
   「停在：「…」」段 + 出口 meta 键 `goal_continue_last_line`（work_agent 白名单同批）。
2. **`_gc_continuation_instruction` 末句段**：meta 带 last_line →
   「上轮收尾时 agent 最后一句：「…」」。
3. **自定义输入通道**（P0.5，用户拍板"为什么不让用户自己输入"）：两处 goal_continue
   弹窗 `allow_custom=True`；用户作答（select_option 自定义返回裸 str）经
   `meta["goal_continue_user_reply"]` 进续跑指令 → 「用户已回答：「…」→ 直接按此
   结论行动，不要重问、不要再列选项」（11-30 D 通道教训：重驱正文必须送进内层，
   否则内层在交接点原样重问）；未作答仅确认继续 → 附「别重问」硬约束段。
4. **全空 meta → 逐字等于旧文案**（P0-A 老断言不破，交叉守卫）。

## 红验证

删 `_goal_continue_last_line` 段 / 翻回 `allow_custom=False` / 删 reply 透传 → 本文件红。
"""
import re

import cli.handlers.chat_handler as _ch
from core.multi_agent_v2.agents.react_core import (
    _goal_continue_last_line,
    _mount_goal_continue_confirm,
)


class _Cctx:
    """goal_continue 末句/作答通道用最小 ctx（同 test_regress_goal_continue_popup_verdict
    的 _Vctx，末句段多一个 final_answer 关注点）。"""

    def __init__(self, task="写一个排序脚本", final_answer="", todos=None,
                 mismatch_reasons=None):
        self.task_description = task
        self.final_answer = final_answer
        self._is_subagent = False
        self._verification_blocked = False
        self.clarification_options = None
        self.clarification_question = None
        self._claim_mismatch_reasons = list(mismatch_reasons) if mismatch_reasons else None
        self.active_todos = todos or []
        self._goal_continue_reason = ""
        self._goal_continue_pending = []


class _PO:
    """PickedOption 替身（只 select_option 归一需要的 action 面）。"""

    def __init__(self, action, label="继续执行「t」"):
        self.action = action
        self.label = label


# ── 1. _goal_continue_last_line 单一来源（react_core）────────────

def test_last_line_from_menu_final_answer():
    """多行菜单收尾 → 取最后一行（"停在哪"的断点语义）。"""
    ctx = _Cctx(final_answer=(
        "三条路：\n1. 修 jar 路径\n2. 换启动脚本\n3. 先放弃\n"
        "回复数字就行（1/2/3）"))
    assert _goal_continue_last_line(ctx) == "回复数字就行（1/2/3）"


def test_last_line_markdown_stripped_and_truncated():
    """markdown 装饰剥离 + 40 字截断（与 label 口径一致）。"""
    ctx = _Cctx(final_answer="**" + "长" * 60 + "**")
    out = _goal_continue_last_line(ctx)
    assert out == "长" * 40 + "…"
    assert "**" not in out


def test_last_line_empty_when_no_final_answer():
    """空 final_answer → ""（弹窗退回旧文案，老断言不破）。"""
    assert _goal_continue_last_line(_Cctx(final_answer="")) == ""
    assert _goal_continue_last_line(_Cctx(final_answer="\n  \n")) == ""


def test_last_line_skips_blank_lines():
    """尾部空行不计入（取**最后一条非空**行）。"""
    ctx = _Cctx(final_answer="停在提问\n\n\n")
    assert _goal_continue_last_line(ctx) == "停在提问"


# ── 2. 弹窗 question / meta 槽带末句 ─────────────────────────────

def test_popup_question_shows_last_line():
    """final_answer 非空 → question 尾段「停在：「…」」（与判词段并列）。"""
    ctx = _Cctx(final_answer="1. 修 A\n2. 修 B\n回复数字就行（1/2/3）")
    flag, label, _ = _mount_goal_continue_confirm(ctx, "some_future_exit_reason")
    assert flag is True
    q = ctx.clarification_question or ""
    assert f"任务「{label}」未完成，是否继续执行？" in q
    assert "停在：" in q and "回复数字就行（1/2/3）" in q
    # 选项 description 同段（TUI 方块渲染路径）
    _acc = ctx.clarification_options[0]
    assert "停在：" in (_acc.get("description") or "")


def test_popup_last_line_meta_slot():
    """ctx._goal_continue_last_line 留槽（出口 meta → work_agent → CLI 的键值来源）。"""
    ctx = _Cctx(final_answer="停在提问：「选路」")
    _, _, _ = _mount_goal_continue_confirm(ctx, "round_limit")
    assert ctx._goal_continue_last_line == "停在提问：「选路」"
    # 无收尾句 → 空串（不挂键值也安全：meta 侧 getattr 默认 ""）
    ctx2 = _Cctx(final_answer="")
    _, _, _ = _mount_goal_continue_confirm(ctx2, "round_limit")
    assert ctx2._goal_continue_last_line == ""


# ── 3. 续跑指令：末句段 + 用户作答通道 + 「别重问」约束 ────────────

def test_instruction_shows_last_line_and_no_reask_clause():
    """只有末句（无判词/无作答）→ 末句段 + 「别重问」硬约束段。"""
    meta = {"goal_continue_last_line": "回复数字就行（1/2/3）"}
    out = _ch._gc_continuation_instruction("打开 oil-pipe", meta)
    assert "上轮收尾时 agent 最后一句：「回复数字就行（1/2/3）」" in out
    assert "不要重问" in out
    assert "自行选定路径直接执行" in out


def test_instruction_with_user_reply_actionable_clause():
    """自定义输入作答 → 「用户已回答：…→ 直接按此结论行动」，且不带未作答段。"""
    meta = {"goal_continue_last_line": "回复数字就行（1/2/3）",
            "goal_continue_user_reply": "2"}
    out = _ch._gc_continuation_instruction("打开 oil-pipe", meta)
    assert "用户已回答：「2」" in out
    assert "直接按此结论行动，不要重问、不要再列选项" in out
    # 有作答时不再附"未追加回答"段（两段互斥）
    assert "用户未追加回答即选择继续" not in out


def test_instruction_reply_coexists_with_verdict():
    """作答 + 判词/pending 并存 → 三段全在（判词在前，作答是最高语义）。"""
    meta = {"goal_continue_reason": "端口 9200 声称已开但无探活回执",
            "goal_continue_pending": ["启动服务", "写自检脚本"],
            "goal_continue_user_reply": "都先放着，只看 jar"}
    out = _ch._gc_continuation_instruction("t", meta)
    assert "上次未完成原因：端口 9200 声称已开但无探活回执" in out
    assert "剩余未做：启动服务；写自检脚本" in out
    assert "用户已回答：「都先放着，只看 jar」" in out


def test_instruction_legacy_byte_identical_when_all_empty():
    """全空 meta → 逐字等于 P0-A 之前的旧文案（交叉守卫，P0-A 老断言不破）。"""
    assert _ch._gc_continuation_instruction("打开 oil-pipe", {}) == \
        "打开 oil-pipe（用户确认继续，把上次没做完的补齐）"


def test_reply_from_select_normalization():
    """_gc_reply_from_select：自定义=裸 str / 常规=PickedOption / 取消=None。"""
    assert _ch._gc_reply_from_select(" 2 ") == (True, "2")
    assert _ch._gc_reply_from_select("") == (False, "")
    assert _ch._gc_reply_from_select(_PO("accepted")) == (True, "")
    assert _ch._gc_reply_from_select(_PO("edited")) == (True, "")
    assert _ch._gc_reply_from_select(_PO("rejected")) == (False, "")
    assert _ch._gc_reply_from_select(None) == (False, "")
    # 未知对象（异常兜底路径）→ 不认（宁漏勿误续）
    assert _ch._gc_reply_from_select(object()) == (False, "")


# ── 4. 源码结构守卫 ──────────────────────────────────────────────

def test_both_sites_open_custom_input():
    """两处 goal_continue 弹窗都开自定义输入（P0.5）；旧 allow_custom=False 不许回来。"""
    src = open("cli/handlers/chat_handler.py", encoding="utf-8").read()
    assert src.count("multi=False, allow_custom=True") == 2, \
        "两处 goal_continue 弹窗必须都开 allow_custom=True（治作答通道缺失）"
    assert "multi=False, allow_custom=False" not in src, \
        "goal_continue 弹窗不许翻回裸二值（作答通道断掉的老病）"
    # 作答归一 + 透传各两处（数调用/赋值点，防 docstring 里的键名提及误计）
    assert src.count("_gc_ok, _gc_reply = _gc_reply_from_select(_gc_sel)") == 2
    assert src.count('meta["goal_continue_user_reply"] = _gc_reply') == 2
    # helper 调用面不变（P0-A 守卫 test_chat_handler_followup_sites_use_helper 的
    # 口径依赖它）
    assert src.count("_gc_continuation_instruction(_gc_task, meta)") == 2


def test_run_react_meta_dict_has_last_line_slot():
    """react_core 出口 meta 挂 goal_continue_last_line 键，值来自 ctx 槽位。"""
    src = open("core/multi_agent_v2/agents/react_core.py", encoding="utf-8").read()
    m = re.search(r'"goal_continue_last_line":\s*([^,\n]+),', src)
    assert m, "出口 meta 缺 goal_continue_last_line 键"
    assert "ctx" in m.group(1), f"值未来自 ctx 槽: {m.group(1)!r}"
    # 槽位填充点在 _mount_goal_continue_confirm（不是凭空写死）
    assert "ctx._goal_continue_last_line = _last_line" in src


def test_work_agent_whitelist_has_last_line():
    """work_agent 透传白名单含 goal_continue_last_line（末句到 CLI 的最后一跳）。"""
    src = open("core/multi_agent_v2/agents/base/work_agent.py", encoding="utf-8").read()
    m = re.search(r'\*\*\{k: result\[k\] for k in \(([^)]+)\)', src, re.S)
    assert m, "work_agent metadata 白名单结构丢失"
    assert '"goal_continue_last_line"' in m.group(1)


def test_work_agent_passes_last_line_metadata(monkeypatch):
    """端到端白名单：run_unified 带 goal_continue_last_line → ar.metadata 有键。"""
    import asyncio
    from core.multi_agent_v2.agents import unified_agent
    from core.multi_agent_v2.agents.base.models import Task
    from core.multi_agent_v2.agents.base.work_agent import WorkAgent

    _ctrl = {
        "success": False,
        "answer": "还没做完",
        "error": "",
        "exit_reason": "round_limit",
        "iterations": 3,
        "goal_continue": True,
        "goal_continue_task": "打开 oil-pipe",
        "goal_continue_retries": 1,
        "goal_continue_reason": "",
        "goal_continue_pending": ["启动服务"],
        "goal_continue_last_line": "回复数字就行（1/2/3）",
    }

    async def _fake_run_unified(*a, **k):
        return dict(_ctrl)

    monkeypatch.setattr(unified_agent, "run_unified", _fake_run_unified)
    wa = WorkAgent()
    ar = asyncio.run(wa._execute_fast(Task(task_id="t4", type="code",
                                           description="打开 oil-pipe")))
    assert ar.metadata.get("goal_continue_last_line") == "回复数字就行（1/2/3）"
