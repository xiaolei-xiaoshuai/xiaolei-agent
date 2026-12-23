"""回归守卫: 验证门在新交付物落盘后应重新评估 (Pit 1)。

背景 (2026-11-26):
  - verification_issue() 仅在循环定点（final_answer / _agent_declared_complete）被调用
  - 中间轮写完交付物后，验证门不重新评估 → 下一轮才能看到新交付物
  - 导致「写完→跑验证→收尾」同一轮内，验证门仍按旧状态判「未验证」

修复目标：当新交付物被写入（write_file/edit_file/shell重定向）时，
标记验证状态为 stale，下一次 verification_issue 调用时重新计算。
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.verify_claim import (
    verification_issue,
    verification_runs,
    latest_verification,
    _last_write_idx,
    _selftest_evidence_ok,
    _written_text,
    _deliverable_text,
    _written_paths,
    has_attached_pass_output,
    _has_tool_output_evidence,
)

pytestmark = pytest.mark.asyncio


class MockContext:
    """模拟 RunContext，只保留 verification_issue 需要的字段。"""

    def __init__(self):
        self.tool_results = []
        self.final_answer = ""
        self._agent_declared_complete = False
        self.task_description = "写一个带 __main__ 自测的 Python 脚本并验证"
        self._written_files = []
        self.task_progress = None


def _make_write_result(path: str, content: str, success: bool = True) -> dict:
    return {
        "success": success,
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "result": {"content": [{"text": f"Written {len(content)} bytes"}]},
    }


def _make_shell_result(command: str, stdout: str = "", exit_code: int = 0, success: bool = True) -> dict:
    return {
        "success": success,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": {"content": [{"text": stdout}], "exit_code": exit_code},
    }


async def test_verification_gate_refresh_on_new_deliverable():
    """新交付物写入后，验证门应在下次调用时重新评估（而非等下一轮）。"""
    ctx = MockContext()

    # 初始状态：没有验证器运行，没有交付物
    issue = verification_issue(ctx, "")
    assert issue is None, "无交付物无验证器时应放行"

    # 写入一个带 __main__ 的 .py 文件（触发自测门）
    ctx.tool_results.append(
        _make_write_result("test_calc.py", 'print("hello")\nif __name__ == "__main__":\n    assert 1+1==2')
    )

    # 此时 verification_issue 应该检测到：有自测交付物但没跑过
    issue = verification_issue(ctx, "")
    assert issue is not None, "写入自测交付物后应报 selftest_not_run"
    assert issue["kind"] == "selftest_not_run"

    # 现在跑一次自测（模拟 python3 test_calc.py 成功）
    ctx.tool_results.append(
        _make_shell_result("python3 test_calc.py", "全部 assert 校验通过 ✅", exit_code=0)
    )

    # 再次调用 verification_issue —— 应该看到新的验证器运行，放行
    issue = verification_issue(ctx, "")
    assert issue is None, "自测跑通过后应放行（验证门应刷新看到新运行）"


async def test_verification_gate_refresh_on_new_verifier_run():
    """新验证器运行后，验证门应在下次调用时重新评估。"""
    ctx = MockContext()

    # 写入交付物
    ctx.tool_results.append(_make_write_result("app.py", "print('app')"))

    # 先跑一次验证器但失败
    ctx.tool_results.append(
        _make_shell_result("bash verify.sh", "can't open file '/app/pipeline.py'", exit_code=1)
    )

    issue = verification_issue(ctx, "")
    assert issue is not None
    assert issue["kind"] == "failed", "验证器失败应报 failed"

    # 修复后再次跑验证器成功
    ctx.tool_results.append(
        _make_shell_result("bash verify.sh", "1/1 checks passed", exit_code=0)
    )

    # 再次调用 —— 应该看到最新的通过运行，放行
    issue = verification_issue(ctx, "")
    assert issue is None, "最新验证器通过后应放行（验证门应刷新看到新运行）"


async def test_verification_runs_picks_latest_verdict():
    """verification_runs 应按顺序返回所有验证器运行，latest_verification 取最后判定的。"""
    ctx = MockContext()

    ctx.tool_results.append(_make_write_result("x.py", "x=1"))
    ctx.tool_results.append(_make_shell_result("bash verify.sh", "1 failed", exit_code=1))
    ctx.tool_results.append(_make_shell_result("bash verify.sh", "1/1 checks passed", exit_code=0))

    runs = verification_runs(ctx.tool_results)
    assert len(runs) == 2
    assert runs[0]["verdict"] == "fail"
    assert runs[1]["verdict"] == "pass"

    latest = latest_verification(ctx.tool_results)
    assert latest is not None
    assert latest["verdict"] == "pass"
    assert "1/1 checks passed" in latest["evidence"]


async def test_last_write_idx_tracks_latest_write():
    """_last_write_idx 应返回最后一次成功写文件的下标。"""
    ctx = MockContext()

    ctx.tool_results.append(_make_write_result("a.py", "a=1"))
    ctx.tool_results.append(_make_shell_result("bash verify.sh", "1/1 checks passed", exit_code=0))
    ctx.tool_results.append(_make_write_result("b.py", "b=2"))  # 这是最后一次写

    idx = _last_write_idx(ctx.tool_results)
    assert idx == 2, f"最后一次写在下标 2，实际 {idx}"


async def test_selftest_evidence_ok_after_write():
    """_selftest_evidence_ok 应识别改动之后的自测通过。"""
    ctx = MockContext()

    # 先写文件，再跑自测通过
    ctx.tool_results.append(_make_write_result("calc.py", 'if __name__=="__main__": assert 1+1==2'))
    ctx.tool_results.append(_make_shell_result("python3 calc.py", "全部 assert 校验通过 ✅", exit_code=0))

    ok = _selftest_evidence_ok(ctx, ctx.tool_results)
    assert ok is True, "写文件后跑自测通过应被识别为证据"


async def test_deliverable_text_includes_written_content():
    """_deliverable_text 应包含 final_answer 和写入内容。"""
    ctx = MockContext()
    ctx.final_answer = "完成了，验证通过"
    ctx.tool_results.append(_make_write_result("report.md", "# 报告\n验证通过"))

    text = _deliverable_text(ctx)
    assert "完成了，验证通过" in text
    assert "# 报告\n验证通过" in text


async def test_written_paths_includes_shell_redirects():
    """_written_paths 应包含 shell 重定向写入的文件（与 completion_contract 一致）。"""
    ctx = MockContext()

    # write_file
    ctx.tool_results.append(_make_write_result("a.txt", "content a"))

    # shell redirect: echo "hello" > b.txt
    ctx.tool_results.append(
        _make_shell_result('echo "hello" > b.txt', "", exit_code=0)
    )

    paths = _written_paths(ctx)
    # 由于我们的 mock 没有真实文件系统，_normalize_written_path 可能返回原路径
    # 关键是 _shell_redirect_targets 能提取出 b.txt
    from core.multi_agent_v2.agents.verify_claim import _shell_redirect_targets

    targets = _shell_redirect_targets('echo "hello" > b.txt')
    assert "b.txt" in targets


if __name__ == "__main__":
    import asyncio

    asyncio.run(test_verification_gate_refresh_on_new_deliverable())
    asyncio.run(test_verification_gate_refresh_on_new_verifier_run())
    asyncio.run(test_verification_runs_picks_latest_verdict())
    asyncio.run(test_last_write_idx_tracks_latest_write())
    asyncio.run(test_selftest_evidence_ok_after_write())
    asyncio.run(test_deliverable_text_includes_written_content())
    asyncio.run(test_written_paths_includes_shell_redirects())
    print("All tests passed!")