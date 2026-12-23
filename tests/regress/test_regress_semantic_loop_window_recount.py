"""回归守卫: M6 压测修复 (2026-09-23) — 语义循环层 (Layer 6b) 计数语义

三个回归点 (旧实现全部违反):
  1. 每轮 on_plan_check 重扫同一结果窗口 → 同一批命令反复累加 (3 条 shell 第二次扫描就 6 → 硬杀,
     M6 实测 7 个探查变体全被拦截) — 现在按"上次扫描后新增"只计一次。
  2. 成功 write_file/edit_file 不重置计数 — 现在"有产出"即清零, 编辑→验证节奏不误判。
  3. 任意含绝对路径的 shell 命令 (python3 /abs/x.py) 被归属为"探索该目录" — 现在只认 find/ls/tree。
同时守住守卫不退化: 真实的 find×6 + read×3 死循环仍必须被硬杀。
"""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


def _shell_result(cmd):
    return {"tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
            "success": True, "result": ""}


def _read_result(path):
    return {"tool_call": {"name": "read_file", "arguments": {"path": str(path)}},
            "success": True, "result": ""}


def _write_result(path):
    return {"tool_call": {"name": "write_file", "arguments": {"path": str(path), "content": "x"}},
            "success": True, "result": ""}


def _pending(cmd):
    return [{"function": {"name": "execute_shell", "arguments": json.dumps({"command": cmd})}}]


@pytest.fixture
def proj(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    for i in range(3):
        (d / f"f{i}.py").write_text("x")
    return d


def _ctx(results):
    ctx = RunContext("压测任务")
    ctx.tool_results = list(results)
    return ctx


@pytest.mark.asyncio
async def test_repeated_plan_check_does_not_recount(proj):
    """同一批历史结果反复过 plan_check → 计数不重复累加, 不触发误杀"""
    results = (
        [_shell_result(f"find {proj} -name f{i}.py -v{i}") for i in range(3)]
        + [_read_result(proj / f"f{i}.py") for i in range(3)]
    )
    ctx = _ctx(results)
    mw = LoopDetectionMiddleware()
    for i in range(5):
        ctx._pending_tool_calls = _pending(f"echo round{i}")
        await mw.on_plan_check(ctx)
    state = mw._semantic_loop_states.get(str(proj))
    assert state is not None, "find/read 应被归属到目录"
    assert state["shell_count"] == 3 and state["read_count"] == 3, \
        f"计数被重复累加 (旧 bug): shell={state['shell_count']} read={state['read_count']}"
    assert not ctx.interrupted, "未达阈值不得硬杀 (旧 bug: 5 次扫描后 shell=15 → 误杀)"


@pytest.mark.asyncio
async def test_successful_write_resets_counters(proj):
    """成功写入 = 有产出 → 探索计数清零, 下一轮探索算新周期"""
    results = [_shell_result(f"find {proj} -name f{i}.py -v{i}") for i in range(3)]
    ctx = _ctx(results)
    mw = LoopDetectionMiddleware()
    ctx._pending_tool_calls = _pending("echo r0")
    await mw.on_plan_check(ctx)
    assert mw._semantic_loop_states[str(proj)]["shell_count"] == 3

    ctx.tool_results.append(_write_result(proj / "out.py"))
    ctx._pending_tool_calls = _pending("echo r1")
    await mw.on_plan_check(ctx)
    assert not mw._semantic_loop_states.get(str(proj), {}).get("shell_count", 0), \
        "写入成功后计数未重置"

    ctx.tool_results.append(_shell_result(f"find {proj} -name f0.py -w0"))
    ctx.tool_results.append(_shell_result(f"find {proj} -name f1.py -w1"))
    ctx._pending_tool_calls = _pending("echo r2")
    await mw.on_plan_check(ctx)
    assert mw._semantic_loop_states[str(proj)]["shell_count"] == 2, \
        "重置后只应计新增的 2 条 (旧 bug: 会累成 5)"


@pytest.mark.asyncio
async def test_script_execution_not_attributed_to_dir(tmp_path):
    """python3 /abs/x.py 不是目录探索 — 不得归属到该目录计数"""
    script_dir = tmp_path / "scripts"
    script_dir.mkdir()
    script = script_dir / "run.py"
    script.write_text("print(1)")
    results = [_shell_result(f"python3 {script} --batch {i}") for i in range(7)]
    ctx = _ctx(results)
    mw = LoopDetectionMiddleware()
    for i in range(3):
        ctx._pending_tool_calls = _pending(f"echo p{i}")
        await mw.on_plan_check(ctx)
    assert not mw._semantic_loop_states, f"跑脚本被误算成探索: {mw._semantic_loop_states}"
    assert not ctx.interrupted


@pytest.mark.asyncio
async def test_real_exploration_loop_still_killed(proj):
    """守卫不退化: 真实 find×6 + read×3 无产出死循环 → 仍硬杀"""
    results = (
        [_shell_result(f"find {proj} -name f{i % 3}.py -k{i}") for i in range(6)]
        + [_read_result(proj / f"f{i % 3}.py") for i in range(3)]
    )
    ctx = _ctx(results)
    mw = LoopDetectionMiddleware()
    ctx._pending_tool_calls = _pending("echo final")
    hook = await mw.on_plan_check(ctx)
    assert ctx.interrupted, "真实死循环未被拦截 — 语义守卫被削弱"
    assert hook is not None and getattr(hook, "jump_to", "") == "end"
