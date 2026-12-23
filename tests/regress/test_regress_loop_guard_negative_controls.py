"""负向对照: 放松判定口径之后, 真循环必须仍然停得下来。

上一轮把循环闸从"数次数"改成"看结果变没变"。这类改动最危险的失败方式是
**把闸门放松到什么都拦不住**。本文件用三种真实循环形态做对照, 证明护栏还在:

| 循环形态 | 谁负责拦 | 期望 |
|---|---|---|
| `date` 型: 同一命令, 输出只差时间戳 | Layer 1 进展锚定 (时间戳算噪声) | 第 5 次打断 |
| `ps` 型: 同一命令, 输出结构真的在变 | Layer 2 纯次数硬上限 (shell=25) | 第 25 次打断 |
| 死命令型: 同一命令, 输出完全相同 | Layer 1 进展锚定 | 第 5 次打断 |
| offset 递增型: 每次读新段 (合法!) | 不拦(这是正确行为) | 150 次总闸兜底 |

第三条不是"漏网", 而是设计: 分段读大文件本来就该跑很多次, 硬拦才是 bug。
它的边界由 `_MAX_ROUNDS × _MAX_STEPS_PER_ROUND` 给出 —— 本文件把这条上限也钉住,
防止以后有人把上限改大却以为还有别的闸。
"""
import json

import pytest

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


def _shell(cmd: str):
    return {"function": {"name": "execute_shell",
                         "arguments": json.dumps({"command": cmd})}}


def _result(cmd: str, out: str) -> dict:
    return {"tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
            "success": True, "result": out, "quality": "ok"}


def _drive_async(ctx, mw, pending, results, max_calls=40):
    import asyncio
    for i in range(1, max_calls + 1):
        ctx._pending_tool_calls = [pending(i)]
        asyncio.run(mw.on_plan_check(ctx))
        if ctx.interrupted:
            return i
        ctx.tool_results.append(results(i))
        ctx._pending_tool_calls = []
    return None


def test_date_loop_stopped_by_progress_anchor():
    """同一命令 + 输出只差时间戳 (`date` 型) → 时间戳是噪声, 第 5 次必须打断。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("date 型循环")
    stop_at = _drive_async(
        ctx, mw,
        pending=lambda i: _shell("date"),
        results=lambda i: _result("date", f"2026-10-24 19:{i:02d}:00"),
        max_calls=40,
    )
    assert stop_at == 5, f"只差时间戳的循环应第 5 次打断, 实际 {stop_at}"
    assert "重复 5 次" in (ctx.interrupted_reason or "")


def test_ps_loop_stopped_by_frequency_cap():
    """同一命令 + 输出结构真的在变 (`ps` 型) → 靠 Layer 2 的 25 次硬上限打断。

    注: 实测停在第 **31** 次, 不是 25 —— Layer 1 每 5 次会插一次"请收尾"提示并
    `return HookResult(jump_to="continue")`, 被跳过的那些调用不计入 Layer 2 的
    `_tool_freq` (5/10/15/20/25/30 共 6 次)。所以真实保证是
    "**hard_limit(25) 次计数 + 至多几次提示轮**", 而不是精确等于 25。
    这里把上界钉住, 防止以后 Layer 2 失效却没人发现。
    """
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("ps 型循环")
    stop_at = _drive_async(
        ctx, mw,
        pending=lambda i: _shell("ps aux"),
        results=lambda i: _result(
            "ps aux", f"root  {1000 + i * 7}  0.5%  python-worker-{i * 13}"),
        max_calls=60,
    )
    assert stop_at is not None, "输出每次都不同的循环没有被任何层拦住 → 闸门失效"
    assert 25 <= stop_at <= 35, f"Layer 2 的 shell 硬上限失效: 第 {stop_at} 次才停"
    assert "阈值=25" in (ctx.interrupted_reason or ""), ctx.interrupted_reason


def test_dead_command_loop_stopped_by_progress_anchor():
    """同一命令 + 输出完全相同 → Layer 1 第 5 次打断 (旧行为不许丢)。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("死命令循环")
    stop_at = _drive_async(
        ctx, mw,
        pending=lambda i: _shell("cat /nonexistent"),
        results=lambda i: _result("cat /nonexistent", "No such file"),
        max_calls=10,
    )
    assert stop_at == 5, f"相同调用+相同结果应第 5 次打断, 实际 {stop_at}"
    assert "重复 5 次" in (ctx.interrupted_reason or "")


def test_offset_incremental_reads_are_not_falsely_killed():
    """每次读新段 = 合法进展 → 150 次以内不许误杀 (这就是上一轮修的东西)。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("分段读大文件")
    stop_at = _drive_async(
        ctx, mw,
        pending=lambda i: {"function": {"name": "read_file", "arguments": json.dumps(
            {"path": "/tmp/big.py", "offset": 1 + (i - 1) * 200, "limit": 200})}},
        results=lambda i: {"tool_call": {"name": "read_file",
                                         "arguments": {"path": "/tmp/big.py",
                                                       "offset": 1 + (i - 1) * 200,
                                                       "limit": 200}},
                           "success": True, "result": f"LINE{1 + (i - 1) * 200}", "quality": "ok"},
        max_calls=150,
    )
    assert stop_at is None, f"分段读被误杀于第 {stop_at} 次"


def test_harness_ceiling_is_the_backstop():
    """offset 递增型不靠中间件拦, 边界是 react_core 的轮次×步数总闸。"""
    from core.multi_agent_v2.agents import react_core
    ceiling = react_core._MAX_ROUNDS * react_core._MAX_STEPS_PER_ROUND
    assert ceiling <= 200, (
        f"总步数上限被放大到 {ceiling} —— offset 递增型循环的兜底会随之放大, "
        "要么补一层 read_file 次数上限, 要么说明为什么安全"
    )
