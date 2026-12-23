"""回归守卫: "按段读大文件" 不许被"工具名重复模式"判成循环。

## 现场 (2026-10-24, 复现脚本实测)

`_handle_read_file` 的分段去重修好之后, 同一个 `LoopDetectionMiddleware.on_plan_check`
里**还有一条更早、更粗的检测**在唱反调:

    # 原有模式循环检测（精确工具名序列重复）
    recent_names = [r["tool_call"]["name"] for r in ctx.tool_results[-8:]]
    if prev == pattern:  ctx.warnings.append("[模式循环] ... 请跳出循环！")

它只比**工具名**, 不看参数。于是把 5000 行文件按 200 行一段读 25 段时:

    段数 25 / 内容全对 / 未被硬杀 ✓
    但提示噪音: "[模式循环] 检测到工具重复模式: read_file → read_file。请跳出循环！" × 17

也就是说: 前一条修好了"同一段重复读"的判死, 这条仍在每一段之后告诉模型
"你在死循环, 请跳出循环" —— 模型很可能就此停读, 矛盾没真正解决。

## 新契约

模式重复的判定粒度 = **调用身份** (工具名 + 规范化参数, 与 Layer 1 的 `_call_key` 同粒度),
不再是裸工具名:

- 同一工具 + 不同参数 (行 1/201/401…, 不同目录, 不同命令) → 不是重复模式, 不提示;
- 同一工具 + 同一参数 (同一段反复读, 同一条命令反复跑) → 仍判重复模式, 提示照旧。
"""
import asyncio
import json

import pytest

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware

PATTERN_WARNING = "模式循环"


def _read_result(offset: int) -> dict:
    return {
        "tool_call": {
            "name": "read_file",
            "arguments": {"path": "/tmp/big.py", "offset": offset, "limit": 200},
        },
        "success": True,
        "result": f"LINE{offset}",
        "quality": "ok",
    }


def _shell_result(cmd: str) -> dict:
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
        "success": True,
        "result": f"out:{cmd}",
        "quality": "ok",
    }


def _pattern_warnings(ctx) -> list:
    return [w for w in ctx.warnings if PATTERN_WARNING in w]


def test_distinct_segment_reads_do_not_trip_name_pattern():
    """分段读 25 段 = 25 次不同的读, 不该刷一条"请跳出循环"。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("分段读大文件")
    for offset in range(1, 5000, 200):
        ctx._pending_tool_calls = [{
            "function": {
                "name": "read_file",
                "arguments": json.dumps(
                    {"path": "/tmp/big.py", "offset": offset, "limit": 200}),
            }
        }]
        asyncio.run(mw.on_plan_check(ctx))
        assert not ctx.interrupted, f"第 {offset} 段被硬杀: {ctx.interrupted_reason}"
        ctx.tool_results.append(_read_result(offset))
        ctx._pending_tool_calls = []
    assert _pattern_warnings(ctx) == [], f"分段读被当成模式循环: {_pattern_warnings(ctx)[:2]}"


def test_alternating_tools_with_distinct_args_do_not_trip():
    """目录里 A 文件/B 文件交替读 (参数不同) 也不是重复模式。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("交替读两个文件")
    for i in range(5):
        for path in ("/tmp/a.py", "/tmp/b.py"):
            args = {"path": path, "offset": i * 200}
            ctx._pending_tool_calls = [{
                "function": {"name": "read_file", "arguments": json.dumps(args)},
            }]
            asyncio.run(mw.on_plan_check(ctx))
            assert not ctx.interrupted, ctx.interrupted_reason
            ctx.tool_results.append({
                "tool_call": {"name": "read_file", "arguments": dict(args)},
                "success": True, "result": f"{path}:{i}", "quality": "ok",
            })
            ctx._pending_tool_calls = []
    assert _pattern_warnings(ctx) == [], _pattern_warnings(ctx)[:2]


def test_identical_calls_still_trip_pattern():
    """同一条命令反复跑 (参数完全一样) 仍要判重复模式 —— 真护栏不能拆掉。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("同一条命令反复跑")
    for i in range(8):
        # 输出各异 (有新信息) → Layer 1 只提醒不杀, 让检测路径继续走到模式判定
        ctx.tool_results.append(_shell_result("pytest -q"))
    ctx._pending_tool_calls = [{
        "function": {"name": "execute_shell", "arguments": json.dumps({"command": "pytest -q"})}
    }]
    asyncio.run(mw.on_plan_check(ctx))
    assert _pattern_warnings(ctx), "同一调用重复 8 次却没判重复模式, 护栏被拆掉了"
