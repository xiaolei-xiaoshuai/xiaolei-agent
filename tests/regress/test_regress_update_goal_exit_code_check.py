"""回归守卫: update_goal(action="complete") 关键命令真实 exit code 校验 (2026-12-20 §七 漏洞 2)。

根因: agent 在 update_goal reason 里口称「测试通过、退出码 0」，但工具真实结果
显示 mvn test / pytest 等关键命令已失败（EXIT=1），系统却按口述放行完成。

修法: 在 _handle_update_goal 的 complete 分支中，扫描 ctx.tool_results 里失败的
关键命令（execute_shell/execute_python，success=False 或 exit!=0）；若 reason 里宣称
退出码 0 或「测试通过/编译通过」，则返回 err 驳回，完成声明需以工具真实 exit code
为准。

注: 任何失败的 shell 命令已被 verification_issue 拦截（本会话最后一次验证失败），
本守卫补充的是「reason 口称退出码 0/通过 但实际失败」的精准拦截。

守卫 (6 例):
  1. 关键命令失败 + reason 宣称退出码 0 → 硬拦（我的精准拦截）
  2. 关键命令失败 + reason 宣称「测试通过」 → 硬拦（verification_issue 或我的拦截）
  3. 关键命令成功 + reason 宣称退出码 0 → 放行
  4. 无失败命令 + reason 宣称退出码 0 → 放行（无失败可口称，无 mismatch）
  5. 关键命令失败 + reason 未宣称 exit/通过 → 仍被 verification_issue 拦（现有行为）
  6. edit_file 失败不计入关键命令扫描 → 不额外拦（verification_issue 视情况而定）
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402


def _ctx(tool_results=None):
    return SimpleNamespace(
        plan=[],
        _agent_claims_complete=False,
        _goal_progress_note="",
        tool_results=tool_results or [],
        _agent_declared_complete=False,
        _gate_events=[],
    )


def _shell_fail(command, exit_code=1):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": False,
        "result": {"content": [{"text": "build failed"}]},
        "metadata": {"exit": exit_code, "mode": "local"},
    }


def _shell_ok(command, exit_code=0):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": True,
        "result": {"content": [{"text": "BUILD SUCCESS"}]},
        "metadata": {"exit": exit_code, "mode": "local"},
    }


# ── 测试 1: 关键命令失败 + reason 宣称退出码 0 → 硬拦 ──


def test_key_cmd_failed_reason_claims_exit_zero_blocked():
    ctx = _ctx(tool_results=[_shell_fail("mvn test", 1)])
    result = asyncio.run(
        tr._handle_update_goal(
            {"action": "complete", "reason": "测试通过，MVN_EXIT=0，退出码 0"},
            ctx,
        )
    )
    assert result["ok"] is False, f"应硬拦: {result}"
    assert "关键命令真实执行失败" in result["error"], result["error"]
    assert ctx._agent_declared_complete is False


# ── 测试 2: 关键命令失败 + reason 宣称「测试通过」 → 硬拦 ──


def test_key_cmd_failed_reason_claims_pass_blocked():
    ctx = _ctx(tool_results=[_shell_fail("pytest", 1)])
    result = asyncio.run(
        tr._handle_update_goal(
            {"action": "complete", "reason": "所有测试通过，编译无误"},
            ctx,
        )
    )
    assert result["ok"] is False, f"应硬拦: {result}"


# ── 测试 3: 关键命令成功 + reason 宣称退出码 0 → 放行 ──


def test_key_cmd_ok_reason_claims_exit_zero_passed():
    ctx = _ctx(tool_results=[_shell_ok("mvn test", 0)])
    result = asyncio.run(
        tr._handle_update_goal(
            {"action": "complete", "reason": "测试通过，退出码 0"},
            ctx,
        )
    )
    assert result["ok"] is True, f"应放行: {result}"
    assert ctx._agent_declared_complete is True


# ── 测试 4: 无失败命令 + reason 宣称退出码 0 → 放行（无 mismatch） ──


def test_no_failed_cmd_reason_claims_exit_zero_passed():
    ctx = _ctx(tool_results=[_shell_ok("mvn test", 0)])
    result = asyncio.run(
        tr._handle_update_goal(
            {"action": "complete", "reason": "退出码 0，所有检查均已通过"},
            ctx,
        )
    )
    assert result["ok"] is True, f"应放行: {result}"


# ── 测试 5: 关键命令失败 + reason 未宣称 exit/通过 → verification_issue 现有拦截 ──


def test_key_cmd_failed_reason_no_claim_blocked_by_verification():
    ctx = _ctx(tool_results=[_shell_fail("mvn test", 1)])
    result = asyncio.run(
        tr._handle_update_goal(
            {"action": "complete", "reason": "还在修编译错误，未完成"},
            ctx,
        )
    )
    assert result["ok"] is False, f"验证器失败应被拦: {result}"


# ── 测试 6: edit_file 失败不计入关键命令扫描 ──


def test_edit_file_failure_not_key_cmd():
    ctx = _ctx(
        tool_results=[
            {
                "tool_call": {"name": "edit_file", "arguments": {"path": "a.py"}},
                "success": False,
                "result": {"content": [{"text": "edit failed"}]},
                "metadata": {"exit": 1, "mode": "local"},
            }
        ]
    )
    result = asyncio.run(
        tr._handle_update_goal(
            {"action": "complete", "reason": "退出码 0"},
            ctx,
        )
    )
    assert result["ok"] is True, f"edit_file 失败不应被当关键命令拦: {result}"
