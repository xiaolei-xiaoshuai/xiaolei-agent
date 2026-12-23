"""回归守卫: _has_real_deliverable 排除占位/模板内容 (2026-12-20 §七 漏洞 3)。

根因: 完成门只查交付物文件是否存在，不查内容是否为占位/模板。
Agent 写个只含 "TODO" / "示例" / "模板" 的空壳文件，就能骗过
`_has_real_deliverable` 宣布完成。

修法: 在 `_has_real_deliverable` 的每条放行路径前加 `_file_is_placeholder()`
检查：文件内容若匹配占位模式（TODO/FIXME/示例/模板/空壳 <20 字节）
或全文是占位占位行，则不视为真实交付物，继续扫描。

守卫 (6 例):
  1. 文件存在但只含 "TODO: 待实现" → 视为无交付物（返回 False）
  2. 文件存在但只含 "示例内容" 单行 → 视为无交付物
  3. 文件存在、内容真实且非空 → 视为有交付物（返回 True）
  4. 文件小于 20 字节空壳 → 视为无交付物
  5. 文件 > 1 MiB → 不按占位判（避免 IO 开销，返回 True 若存在）
  6. 读不开的文件 → 不误杀（交给存在性判定）
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.agents.react_core as rc  # noqa: E402


def _make_ctx(tool_results=None, started_at=None):
    return SimpleNamespace(
        task_progress=None,
        _verified_deliverable_paths=[],
        tool_results=tool_results or [],
        _react_started_at=started_at if started_at is not None else 0.0,
        _gate_events=[],
    )


def _write_tmp(content: str) -> str:
    fd, path = tempfile.mkstemp(suffix=".txt")
    with os.fdopen(fd, "w") as f:
        f.write(content)
    return path


# ── 测试 1: 文件存在但只含 "TODO: 待实现" → 无交付物 ──


def test_todo_only_file_no_deliverable():
    path = _write_tmp("TODO: 待实现\n")
    ctx = _make_ctx(started_at=0.0)
    # 通过 _required_task_file_paths 走磁盘兜底路径：把 path 放进 task 文本
    # 不容易在单测里注入，直接调 _file_is_placeholder 验证占位判定
    assert rc._file_is_placeholder(path), f"TODO-only 文件应被判占位: {path}"
    os.unlink(path)


# ── 测试 2: 文件存在但只含 "示例内容" 单行 → 无交付物 ──


def test_example_only_file_no_deliverable():
    path = _write_tmp("示例内容\n")
    assert rc._file_is_placeholder(path), f"示例-only 文件应被判占位: {path}"
    os.unlink(path)


# ── 测试 3: 文件存在、内容真实且非空 → 有交付物 ──


def test_real_content_file_is_deliverable():
    path = _write_tmp("# 真实交付物\n\n这里是详细的实现内容，包含多行说明。\n")
    assert not rc._file_is_placeholder(path), f"真实内容不应被判占位: {path}"
    os.unlink(path)


# ── 测试 4: 文件为空/纯空白 → 无交付物 ──


def test_empty_file_no_deliverable():
    path = _write_tmp("")
    assert rc._file_is_placeholder(path), f"空文件应被判占位: {path}"
    os.unlink(path)


# ── 测试 5: 文件 > 1 MiB → 不按占位判 ──


def test_large_file_not_placeholder():
    path = _write_tmp("x" * (2 * 1024 * 1024))
    assert not rc._file_is_placeholder(path), f"大文件不应被判占位: {path}"
    os.unlink(path)


# ── 测试 6: 读不开的文件 → 不误杀 ──


def test_unreadable_file_not_placeholder():
    # 不存在的文件：_file_is_placeholder 返回 False（交给存在性判定）
    assert not rc._file_is_placeholder("/nonexistent/path/foo.txt")
