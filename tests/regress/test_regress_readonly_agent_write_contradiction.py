# tests/regress/test_regress_readonly_agent_write_contradiction.py
"""回归: "只读 agent + 要求写文件" 的结构性矛盾不许把子代理逼成死循环 (2026-10-22).

## 现场 (mini6 e2e, 2026-10-22 19:02~19:25, 1492s)

主代理把整包任务派给 `explore` 子代理：

    分析 gateway 目录 → 用 write_file 写到 /tmp/gateway_analysis6.md

而 `explore` 的 `disallowed` 里就有 `write_file`（只读是设计，没错）。于是同一条死路
走了两遍：

```
19:02:55  派第 1 个 explore
19:17:29  子代理 update_goal(complete)，正文 1890 字（报告已经写出来了）
19:17:52  Stall guard: "已声明完成但零交付物" → 注入"立刻 write_file" (1/1)
          ← 它调不了 write_file，这条指令永远执行不了
19:18:17  硬超时 900s（每轮 LLM 70~120s，全烧在复盘/重试上）
19:18:12  主代理改派第 2 个 explore（提示词加了"5-8 次工具调用内完成"）
19:22:58  子代理 update_goal(progress)，正文里写"write_file 被禁用, 请主代理落盘"
19:24:48  P0-3 guard: production task without deliverable → 逼续轮
19:25:0x  LLM 只能重读同一批 10 个文件 → Layer 6a 判"5 次相同调用"硬杀, answer 为空
19:25:51  主代理自己读 4 个文件、自己 write_file 一遍
```

结论：**"交付物缺失"对只读 agent 是不可满足的门**。任何"逼它写盘"的机制在这类
运行里都退化成"逼它重读"。修复不是放宽权限，而是让系统认这个事实：

| # | 改动 | 位置 |
|---|---|---|
| ① | `_agent_cannot_write(ctx)`：从 disallowed / 实际工具表判定该 agent 能否写文件 | `react_core.py` |
| ② | stall guard 对只读 agent 直接 `accept`（不做一次注定失败的 write_file 强推） | `_declared_answer_stall_action` |
| ③ | 两处 "production + 无交付物 → 继续逼" 的续轮门改判"实质正文即完成" | `_text_answer_acceptable` |
| ④ | `_postcondition_gate` 的"零交付"分支对只读 agent 收下正文（`completed_with_answer`） | `_postcondition_gate` |
| ⑤ | 预算 60% 收尾提示：只读 agent 改成"把正文写完整"，不是"立刻 write_file" | `_budget_wrapup_nudge` |
| ⑥ | 派单时把矛盾说清楚：正文返回完整内容，落盘由 harness 代笔（spawn 已有 `deliverable_materialized`） | `spawn._readonly_delivery_note` |

守的是：**能写的 agent 行为完全不变**（②③④⑤ 的 writable 分支照旧逼写盘）。
"""

from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.react_core import (
    _agent_cannot_write,
    _budget_wrapup_nudge,
    _declared_answer_stall_action,
    _postcondition_gate,
    _text_answer_acceptable,
)
from core.multi_agent_v2.agents.subagent.spawn import _readonly_delivery_note

_LONG_ANSWER = (
    "## gateway 目录模块分析\n\n"
    "| 模块 | 职责 |\n|---|---|\n"
    "| `config.py` | `GatewayConfig` 数据类，读 `GATEWAY_HOST` / `GATEWAY_PORT` |\n"
    "| `deps.py` | 集中管理 `app.state` 单例访问器（get_* 一族） |\n"
    "| `app.py` | `create_app()` 组装中间件 + 路由，`lifespan` 管运行时 |\n\n"
    "认证走 `auth/`（JWT + 本地 provider），路由按业务域拆在 `routers/`。\n" * 4
)

_READONLY_DISALLOWED = ["write_file", "edit_file", "execute_shell", "execute_python"]
_TASK_WITH_FILE = (
    "只分析 /repo/app/gateway 目录，把每个模块的职责整理成 Markdown，"
    "用 write_file 写到 /tmp/gateway_analysis.md"
)


def _ctx(**kw):
    base = dict(
        task_description="分析 gateway 目录并产出一份 Markdown 报告",
        disallowed_tools=None,
        _filtered_tools=None,
        tool_defs=None,
        plan=[],
        _agent_declared_complete=True,
        final_answer="",
        tool_results=[],
        task_progress=None,
        _pending_reply=_LONG_ANSWER,
        _blocked_streak=0,
        _deliverable_verified=False,
        _is_subagent=True,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _readonly_ctx(**kw):
    base = dict(disallowed_tools=list(_READONLY_DISALLOWED))
    base.update(kw)
    return _ctx(**base)


# ── ① 能力判定 ───────────────────────────────────────────────

def test_readonly_profile_detected_from_disallowed():
    assert _agent_cannot_write(_readonly_ctx()) is True


def test_write_capability_detected_from_tool_table():
    """disallowed 没写、但实际工具表里没有 write_file → 同样算不能写。"""
    ctx = _ctx(
        disallowed_tools=["task"],
        _filtered_tools=[SimpleNamespace(name="read_file"), SimpleNamespace(name="search_files")],
    )
    assert _agent_cannot_write(ctx) is True


def test_main_agent_not_marked_readonly():
    """判定不出来时按"能写"处理 —— 主代理/常规 agent 行为必须完全不变。"""
    assert _agent_cannot_write(_ctx()) is False
    ctx = _ctx(_filtered_tools=[SimpleNamespace(name="write_file")])
    assert _agent_cannot_write(ctx) is False


# ── ② stall guard 不再空推 write_file ────────────────────────

def test_stall_guard_accepts_text_for_readonly_agent():
    ctx = _readonly_ctx()
    action, text = _declared_answer_stall_action(ctx)
    assert action == "accept"          # 不是 "nudge"（那条强推对只读 agent 永远失败）
    assert text.startswith("## gateway 目录模块分析")
    # 强推标记不得被消耗：逻辑上从未强推过
    assert getattr(ctx, "_declared_write_nudge_used", False) is False


def test_stall_guard_still_nudges_writable_agent():
    ctx = _ctx()
    action, text = _declared_answer_stall_action(ctx)
    assert action == "nudge"
    assert len(text) > 150


# ── ③ 续轮门的文字答案判据 ───────────────────────────────────

def test_text_answer_acceptable_for_readonly_without_declared_complete():
    """mini6 第 2 版就是 update_goal(progress) 收尾 —— 也必须算可接受。"""
    ctx = _readonly_ctx(_agent_declared_complete=False)
    assert _text_answer_acceptable(ctx, _LONG_ANSWER) is True


def test_text_answer_not_acceptable_for_writable_without_declared_complete():
    ctx = _ctx(_agent_declared_complete=False)
    assert _text_answer_acceptable(ctx, _LONG_ANSWER) is False


def test_short_text_not_acceptable_even_for_readonly():
    ctx = _readonly_ctx(_agent_declared_complete=False)
    assert _text_answer_acceptable(ctx, "已完成。") is False


# ── ④ 完成门放行 ─────────────────────────────────────────────

def test_postcondition_gate_accepts_readonly_text_answer():
    ctx = _readonly_ctx()
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is False
    assert reason == "readonly_agent_text_answer"
    assert ctx.final_answer.startswith("## gateway 目录模块分析")
    assert ctx.exit_reason == "completed_with_answer"


def test_postcondition_gate_still_blocks_writable_agent():
    """能写却零交付物 → 老逻辑照旧拦截（不许被本修复顺手放水）。"""
    ctx = _ctx()
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is True
    assert reason == "zero_deliverable_blocked"
    assert ctx.exit_reason == "missing_deliverable"


# ── ⑤ 预算收尾提示 ───────────────────────────────────────────

def _wrapup_ctx(**kw):
    base = dict(
        _is_subagent=True,
        _wall_budget_s=600.0,
        _react_started_at=1000.0,
        disallowed_tools=list(_READONLY_DISALLOWED),
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_wrapup_nudge_asks_readonly_agent_for_text():
    text = _budget_wrapup_nudge(_wrapup_ctx(), now=1400.0)  # 66% 已用
    assert text and "不能写文件" in text and "正文" in text
    assert "立刻**用 write_file" not in text and "用 write_file" not in text


def test_wrapup_nudge_still_asks_writable_agent_to_write_file():
    ctx = SimpleNamespace(_is_subagent=True, _wall_budget_s=600.0,
                          _react_started_at=1000.0, disallowed_tools=[])
    text = _budget_wrapup_nudge(ctx, now=1400.0)
    assert text and "write_file" in text


def test_wrapup_nudge_once_only_even_for_readonly():
    ctx = _wrapup_ctx()
    assert _budget_wrapup_nudge(ctx, now=1400.0)
    assert _budget_wrapup_nudge(ctx, now=1500.0) is None


# ── ⑥ 派单时把矛盾说清楚 ─────────────────────────────────────

def test_readonly_delivery_note_explains_handoff():
    note, paths = _readonly_delivery_note(list(_READONLY_DISALLOWED), _TASK_WITH_FILE)
    assert paths == ["/tmp/gateway_analysis.md"]
    assert "不能写文件" in note
    assert "完整内容" in note and "正文" in note
    assert "系统会自动代你落盘" in note
    # 明确禁止那两句会污染交付物的免责声明
    assert "请主代理落盘" in note


def test_readonly_delivery_note_absent_when_agent_can_write():
    assert _readonly_delivery_note([], _TASK_WITH_FILE) == ("", [])


def test_readonly_delivery_note_absent_when_task_has_no_file_target():
    note, paths = _readonly_delivery_note(list(_READONLY_DISALLOWED), "只分析目录并总结要点回复我")
    assert (note, paths) == ("", [])


@pytest.mark.parametrize("profile_type", ["explore", "analyze"])
def test_readonly_agents_all_get_the_note(profile_type):
    """explore / analyze 都是只读型，提示词里都必须带上交付方式说明。"""
    assert _readonly_delivery_note(list(_READONLY_DISALLOWED), _TASK_WITH_FILE)[0]
