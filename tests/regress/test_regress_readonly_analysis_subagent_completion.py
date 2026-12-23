"""回归: 只读分析型子代理的完成判定 + 纯文本轮不再触发假循环 (2026-10-23).

## 现场 (真实评测 subagent.log / state-subagent)

两个 `analyze` 子代理各读完 9 个文件，正在输出 3k~5k 字完整分析，却被：

    循环检测：相同工具调用重复 5 次，强制停止

真实调用序列是 9 次**不同文件**的 read_file，然后 4~5 个纯文本总结轮。
根因: `LoopDetectionMiddleware` Layer 1 把“历史 tool_results + pending”整批
取哈希；文本轮 pending 为空，每轮都得到同一个“历史哈希”，5 个文本轮就被
误判成同一工具调用重复 5 次。修法: Layer 1 只对 **pending** 调用取哈希。

同时，只读子代理不一定调用 `update_goal(complete)`；只要已实际读过文件、
正文是实质分析，`_declared_answer_without_file` 也应收下正文（落盘由 spawn 代笔）。

守卫: 直接驱动中间件与完成判定纯函数，不起 ReAct 循环。
"""
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware
from core.multi_agent_v2.agents.react_core import (
    _declared_answer_without_file,
    _readonly_answer_ready,
)

_LONG_ANSWER = (
    "## 架构\n\n"
    "app/ 下按 models / repository / cache 分层，入口是 app/main.py。\n"
    "## 测试现状\n\n"
    "tests/ 覆盖 repository 与 cache，models 无测试。\n"
    "## Top 3 风险\n\n"
    "1. app/cache.py:42 无锁并发写；2. app/repository.py:88 异常被吞；"
    "3. app/models.py:17 缺少 due 校验。\n"
    + "以上每条均已对照源码行号核实。\n" * 8
)


def _read_result(path="/repo/app/cache.py"):
    return {
        "success": True,
        "tool_call": {"name": "read_file", "arguments": {"path": path}},
        "result": "source code",
    }


def _pending(path="/repo/app/cache.py"):
    return {
        "function": {
            "name": "read_file",
            "arguments": f'{{"path": "{path}"}}',
        }
    }


# ── Layer 1: 纯文本轮不能算“重复工具调用” ─────────────────────

@pytest.mark.asyncio
async def test_text_only_rounds_do_not_trigger_loop_kill():
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("分析项目目录并返回结构化报告")
    ctx.tool_results = [_read_result()]
    ctx._pending_tool_calls = []

    for _ in range(8):
        hr = await mw.on_plan_check(ctx)
        assert hr is None
        assert ctx.interrupted is False


@pytest.mark.asyncio
async def test_repeated_pending_batch_still_triggers_loop_kill():
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("分析项目目录")
    ctx.tool_results = []

    for _ in range(5):
        ctx._pending_tool_calls = [_pending()]
        hr = await mw.on_plan_check(ctx)

    assert hr is not None
    assert hr.jump_to == "end"
    assert ctx.interrupted is True
    assert "相同工具调用重复 5 次" in (ctx.last_error or "")


# ── 只读子代理: 有证据 + 实质正文 = 完成，不要求 update_goal ──

def _readonly_ctx(**kw):
    base = dict(
        _is_subagent=True,
        disallowed_tools=["write_file", "edit_file", "execute_shell", "execute_python"],
        final_answer="",
        tool_results=[_read_result()],
        task_progress=None,
        _pending_reply=_LONG_ANSWER,
        _agent_declared_complete=False,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_readonly_answer_with_read_evidence_is_accepted_without_declared_complete():
    ctx = _readonly_ctx()
    assert _readonly_answer_ready(ctx, _LONG_ANSWER) is True
    assert _declared_answer_without_file(ctx).startswith("## 架构")


def test_readonly_answer_without_any_evidence_is_not_accepted():
    ctx = _readonly_ctx(tool_results=[])
    assert _readonly_answer_ready(ctx, _LONG_ANSWER) is False
    assert _declared_answer_without_file(ctx) == ""


def test_readonly_short_or_interim_text_is_not_accepted():
    ctx = _readonly_ctx()
    assert _declared_answer_without_file(_readonly_ctx(_pending_reply="已完成。")) == ""
    assert _declared_answer_without_file(
        _readonly_ctx(_pending_reply="接下来我会继续读文件，然后再写报告。")
    ) == ""


def test_writable_agent_still_needs_declared_complete():
    ctx = _readonly_ctx(
        _is_subagent=False,
        disallowed_tools=None,
        _agent_declared_complete=False,
    )
    assert _readonly_answer_ready(ctx, _LONG_ANSWER) is False
    assert _declared_answer_without_file(ctx) == ""
