"""能力上限测试（capability ceiling）— 不是功能 happy path，也不是单个 E2E。

这套测试回答的是：

  “把规模逐级拉大，它还能不能保持正确、并发、可恢复？”
  “上限大概在哪，而不是某一个用例能不能过？”

四个维度，每个维度都是一条阶梯（ladder），打印实测数字：

  1. 并发能力     4 / 8 / 16 / 32 个独立工具调用，峰值并发是否达到上限、是否不越界
  2. 大规模导航   500 / 1500 / 3000 个文件，能否在 10s grep 窗口内精准找到唯一 needle
  3. 批量修复     1 / 6 / 12 个独立 bug，搜索定位 + 精确 edit + 一次 pytest 全绿
  4. 大输出上下文 2k / 20k 行工具输出，截断存档后能否按 offset/limit 读回首尾

这些测试不调真实 LLM、不打外网；所有 fixture 都在 tmp_path 内。
它们仍然走真实工具实现（grep、read_file、edit_file、execute_shell），
不是 mock 掉核心路径。
"""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.asyncio


def _tc(call_id: str, name: str, args: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps(args, ensure_ascii=False),
        },
    }


def _metric(name: str, **values) -> None:
    body = " ".join(f"{k}={v}" for k, v in values.items())
    print(f"[capability] {name} {body}")


# ═══════════════════════════════════════════════════════════════
# 1. 并发上限：不是“能并发”，而是“并发到配置上限且不越界”
# ═══════════════════════════════════════════════════════════════

async def test_concurrent_tool_ceiling_ladder():
    """4/8/16/32 个独立调用：峰值并发必须等于 min(n, cap)，且快于串行。"""
    from core.multi_agent_v2.agents.tool_executor import execute_tool_calls_parallel

    levels = [(4, 4), (8, 8), (16, 16), (32, 16)]
    for n_calls, cap in levels:
        active = 0
        peak = 0

        async def fake_execute(tc, ctx):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return {
                "success": True,
                "result": {"content": [{"text": f"ok:{tc['id']}"}]},
            }

        calls = [
            _tc(f"ceiling-{n_calls}-{i}", "read_file", {"path": f"/tmp/ceiling-{i}.txt"})
            for i in range(n_calls)
        ]
        started = time.perf_counter()
        results = await execute_tool_calls_parallel(
            calls, ctx=None, execute_fn=fake_execute, max_concurrent=cap,
        )
        elapsed = time.perf_counter() - started
        serial_estimate = n_calls * 0.02

        assert all(r.get("success") for r in results), results
        assert peak == min(n_calls, cap), (
            f"n={n_calls} cap={cap}: 峰值并发 {peak}，"
            f"预期 {min(n_calls, cap)}"
        )
        assert elapsed < serial_estimate, (
            f"n={n_calls} cap={cap}: {elapsed:.3f}s 不优于串行估算 {serial_estimate:.3f}s"
        )
        _metric("parallel", n=n_calls, cap=cap, peak=peak,
                wall_s=f"{elapsed:.3f}", serial_s=f"{serial_estimate:.3f}")


# ═══════════════════════════════════════════════════════════════
# 2. 大规模导航：文件数逐级拉大，仍要“搜索结果=文件:行号”
# ═══════════════════════════════════════════════════════════════

def _build_navigation_repo(root: Path, n_files: int) -> tuple[Path, int]:
    needle = root / "deep" / "pkg_final" / "needle.py"
    needle.parent.mkdir(parents=True, exist_ok=True)
    needle.write_text("# decoy\n\nFOUND_ME = 'needle-at-scale'\n", encoding="utf-8")

    for i in range(n_files):
        d = root / f"pkg{i % 20}" / f"sub{i % 7}"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"mod_{i:05d}.py").write_text(
            f"def func_{i}():\n    return {i}\n", encoding="utf-8"
        )
    return needle, 3


async def test_large_repo_navigation_ceiling_ladder(tmp_path):
    """500/1500/3000 文件：grep 仍要在 10s 内给出唯一 needle 的 文件:行号。"""
    from core.multi_agent_v2.tools.tool_registry import (
        _handle_read_file,
        _handle_search_files,
    )

    for n_files in (500, 1500, 3000):
        root = tmp_path / f"repo_{n_files}"
        needle, line_no = _build_navigation_repo(root, n_files)

        started = time.perf_counter()
        result = await _handle_search_files({
            "path": str(root),
            "content_pattern": "FOUND_ME",
            "include": "*.py",
            "limit": 10,
        })
        elapsed = time.perf_counter() - started

        assert result.get("ok") is True, result
        data = result["data"]
        assert str(needle) in data, f"n={n_files} 没找到 needle:\n{data}"
        assert re.search(re.escape(str(needle)) + r":\d+:", data), data
        assert elapsed < 10.0, f"n={n_files} 搜索 {elapsed:.2f}s，超过 grep 10s 上限"

        snippet = await _handle_read_file({
            "path": str(needle),
            "offset": line_no,
            "limit": 1,
        })
        assert snippet.get("ok") is True, snippet
        assert "FOUND_ME" in snippet["data"]
        _metric("navigation", files=n_files, wall_s=f"{elapsed:.3f}",
                found=True, line=line_no)


# ═══════════════════════════════════════════════════════════════
# 3. 批量修复：bug 数逐级拉大，不是单个“红→绿”演示
# ═══════════════════════════════════════════════════════════════

def _build_repair_project(root: Path, n_bugs: int) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    test_lines = []
    for i in range(n_bugs):
        (root / f"mod_{i}.py").write_text(
            f"def value_{i}(x):\n    return x - {i}\n", encoding="utf-8"
        )
        test_lines.append(f"from mod_{i} import value_{i}")
    test_lines.append("")
    for i in range(n_bugs):
        test_lines.append(f"def test_value_{i}():")
        test_lines.append(f"    assert value_{i}(1) == {1 + i}")
        test_lines.append("")
    test_file = root / "test_all.py"
    test_file.write_text("\n".join(test_lines), encoding="utf-8")
    return test_file


async def _run_pytest(project: Path, test_file: str = "test_all.py") -> str:
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

    cmd = (
        f"cd {shlex.quote(str(project))} && "
        f"{shlex.quote(sys.executable)} -m pytest -q -p no:cacheprovider {test_file}"
    )
    result = await _handle_execute_shell({
        "command": cmd,
        "mode": "local",
        "timeout": 60,
        "_session_id": f"capability-batch-repair-{project.name}",
    })
    return result["result"]["content"][0]["text"]


async def test_batch_repair_ceiling_ladder(tmp_path):
    """1/6/12 个独立 bug：搜索所有 `return x - N`，逐个 edit，最后一次 pytest 全绿。"""
    from core.multi_agent_v2.tools.tool_registry import (
        _handle_edit_file,
        _handle_search_files,
    )

    for n_bugs in (1, 6, 12):
        project = tmp_path / f"repair_{n_bugs}"
        _build_repair_project(project, n_bugs)

        started = time.perf_counter()
        found = await _handle_search_files({
            "path": str(project),
            "content_pattern": r"return x - \d+",
            "include": "mod_*.py",
            "limit": 50,
        })
        assert found.get("ok") is True, found
        matches = [line for line in found["data"].splitlines() if "return x - " in line]
        assert len(matches) == n_bugs, f"n={n_bugs} 搜到 {len(matches)} 个 bug\n{found['data']}"

        for line in matches:
            path_text, _line_no, old = line.split(":", 2)
            path = Path(path_text)
            index = int(re.search(r"mod_(\d+)\.py", path.name).group(1))
            edited = await _handle_edit_file({
                "path": str(path),
                "old_string": old.strip(),
                "new_string": f"return x + {index}",
            })
            assert edited.get("ok") is True, (line, edited)

        output = await _run_pytest(project)
        elapsed = time.perf_counter() - started
        assert f"{n_bugs} passed" in output, output
        assert elapsed < 30.0, f"n={n_bugs} 批量修复用了 {elapsed:.1f}s"
        _metric("batch_repair", bugs=n_bugs, fixed=n_bugs,
                wall_s=f"{elapsed:.3f}", pytest_passed=True)


# ═══════════════════════════════════════════════════════════════
# 4. 大输出 / 上下文上限：截断后必须还能读回首尾
# ═══════════════════════════════════════════════════════════════

async def test_large_output_context_ceiling_ladder(tmp_path):
    """2k/20k 行输出：截断存档后，首行和尾行都能用 read_file(offset/limit) 找回。"""
    from core.multi_agent_v2.tools.tool_registry import (
        _handle_execute_shell,
        _handle_read_file,
    )

    for n_lines in (2_000, 20_000):
        code = (
            f"for i in range({n_lines}): "
            "print(f'{i:06d}:' + 'q' * 80)"
        )
        command = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
        started = time.perf_counter()
        result = await _handle_execute_shell({
            "command": command,
            "mode": "local",
            "timeout": 60,
            "_session_id": f"capability-large-output-{n_lines}",
        })
        text = result["result"]["content"][0]["text"]

        match = re.search(r"完整输出已存档: <([^>]+)>", text)
        assert match, f"n={n_lines} 截断结果没有存档路径:\n{text[-800:]}"
        spill = Path(match.group(1))
        assert spill.exists(), f"存档不存在: {spill}"
        assert spill.stat().st_size > n_lines * 80, f"存档太小: {spill.stat().st_size}"

        first = await _handle_read_file({
            "path": str(spill),
            "offset": 1,
            "limit": 3,
        })
        last = await _handle_read_file({
            "path": str(spill),
            "offset": n_lines - 4,
            "limit": 5,
        })
        elapsed = time.perf_counter() - started

        assert first.get("ok") is True, first
        assert "000000:" in first["data"], first["data"][:500]
        assert last.get("ok") is True, last
        assert f"{n_lines - 1:06d}:" in last["data"], last["data"][-500:]
        assert elapsed < 30.0, f"n={n_lines} 大输出处理用了 {elapsed:.1f}s"
        _metric("large_output", lines=n_lines, bytes=spill.stat().st_size,
                wall_s=f"{elapsed:.3f}", first_read=True, last_read=True)
