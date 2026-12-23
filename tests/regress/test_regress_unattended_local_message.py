"""回归守卫: 无人值守下 mode=local 的拒绝文案必须说真话 (2026-11-12)

现场根因 (小雷考题 01–04 实测):
  评测用 `python3 cli.py "<任务>"` 单命令模式 (无 TTY)。CLI 照样注册了权限回调,
  但回调内部因非 TTY 立刻 `return None`。`permission_gate` 的无人值守判断只看
  `has_permission_ask_callback()` —— **有回调 ≠ 有人在**, 于是跳过"问不到人"分支,
  走到危险地板拒绝, 回给模型一句

      「用户拒绝了 execute_shell 的执行请求」

  模型据此以为"是用户不让做", 反复重试同一操作 (01 撞 8 次 / 02 撞 4 次 /
  03 撞 4 次 / 04 撞 2 次), 轮次全烧光。

修法 (语义不变, 只改可观测性):
  - 新增 `clarification_service.can_ask_human()` = 有回调 **且** stdin/stdout 都是 TTY;
  - 拒绝分支按它分流文案: 无人值守 + local → 「mode=local 命令未执行…请用默认沙盒」;
  - 真有 TTY 且用户点了拒绝 → 保持旧文案「用户拒绝了…」(不掩盖真实拒绝)。

守卫:
  A. 无 TTY + 回调在场 + mode=local → 拒绝, 文案含「无人值守 / 沙盒」, **不含**「用户拒绝」;
  B. 有 TTY + 用户明确 deny → 旧文案不变, asked=True;
  C. 负面对照: 无 TTY + 沙盒模式 → 照旧放行 (隔离是默认, 不误伤无人值守可用性)。
"""

import asyncio
import sys

import pytest

from core.multi_agent_v2.tools.permission_gate import check_tool_permission


def _args(mode: str, cmd: str = "python3 -c \"print(1)\""):
    return {"command": cmd, "mode": mode}


async def _real_cli_callback(monkeypatch, tty: bool):
    """注册真实 CLI 回调 (它在非 TTY 下 return None), 并模拟 TTY 状态。

    返回 (service, 原回调) —— 用例结束必须还原槽位, 防跨用例串场。
    """
    monkeypatch.setattr(sys.stdin, "isatty", lambda *a, **k: tty, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda *a, **k: tty, raising=False)
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    saved = cs._permission_ask_callback
    from cli import enhanced_cli
    enhanced_cli._import_core_services()
    return cs, saved


@pytest.mark.asyncio
async def test_unattended_local_mode_message_is_truthful(monkeypatch):
    """A: 无 TTY + local → 「无人值守」而不是「用户拒绝」。"""
    cs, saved = await _real_cli_callback(monkeypatch, tty=False)
    try:
        assert cs.can_ask_human() is False, "非 TTY 下不能算'有人可问'"
        out = await check_tool_permission("execute_shell", _args("local"), None)
        assert out.allowed is False, "local 模式无人值守仍必须拒绝 (出墙三原则不变)"
        assert "无人值守" in out.message, out.message
        assert "沙盒" in out.message, f"必须指路沙盒: {out.message}"
        assert "用户拒绝" not in out.message, (
            f"问不到人时不许谎报'用户拒绝': {out.message}")
        assert out.reason == "无人值守环境无法交互确认 + local 模式无沙盒隔离"
        assert out.asked is False, "没人能应答 → asked 必须为 False"
    finally:
        cs._permission_ask_callback = saved


@pytest.mark.asyncio
async def test_tty_user_deny_keeps_old_wording(monkeypatch):
    """B: 真有 TTY + 用户 deny → 旧文案/asked 语义不变。"""
    monkeypatch.setattr(sys.stdin, "isatty", lambda *a, **k: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda *a, **k: True, raising=False)
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    saved = cs._permission_ask_callback

    async def cb_deny(q):
        return "deny"

    cs._permission_ask_callback = cb_deny
    try:
        out = await check_tool_permission("execute_shell", _args("local"), None)
        assert out.allowed is False
        assert out.asked is True, "有人在且明确拒绝 → asked=True"
        assert "用户拒绝" in out.message, out.message
    finally:
        cs._permission_ask_callback = saved


@pytest.mark.asyncio
async def test_unattended_sandbox_mode_still_allowed(monkeypatch):
    """C: 负面对照 —— 沙盒模式无人值守照旧放行 (隔离是默认)。"""
    cs, saved = await _real_cli_callback(monkeypatch, tty=False)
    try:
        out = await check_tool_permission("execute_shell", _args("sandbox"), None)
        assert out.allowed is True, out.message
    finally:
        cs._permission_ask_callback = saved
