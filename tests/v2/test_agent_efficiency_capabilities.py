"""能力守卫：并发探查 / 精准定位 / 流程化修复 (2026-10-23).

这三项是"像 OpenCode / Claude Code 一样高效干活"的底层前提：

1. **并发探查** — 一轮多个只读工具调用必须真的并发执行，而不是排队。
   `execute_tool_calls_parallel` 用 `asyncio.gather` + 信号量；这里用一个
   "4 个调用都到齐才放行"的 barrier 验证它确实在并行推进，而不是串行跑完
   一个再跑下一个。
2. **精准定位** — 先按内容搜到 `文件:行号`，再用 `read_file(offset/limit)`
   只读目标片段。避免"整仓 read_file 遍历"。
3. **流程化修复** — 复现失败测试 → 定位 bug 行 → 精确 edit → 重跑测试。
   这是代码修复任务的最小闭环，不依赖真实 LLM。

守卫不调用真实模型、不写生产目录；所有 fixture 都在 tmp_path 内。
"""
import asyncio
import json
import re
import shlex
import sys
from pathlib import Path

import pytest


def _tc(call_id: str, name: str, args: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(args, ensure_ascii=False),
        },
    }


# ═══════════════════════════════════════════════════════════════
# 1. 并发探查
# ═══════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_parallel_readonly_tools_actually_overlap():
    """4 个只读调用必须同时进入执行体，而不是串行。

    用 barrier 而不是墙钟阈值：慢机器上也不会误报；如果是串行执行，
    第 1 个调用等不到其它 3 个，2 秒后超时返回失败。
    """
    from core.multi_agent_v2.agents.tool_executor import execute_tool_calls_parallel

    started = 0
    peak = 0
    active = 0
    all_started = asyncio.Event()

    async def fake_execute(tc, ctx):
        nonlocal started, peak, active
        active += 1
        started += 1
        peak = max(peak, active)
        if started == 4:
            all_started.set()
        try:
            await asyncio.wait_for(all_started.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            return {"success": False, "result": {"error": "调用被串行化，barrier 超时"}}
        finally:
            active -= 1
        return {
            "success": True,
            "result": {"content": [{"text": f"ok:{tc['id']}"}]},
        }

    calls = [
        _tc(f"probe-{i}", "read_file", {"path": f"/tmp/probe-{i}.txt"})
        for i in range(4)
    ]
    results = await execute_tool_calls_parallel(
        calls, ctx=None, execute_fn=fake_execute, max_concurrent=4,
    )

    assert all(r.get("success") for r in results), results
    assert peak == 4, f"峰值并发只有 {peak}，说明工具被串行执行"


@pytest.mark.asyncio
async def test_parallel_executor_respects_max_concurrent():
    """并发上限必须生效：6 个调用、上限 2 时，峰值不能超过 2。"""
    from core.multi_agent_v2.agents.tool_executor import execute_tool_calls_parallel

    active = 0
    peak = 0

    async def fake_execute(tc, ctx):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return {"success": True, "result": {"content": [{"text": tc["id"]}]}}

    calls = [
        _tc(f"cap-{i}", "read_file", {"path": f"/tmp/cap-{i}.txt"})
        for i in range(6)
    ]
    results = await execute_tool_calls_parallel(
        calls, ctx=None, execute_fn=fake_execute, max_concurrent=2,
    )

    assert all(r.get("success") for r in results), results
    assert peak <= 2, f"max_concurrent=2 但峰值并发为 {peak}"


# ═══════════════════════════════════════════════════════════════
# 2. 精准定位
# ═══════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_content_search_returns_file_and_line_then_read_exact_slice(tmp_path):
    """内容搜索返回 `文件:行号`，read_file 能按行号只读命中片段。"""
    from core.multi_agent_v2.tools.tool_registry import (
        _handle_read_file,
        _handle_search_files,
    )

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    alpha = pkg / "alpha.py"
    alpha.write_text(
        "def helper():\n"
        "    return 1\n"
        "\n"
        "def needle_function():\n"
        "    return 'found-me'\n"
        "\n"
        "def tail():\n"
        "    return 3\n",
        encoding="utf-8",
    )
    (pkg / "beta.py").write_text(
        "from alpha import needle_function\n"
        "\n"
        "def caller():\n"
        "    return needle_function()\n",
        encoding="utf-8",
    )

    found = await _handle_search_files({
        "path": str(tmp_path),
        "content_pattern": "def needle_function",
        "include": "*.py",
    })
    assert found.get("ok") is True, found
    data = found["data"]

    # 必须给出具体文件 + 行号，而不是只回一句“有匹配”
    match = re.search(re.escape(str(alpha)) + r":(\d+):", data)
    assert match, f"搜索结果缺少 文件:行号\n{data}"
    line_no = int(match.group(1))
    assert line_no == 4, f"预期第 4 行，实际 {line_no}\n{data}"

    # 按行号读精确片段，而不是整文件
    snippet = await _handle_read_file({
        "path": str(alpha),
        "offset": line_no,
        "limit": 2,
    })
    assert snippet.get("ok") is True, snippet
    assert "def needle_function" in snippet["data"]
    assert "found-me" in snippet["data"]
    assert f"行 {line_no}-" in snippet["data"]


# ═══════════════════════════════════════════════════════════════
# 3. 流程化修复闭环
# ═══════════════════════════════════════════════════════════════

async def _run_pytest(project: Path, test_file: str = "test_calc.py") -> str:
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

    cmd = (
        f"cd {shlex.quote(str(project))} && "
        f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider {test_file}"
    )
    result = await _handle_execute_shell({
        "command": cmd,
        "mode": "local",
        "timeout": 60,
        "_session_id": "capability-procedural-repair",
    })
    return result["result"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_procedural_repair_failing_test_locate_edit_and_rerun(tmp_path):
    """最小代码修复闭环：红测试 → 搜到 bug 行 → 精确 edit → 绿测试。"""
    from core.multi_agent_v2.tools.tool_registry import (
        _handle_edit_file,
        _handle_search_files,
    )

    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (tmp_path / "test_calc.py").write_text(
        "from calc import add\n"
        "\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    # 1) 复现失败
    before = await _run_pytest(tmp_path)
    assert "1 failed" in before, before

    # 2) 定位 bug 行（内容搜索 → 文件:行号）
    found = await _handle_search_files({
        "path": str(tmp_path),
        "content_pattern": "return a - b",
        "include": "*.py",
    })
    assert found.get("ok") is True, found
    assert "calc.py" in found["data"]
    assert re.search(r"calc\.py:\d+:", found["data"]), found["data"]

    # 3) 精确修改
    edited = await _handle_edit_file({
        "path": str(tmp_path / "calc.py"),
        "old_string": "return a - b",
        "new_string": "return a + b",
    })
    assert edited.get("ok") is True, edited
    assert "return a + b" in (tmp_path / "calc.py").read_text(encoding="utf-8")

    # 4) 重跑测试确认修复
    after = await _run_pytest(tmp_path)
    assert "1 passed" in after, after
