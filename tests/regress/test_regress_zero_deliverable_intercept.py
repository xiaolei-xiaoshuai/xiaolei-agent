"""回归守卫: 零交付物拦截根因修复 (Pit 3)。

背景 (2026-11-26):
  - completion_contract._written_paths 包含 edit_file + shell 重定向 (> >> tee)
  - verify_claim._written_paths 仅包含 write_file (+ task_progress)
  - 导致「交付物存在」但验证门认为「无交付物」→ 零交付物拦截

修复：verify_claim._written_paths 与 completion_contract._written_paths 对齐，
同时支持 write_file、edit_file、shell 重定向写目标。
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.verify_claim import _written_paths as vc_written_paths
from core.multi_agent_v2.agents.completion_contract import _written_paths as cc_written_paths

pytestmark = pytest.mark.asyncio


class MockContext:
    """模拟 RunContext，只保留 verification_issue 需要的字段。"""

    def __init__(self):
        self.tool_results = []
        self.final_answer = ""
        self._agent_declared_complete = False
        self.task_description = "测试任务"
        self._written_files = []
        self.task_progress = None


def _make_write_result(path: str, content: str, success: bool = True) -> dict:
    return {
        "success": success,
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "result": {"content": [{"text": f"Written {len(content)} bytes"}]},
    }


def _make_edit_result(path: str, success: bool = True) -> dict:
    return {
        "success": success,
        "tool_call": {"name": "edit_file", "arguments": {"path": path, "old_string": "a", "new_string": "b"}},
        "result": {"content": [{"text": "Edited"}]} if success else {"content": [{"text": "Failed"}]},
    }


def _make_shell_result(command: str, stdout: str = "", exit_code: int = 0, success: bool = True) -> dict:
    return {
        "success": success,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": {"content": [{"text": stdout}], "exit_code": exit_code},
    }


def _normalize(paths):
    """归一化路径用于对比：展开 ~，转绝对路径，去重。"""
    import os
    out = []
    for p in paths:
        try:
            _abs = os.path.abspath(os.path.expanduser(str(p)))
        except Exception:
            continue
        if _abs and _abs not in out:
            out.append(_abs)
    return sorted(out)


async def test_written_paths_consistency_write_file():
    """write_file: 两边都应识别。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_write_result("a.txt", "content"))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc, f"write_file 不一致: vc={vc} cc={cc}"
    assert len(vc) == 1


async def test_written_paths_consistency_edit_file():
    """edit_file: 两边都应识别 (Pit 3 核心修复)。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_edit_result("b.txt"))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc, f"edit_file 不一致: vc={vc} cc={cc}"
    assert len(vc) == 1


async def test_written_paths_consistency_shell_redirect():
    """shell 重定向 >: 两边都应识别 (Pit 3 核心修复)。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_shell_result('echo "hello" > c.txt', exit_code=0))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc, f"shell redirect > 不一致: vc={vc} cc={cc}"
    assert len(vc) == 1
    assert any(p.endswith("c.txt") for p in vc)


async def test_written_paths_consistency_shell_redirect_append():
    """shell 重定向 >>: 两边都应识别。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_shell_result('echo "world" >> d.txt', exit_code=0))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc, f"shell redirect >> 不一致: vc={vc} cc={cc}"
    assert len(vc) == 1
    assert any(p.endswith("d.txt") for p in vc)


async def test_written_paths_consistency_shell_tee():
    """shell tee: 两边都应识别。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_shell_result('echo "tee" | tee e.txt', exit_code=0))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc, f"shell tee 不一致: vc={vc} cc={cc}"
    assert len(vc) == 1
    assert any(p.endswith("e.txt") for p in vc)


async def test_written_paths_consistency_mixed():
    """混合场景: write_file + edit_file + shell redirect 都应被两边识别且一致。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_write_result("f1.txt", "w"))
    ctx.tool_results.append(_make_edit_result("f2.txt"))
    ctx.tool_results.append(_make_shell_result('echo "s" > f3.txt', exit_code=0))
    ctx.tool_results.append(_make_shell_result('echo "t" | tee f4.txt', exit_code=0))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc, f"混合场景不一致: vc={vc} cc={cc}"
    assert len(vc) == 4


async def test_written_paths_failed_shell_ignored():
    """失败的 shell 重定向不应被识别 (只认成功条目)。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_shell_result('echo "x" > fail.txt', exit_code=1, success=False))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc == [], f"失败命令不应产生交付物: vc={vc} cc={cc}"


async def test_written_paths_dev_null_ignored():
    """/dev/null 等设备文件应被过滤。"""
    ctx = MockContext()
    ctx.tool_results.append(_make_shell_result('cmd > /dev/null', exit_code=0))

    vc = _normalize(vc_written_paths(ctx))
    cc = _normalize(cc_written_paths(ctx.tool_results))

    assert vc == cc == [], f"/dev/null 应被过滤: vc={vc} cc={cc}"


if __name__ == "__main__":
    import asyncio

    asyncio.run(test_written_paths_consistency_write_file())
    asyncio.run(test_written_paths_consistency_edit_file())
    asyncio.run(test_written_paths_consistency_shell_redirect())
    asyncio.run(test_written_paths_consistency_shell_redirect_append())
    asyncio.run(test_written_paths_consistency_shell_tee())
    asyncio.run(test_written_paths_consistency_mixed())
    asyncio.run(test_written_paths_failed_shell_ignored())
    asyncio.run(test_written_paths_dev_null_ignored())
    print("All Pit 3 tests passed!")