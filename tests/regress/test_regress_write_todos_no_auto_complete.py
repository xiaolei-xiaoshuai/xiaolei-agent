"""回归守卫: write_todos 全 completed 不再自动置完成标志 (2026-11-15)。

根因: 旧实现中 write_todos 全 completed 会直接置 `ctx._agent_claims_complete = True`，
让 agent 通过刷 todo 进度"骗"系统认为任务已完成，绕过交付物证据门。

修法: write_todos 仅记录进度（`_goal_progress_note = "X/Y 完成"`），不再触
碰 `_agent_claims_complete`；完成判定由 update_goal(action="complete") +
完成门（交付物证据）独立决定。

守卫 (6 例):
  1. 全 completed 后 `_agent_claims_complete` 保持 False
  2. update_goal(complete) 在有失败验证且无交付物时仍被完成门拦截
  3. todo 进度只记 "X/Y 完成"，≠ 任务完成（`_agent_claims_complete` 为 False）
  4. 无 ctx 时退化为纯确认，不崩溃
  5. 空 todos 不触发任何逻辑
  6. 部分 completed 不置完成标志
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402
from core.multi_agent_v2.tools.tool_result import is_ok  # noqa: E402
from core.multi_agent_v2.tools.tool_registry import _handle_update_goal  # noqa: E402


def _ctx(claims_complete=False, plan=None, tool_results=None):
    return SimpleNamespace(
        plan=plan or [],
        _agent_claims_complete=claims_complete,
        _goal_progress_note="",
        tool_results=tool_results or [],
    )


# ── 测试 1: 全 completed 后 `_agent_claims_complete` 保持 False ──


def test_all_completed_does_not_set_agent_claims_complete():
    """所有 todo 完成后，write_todos 不得自动置 _agent_claims_complete = True。"""
    steps = [
        SimpleNamespace(index=1, description="读取配置", status="pending"),
        SimpleNamespace(index=2, description="写解法", status="pending"),
    ]
    ctx = _ctx(
        claims_complete=False,
        plan=steps,
        tool_results=[
            {
                "tool_call": {"name": "write_file", "arguments": {"path": "/Users/Admin/Desktop/写解法.py"}},
                "success": True,
                "result": {"content": [{"text": "ok"}]},
            }
        ],
    )
    asyncio.run(
        tr._handle_write_todos(
            {
                "todos": [
                    {"content": "读取配置", "status": "completed"},
                    {"content": "写解法", "status": "completed"},
                ]
            },
            ctx,
        )
    )
    assert ctx._agent_claims_complete is False, (
        f"全 completed 不应自动置完成标志: {ctx._agent_claims_complete}"
    )
    # 进度笔记应记为 2/2 完成
    assert ctx._goal_progress_note == "2/2 完成", ctx._goal_progress_note


# ── 测试 2: update_goal(complete) 在失败验证+无交付物时被完成门拦截 ──


def test_update_goal_complete_blocked_by_failed_verification():
    """update_goal(action="complete") 有失败验证且无交付物时，应被完成门拦截
    （返回 err，不置 _agent_declared_complete）。"""
    ctx = _ctx(
        tool_results=[
            {
                "tool_call": {"name": "execute_shell", "arguments": {"command": "bash verify.sh"}},
                "success": False,
                "result": {"content": [{"text": "[本地] 返回码 1\nverify.sh: cluster_format: FAIL"}]},
            }
        ]
    )
    result = asyncio.run(
        _handle_update_goal({"action": "complete", "reason": "全部完成"}, ctx)
    )
    assert not is_ok(result), f"完成声明应被完成门拦截: {result}"
    assert ctx._agent_declared_complete is False, (
        f"被拦截时不应置 _agent_declared_complete: {ctx._agent_declared_complete}"
    )


# ── 测试 3: todo 进度只记 "X/Y 完成"，≠ 任务完成 ──


def test_progress_note_records_x_y_without_claiming_complete():
    """部分完成时，只记进度笔记 "X/Y 完成"，不置完成标志。"""
    steps = [
        SimpleNamespace(index=1, description="读取配置", status="pending"),
        SimpleNamespace(index=2, description="写解法", status="pending"),
        SimpleNamespace(index=3, description="跑测试", status="pending"),
    ]
    ctx = _ctx(plan=steps)
    asyncio.run(
        tr._handle_write_todos(
            {
                "todos": [
                    {"content": "读取配置", "status": "completed"},
                    {"content": "写解法", "status": "in_progress"},
                    {"content": "跑测试", "status": "pending"},
                ]
            },
            ctx,
        )
    )
    assert ctx._goal_progress_note == "1/3 完成", ctx._goal_progress_note
    assert ctx._agent_claims_complete is False, (
        f"进度不等于完成: {ctx._agent_claims_complete}"
    )


# ── 测试 4: 无 ctx 时退化为纯确认 ──


def test_no_ctx_pure_confirmation():
    """无 ctx 时退化为纯确认，不崩溃，返回清单已更新。"""
    result = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "测试项", "status": "completed"}]},
            None,
        )
    )
    assert "任务清单已更新" in result["data"], result["data"]


# ── 测试 5: 空 todos 不触发 ──


def test_empty_todos_early_return():
    """空 todos 直接返回，不设置进度笔记，不置完成标志。"""
    ctx = _ctx()
    result = asyncio.run(tr._handle_write_todos({"todos": []}, ctx))
    assert "todos 为空" in result["data"], result["data"]
    assert ctx._goal_progress_note == "", ctx._goal_progress_note


# ── 测试 6: 部分 completed 不置完成标志 ──


def test_partial_completed_no_auto_complete_flag():
    """部分 todo completed 时，`_agent_claims_complete` 保持 False。"""
    steps = [
        SimpleNamespace(index=1, description="读取配置", status="pending"),
        SimpleNamespace(index=2, description="写解法", status="pending"),
    ]
    ctx = _ctx(claims_complete=False, plan=steps)
    asyncio.run(
        tr._handle_write_todos(
            {
                "todos": [
                    {"content": "读取配置", "status": "completed"},
                    {"content": "写解法", "status": "pending"},
                ]
            },
            ctx,
        )
    )
    assert ctx._agent_claims_complete is False, (
        f"部分 completed 不应置完成标志: {ctx._agent_claims_complete}"
    )
