"""回归守卫: 连续"一轮只发一个只读探查工具" → 机制化注入并行合批指令 (2026-10-20)。

## 修的是什么

oil-pipe 分析会话: 27 次工具调用里 `execute_shell` 25 次 (同一个 `find` 变体跑 3 次,
`ls -la` 4 次, 全程仅 1 次 read_file), 最后撞 `TOOL_FREQ_LIMITS["execute_shell"]`
硬阈值 25 被强制停止、交付降级。

关键事实: `prompts/system/base.txt` **早就有**"并发探查 + 委派"的 MUST 约束,
`project_analysis` 任务还会注入 `explore_discipline` 模块 —— 而那次会话
`max_iterations` 已抬到 15, 说明提示词**确实注入了**却仍 25 次串行。

结论: 这不是"提示词缺失", 是"只有提示词、没有机制"。静态提示在长上下文里会被
稀释, 必须在循环内按**行为事实**介入。

## 修法

新增 `ParallelBatchingMiddleware`(`HOOKS=("on_plan_check",)`):
- 本轮只发 1 个只读探查调用 (execute_shell/read_file/search_files/glob/grep)
  → streak + 1; 发多个或发非探查工具 → 归零;
- streak ≥ 3 且本任务未提示过 → **追加** `forced_instructions` 要求把后续独立
  探查合并到同一轮并行发出, 并置 `_parallel_hint_given` 只提示一次;
- 只引导不拦截: 返回 None, 不 jump_to, 不改循环检测/频率阈值语义。

守卫: 直接驱动中间件, 不起 ReAct 循环。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.middlewares import ParallelBatchingMiddleware  # noqa: E402


def _call(name, args="{}"):
    return {"function": {"name": name, "arguments": args}}


def _ctx(pending):
    ctx = RunContext("分析这个项目 /tmp/demo")
    ctx._pending_tool_calls = pending
    return ctx


@pytest.mark.asyncio
async def test_three_serial_probe_rounds_inject_batch_hint():
    mw = ParallelBatchingMiddleware()
    ctx = _ctx([_call("execute_shell", '{"command": "find . -type f"}')])

    await mw.on_plan_check(ctx)
    await mw.on_plan_check(ctx)
    assert not ctx.forced_instructions, "不足 3 轮不应提示 (不误伤正常小任务)"

    await mw.on_plan_check(ctx)
    assert "并行合批" in ctx.forced_instructions, ctx.forced_instructions
    assert "同一轮" in ctx.forced_instructions
    assert ctx._parallel_hint_given is True


@pytest.mark.asyncio
async def test_hint_only_once_per_task():
    mw = ParallelBatchingMiddleware()
    ctx = _ctx([_call("execute_shell")])
    for _ in range(3):
        await mw.on_plan_check(ctx)
    _first = ctx.forced_instructions

    ctx.forced_instructions = ""
    for _ in range(5):
        await mw.on_plan_check(ctx)
    assert ctx.forced_instructions == "", "同一任务只提示一次, 不得刷屏/挤占上下文"
    assert "并行合批" in _first


@pytest.mark.asyncio
async def test_multi_tool_round_resets_streak():
    """一轮发多个工具 (已经并行) → 不算串行探查, 永不提示。"""
    mw = ParallelBatchingMiddleware()
    ctx = _ctx([_call("read_file"), _call("execute_shell")])
    for _ in range(5):
        await mw.on_plan_check(ctx)
    assert ctx.forced_instructions == "", (
        f"已并行却仍提示: {ctx.forced_instructions!r}")


@pytest.mark.asyncio
async def test_non_probe_single_tool_does_not_trigger():
    mw = ParallelBatchingMiddleware()
    ctx = _ctx([_call("write_file")])
    for _ in range(5):
        await mw.on_plan_check(ctx)
    assert ctx.forced_instructions == ""


@pytest.mark.asyncio
async def test_hint_appends_and_keeps_existing_instruction():
    """已有 forced_instructions (可能来自循环检测) 时追加, 不覆盖。"""
    mw = ParallelBatchingMiddleware()
    ctx = _ctx([_call("read_file")])
    ctx.forced_instructions = "⚠️ 既有指令: 停止重复读同一文件"
    for _ in range(3):
        await mw.on_plan_check(ctx)

    assert "既有指令" in ctx.forced_instructions
    assert "并行合批" in ctx.forced_instructions


@pytest.mark.asyncio
async def test_probe_streak_resets_when_non_probe_interleaved():
    mw = ParallelBatchingMiddleware()
    ctx = _ctx([_call("execute_shell")])
    await mw.on_plan_check(ctx)
    await mw.on_plan_check(ctx)
    ctx._pending_tool_calls = [_call("write_file")]
    await mw.on_plan_check(ctx)          # 归零
    ctx._pending_tool_calls = [_call("execute_shell")]
    await mw.on_plan_check(ctx)
    assert ctx.forced_instructions == "", "中断后只算 1 轮, 不应提示"


# ── 接线验证: 不只是"类存在", 还要真的在链上被调到 ────────────────────────
import core.multi_agent_v2.agents.react_core as rc  # noqa: E402


def test_middleware_is_registered_in_real_chain():
    chain = rc.build_configured_chain()
    names = [type(m).__name__ for m in chain._middlewares]
    assert "ParallelBatchingMiddleware" in names, f"未上链, 提示永远不会触发: {names}"


@pytest.mark.asyncio
async def test_chain_invokes_hint_injection():
    """走真实 MiddlewareChain.on_plan_check, 确认 hook 被派发 (防"类在但 HOOKS 漏写")。"""
    chain = rc.build_configured_chain()
    ctx = _ctx([_call("execute_shell")])
    for _ in range(3):
        await chain.on_plan_check(ctx)
    assert "并行合批" in ctx.forced_instructions, (
        f"链未触发合批提示 (HOOKS 未含 on_plan_check?): {ctx.forced_instructions!r}")

