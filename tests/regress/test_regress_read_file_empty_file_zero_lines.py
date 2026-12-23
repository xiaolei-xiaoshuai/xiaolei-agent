"""read_file 对空文件不得渲染「1 行」——2026-11-30 发现 pending.txt 0 字节却显示「行 1-1/1」。

根因: core/multi_agent_v2/tools/tool_registry.py `_handle_read_file` 用
`lines = text.split("\n")`；Python 中 `"".split("\n")` 得 `[""]`，空文件
被误判为 1 行并渲染为「行 1-1/1」。

修法: 空文件按 0 行返回；越界检查仅对非空文件生效（空文件任意 offset
都返回 ok 空内容，不报越界）。

文名: test_regress_read_file_empty_file_zero_lines.py （read_file / 空文件 / 零行）
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.tools.tool_registry import _handle_read_file

pytestmark = pytest.mark.asyncio


async def _read(path, offset=1, limit=2000):
    return await _handle_read_file({"path": str(path), "offset": offset, "limit": limit})


async def test_empty_file_renders_zero_lines(tmp_path):
    """空文件：0 行，绝不出现「行 1-1/1」这类把空文件渲染成 1 行的误导。"""
    p = tmp_path / "empty.txt"
    p.write_text("", encoding="utf-8")
    r = await _read(p)
    assert r.get("ok") is True
    data = str(r.get("data", ""))
    assert "行 1-1/1" not in data
    assert "行 1-0/0" in data or "行 0-0/0" in data


async def test_empty_file_any_offset_ok(tmp_path):
    """空文件任意 offset 都应返回 ok（没有内容，不存在「越界」）。"""
    p = tmp_path / "empty.txt"
    p.write_text("", encoding="utf-8")
    for off in (1, 2, 9999):
        r = await _read(p, offset=off)
        assert r.get("ok") is True, f"offset={off}: {r}"


async def test_nonempty_file_unchanged(tmp_path):
    """非空文件行数渲染不受影响（回归）。"""
    p = tmp_path / "a.txt"
    p.write_text("line1\nline2\nline3", encoding="utf-8")
    r = await _read(p)
    assert r.get("ok") is True
    data = str(r.get("data", ""))
    assert "行 1-3/3" in data
    assert "line1" in data and "line3" in data


async def test_nonempty_offset_past_eof_still_err(tmp_path):
    """非空文件 offset 越界仍报 err（保持原有行为，不误伤）。"""
    p = tmp_path / "a.txt"
    p.write_text("line1\n", encoding="utf-8")
    r = await _read(p, offset=999)
    assert r.get("ok") is False
    assert "超出" in str(r.get("error", r.get("data", "")))
