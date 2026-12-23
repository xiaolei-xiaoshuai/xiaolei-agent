"""回归: 禁止用 `task` 派"等待子代理"，后台扇出要有上限。

2026-10-22 dive 真机 (`9c67867c`):
  · 19:03:08 主代理派了一个 `572b0c71d025` 子代理，任务就是"等待子代理完成"；
    它自己 300s 超时、files_read=[]，白占一个槽位 + 一份 429 配额。
  · 真正该用的 `wait_agent` 当时被 max_tools 切片裁掉了 (P0-0 已修)；
    但即使工具可见，模型仍可能习惯性用 task 等 —— 要用机制拦。
  · 同一时段主代理 + 2 个 dive 内层 + 3 个 deerflow 子代理共享 ~7 RPM，
    429 风暴 19:02–19:16。后台扇出需要上限，超限先 wait_agent 收割。

修法:
  1) `_looks_like_waiter_task`: "等待/盯着/监控" + "子代理/后台/subagent"
     → 拒绝，明确要求改用 wait_agent / list_agents (不占子代理槽位)。
  2) `background=True` 时检查同一主会话下 live 后台子代理数，
     达到 `_MAX_BACKGROUND_PER_PARENT` (默认 2) → 拒绝并提示先 wait_agent。
"""
from unittest.mock import AsyncMock, patch

import pytest

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
from core.multi_agent_v2.agents.subagent import tool_handler as th


def test_waiter_detector_cases():
    assert th._looks_like_waiter_task("等待子代理完成")
    assert th._looks_like_waiter_task("等着后台任务跑完，再汇总")
    assert th._looks_like_waiter_task("监控 subagent 进度")
    assert th._looks_like_waiter_task("watch background agents")
    # 正常任务里的"等待"不能被误杀 (等编译/等下载, 不是等子代理)
    assert not th._looks_like_waiter_task("等待编译完成后再运行测试")
    assert not th._looks_like_waiter_task("分析 dive-into-llms 的 11 章")
    assert not th._looks_like_waiter_task("等待 3 秒后重试 fetch_url")


@pytest.mark.asyncio
async def test_waiter_subagent_rejected_and_not_spawned():
    with patch.object(spawn_mod, "task", AsyncMock()) as do_task:
        res = await th._handle_task({
            "description": "等待子代理",
            "prompt": "等待后台子代理分析完成，然后汇总结果",
            "background": False,
            "_session_id": "parent1",
        })

    assert res.get("success") is False, f"waiter 子代理必须被拒: {res!r}"
    err = res.get("error") or ""
    assert "wait_agent" in err and "list_agents" in err, (
        f"拒绝文案必须给正确工具: {err!r}"
    )
    do_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_waiter_rejected_even_when_background():
    with patch.object(spawn_mod, "task", AsyncMock()) as do_task:
        res = await th._handle_task({
            "description": "盯着后台",
            "prompt": "盯着子代理，完成后通知我",
            "background": True,
            "_session_id": "parent1",
        })
    assert res.get("success") is False
    do_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_legitimate_wait_task_still_allowed():
    """等编译/等 IO 是正常任务, 不能被 waiter 检测误杀。"""
    fake = {"success": True, "output": "ok", "session_id": "s1"}
    with patch.object(spawn_mod, "task", AsyncMock(return_value=fake)):
        res = await th._handle_task({
            "description": "跑测试",
            "prompt": "等待编译完成后再运行测试并汇总",
            "background": False,
            "_session_id": "parent1",
        })
    assert res.get("success") is True, f"正常任务被误杀: {res!r}"


@pytest.mark.asyncio
async def test_background_fanout_cap_rejects_third():
    with patch.object(spawn_mod, "live_background_count", return_value=2), \
         patch.object(spawn_mod, "task", AsyncMock()) as do_task:
        res = await th._handle_task({
            "description": "分析 chapter7-11",
            "prompt": "分析 chapter7-11 的 5 个 notebook",
            "background": True,
            "_session_id": "parent1",
        })

    assert res.get("success") is False, f"超过后台扇出上限必须拒绝: {res!r}"
    err = res.get("error") or ""
    assert "上限" in err and "wait_agent" in err, f"文案要指引 wait_agent: {err!r}"
    do_task.assert_not_awaited()


@pytest.mark.asyncio
async def test_background_under_cap_allowed():
    fake = {"success": True, "output": "started", "session_id": "bg1"}
    with patch.object(spawn_mod, "live_background_count", return_value=1), \
         patch.object(spawn_mod, "task", AsyncMock(return_value=fake)) as do_task:
        res = await th._handle_task({
            "description": "分析 chapter1-6",
            "prompt": "分析 chapter1-6 的 6 个 notebook",
            "background": True,
            "_session_id": "parent1",
        })
    assert res.get("success") is True, f"未到上限应放行: {res!r}"
    do_task.assert_awaited()
