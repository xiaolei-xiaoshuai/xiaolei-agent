"""外部 Harness 测试移植 — Hermes + OpenCode 风格 (2026-10-23).

这不是把 TS/Effect 测试原样搬过来，而是把两边**测试的契约**翻译成小雷版
pytest 能跑的行为测试：

Hermes 风格
  - `tests/tools/test_code_execution_modes.py`: 真的起子进程，验证解释器、
    cwd、退出码、超时，而不是 mock。
  - `evals/toolperf_abeval`: 大输出截断时必须给完整输出存档路径，否则模型
    只能换写法重跑同一条命令。
  - `evals/readtool`: 敌意文件矩阵；小雷版已有 `tests/test_readtool_adversarial.py`
    承接，这里不重复。

OpenCode 风格
  - `tool-edit.test.ts`: 拒绝 no-op、保留 CRLF/BOM、Unicode 排版差异回退。
  - `tool-search.test.ts`: glob/grep 必须有界，空 pattern 要明确拒绝。
  - `tool-write.test.ts`: 父目录不存在时自动创建。

所有 fixture 都在 tmp_path 内；不调真实 LLM、不打外网。
"""
import re
import shlex
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.asyncio


def _shell_text(result: dict) -> str:
    return result["result"]["content"][0]["text"]


def _spill_path(text: str) -> Path:
    match = re.search(r"完整输出已存档: <([^>]+)>", text)
    assert match, f"截断结果里没有完整输出路径:\n{text[-800:]}"
    return Path(match.group(1))


# ═══════════════════════════════════════════════════════════════
# Hermes 风格：真子进程 / 超时 / 大输出
# ═══════════════════════════════════════════════════════════════

async def test_execute_shell_real_interpreter_cwd_and_exit_code(tmp_path):
    """真起 Python 子进程：cwd、解释器路径、退出码都必须是真实的。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

    cmd = (
        f"cd {shlex.quote(str(tmp_path))} && "
        f"{shlex.quote(sys.executable)} -c "
        '"import os, sys; print(sys.executable); print(os.getcwd())"'
    )
    result = await _handle_execute_shell({
        "command": cmd,
        "mode": "local",
        "timeout": 20,
        "_session_id": "hermes-style-real-interpreter",
    })
    text = _shell_text(result)

    assert "[本地] 返回码 0" in text, text
    assert sys.executable in text, text
    assert str(tmp_path.resolve()) in text or str(tmp_path) in text, text


async def test_execute_shell_timeout_is_bounded(tmp_path):
    """超时必须杀掉子进程并返回结构化错误，而不是一直等。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

    started = time.monotonic()
    result = await _handle_execute_shell({
        "command": f"{shlex.quote(sys.executable)} -c 'import time; time.sleep(3)'",
        "mode": "local",
        "timeout": 1,
        "_session_id": "hermes-style-timeout",
    })
    elapsed = time.monotonic() - started
    text = _shell_text(result)

    assert "执行超时" in text, text
    assert elapsed < 10, f"1s 超时却等了 {elapsed:.1f}s"


async def test_large_tool_output_is_bounded_and_spills_full_text():
    """Hermes toolperf 的 giant-output 陷阱：截断必须带可读的完整存档路径。"""
    from core.multi_agent_v2.tools.tool_result import bound_result

    raw = {"result": {"content": [{"text": "z" * 12_000}]}}
    bounded = bound_result("execute_shell", raw)
    text = bounded["result"]["content"][0]["text"]

    assert len(text) < 12_000, "大输出没有被截断"
    spill = _spill_path(text)
    assert spill.exists(), f"存档路径不存在: {spill}"
    assert spill.read_text(encoding="utf-8").count("z") >= 12_000


# ═══════════════════════════════════════════════════════════════
# OpenCode 风格：编辑容错 / 搜索边界 / 写文件
# ═══════════════════════════════════════════════════════════════

async def test_edit_file_unicode_typography_falls_back_to_fuzzy(tmp_path):
    """OpenCode: 精确匹配失败后，弯引号/直引号差异应能回退匹配。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_edit_file

    target = tmp_path / "quote.txt"
    target.write_text("He said \u201chello\u201d\n", encoding="utf-8")

    result = await _handle_edit_file({
        "path": str(target),
        "old_string": 'He said "hello"',
        "new_string": 'He said "bye"',
    })

    assert result.get("ok") is True, result
    assert 'He said "bye"' in target.read_text(encoding="utf-8")
    assert result.get("strategy") == "fuzzy_match", result


async def test_search_files_bounds_glob_and_rejects_empty_pattern(tmp_path):
    """OpenCode: glob 结果必须有界；空 pattern 不能静默返回全量。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_search_files

    for i in range(20):
        (tmp_path / f"item-{i:02d}.txt").write_text("x", encoding="utf-8")

    result = await _handle_search_files({
        "path": str(tmp_path),
        "pattern": "*.txt",
        "limit": 5,
    })
    assert result.get("ok") is True, result
    data = result["data"]
    assert "找到 5 个文件" in data, data
    assert data.count(".txt") <= 5, data

    empty = await _handle_search_files({})
    assert empty.get("ok") is False, empty


async def test_write_file_creates_missing_parent_directories(tmp_path):
    """OpenCode: 写一个深层新文件时，父目录应自动创建。"""
    from core.multi_agent_v2.tools.tool_registry import _handle_write_file

    target = tmp_path / "src" / "nested" / "new.txt"
    result = await _handle_write_file({
        "path": str(target),
        "content": "parent-created",
    })

    assert result.get("ok") is True, result
    assert target.exists(), "父目录没有自动创建"
    assert target.read_text(encoding="utf-8") == "parent-created"
