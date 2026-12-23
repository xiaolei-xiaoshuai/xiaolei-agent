"""确认门①回归守卫 — mode=local 命令无人值守必须拒绝, 不许静默放行。

真实事故 (2026-10-20 真机 3fix 验证): `rm ~/x` 走 [本地] 模式真删了宿主文件。
根因链: `rm` 不在 ShellGuard 高危射程 (只拦 rm -rf / 和敏感路径) →
permission_gate 落在 "ask" 级 → request_permission(unaskable_policy="allow")
→ 无人值守 (piped stdin / 无确认回调) 静默放行 → 本地无沙盒真删。

语义 (用户拍板的出墙三原则): 隔离是默认, 出墙靠确认; 人不在场 = 不许出墙。
本地模式 = 出墙。沙盒模式保持 unaskable→allow (非破坏性, 保无人值守可用)。
"""

import pytest

from core.multi_agent_v2.tools.permission_gate import (
    GateOutcome,
    check_tool_permission,
)


async def _set_cb(cb):
    """直改 clarification service 单例的回调槽"""
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    cs._permission_ask_callback = cb
    return cs


def _args(mode=None, cmd="rm ~/x.txt"):
    a = {"command": cmd}
    if mode is not None:
        a["mode"] = mode
    return a


@pytest.mark.asyncio
async def test_local_mode_ask_tier_denied_when_unaskable():
    """无人值守 (无回调) + mode=local + ask 级命令 → 拒绝, 且文案指路沙盒"""
    await _set_cb(None)
    out = await check_tool_permission("execute_shell", _args("local"), None)
    assert isinstance(out, GateOutcome)
    assert out.allowed is False, "无人值守的 local 模式必须拒绝"
    assert not out.banned, "是确认门拒绝, 不是禁令"
    assert "沙盒" in out.message, f"必须给模型指路沙盒: {out.message}"


@pytest.mark.asyncio
async def test_sandbox_mode_ask_tier_still_allowed_when_unaskable():
    """无人值守 + 沙盒模式 (默认) → 放行 (非破坏性, 保无人值守可用)"""
    await _set_cb(None)
    out = await check_tool_permission("execute_shell", _args(None), None)
    assert out.allowed is True, out.message


@pytest.mark.asyncio
async def test_local_mode_asked_when_askable_and_user_denies():
    """有确认回调 + mode=local → 照旧弹确认; 用户拒绝 → 拒绝"""
    async def cb_deny(q):
        return "deny"
    await _set_cb(cb_deny)
    out = await check_tool_permission("execute_shell", _args("local"), None)
    assert out.allowed is False
    assert out.asked is True, "回调在场必须走询问而不是直接拒"


@pytest.mark.asyncio
async def test_local_mode_asked_when_askable_and_user_allows():
    """有确认回调 + mode=local → 用户放行 → 执行"""
    async def cb_allow(q):
        return "allow"
    await _set_cb(cb_allow)
    out = await check_tool_permission("execute_shell", _args("local"), None)
    assert out.allowed is True, out.message


@pytest.mark.asyncio
async def test_banned_local_denied_regardless_of_askability():
    """banned 级命令任何模式都直接禁 (语义不变)"""
    await _set_cb(None)
    out = await check_tool_permission(
        "execute_shell", _args("local", cmd="ssh x@host"), None)
    assert out.allowed is False and out.banned


@pytest.mark.asyncio
async def test_safe_command_local_still_allowed_when_unaskable():
    """只读白名单命令 + mode=local + 无人值守 → 放行 (白名单语义不变)"""
    await _set_cb(None)
    out = await check_tool_permission(
        "execute_shell", _args("local", cmd="ls /tmp"), None)
    assert out.allowed is True, out.message
    assert out.tier == "safe"
