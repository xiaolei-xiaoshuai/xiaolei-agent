"""回归守卫: permission_gate 对 mode=local 命令的处理改为「先说明原因，再尝试权限确认，由用户决定」 (2026-12-15)

现场根因:
  无人值守下 mode=local 命令直接返回拒绝，不给用户确认机会，模型只能
  收到「未执行」却不知道是「系统拒绝」还是「用户拒绝」，导致盲目重试。

修法:
  - 移除 permission_gate.py 中 mode=local + can_ask_human()==False 的直接拒绝分支
  - 让代码走到 request_permission()：由 CLI 回调决定 allow/deny/None
  - 回调返回 None (无法应答) 时，由 unaskable_policy 裁决：
    足够宿主且危险 → deny；否则 → allow
  - 拒绝文案区分「用户明确拒绝」(asked=True) 与「无法联系用户确认」(asked=False)

守卫:
  1. 有 TTY + 用户 allow → allowed=True, asked=True
  2. 有 TTY + 用户 deny → allowed=False, asked=True, 文案含「用户拒绝」
  3. 无 TTY + 危险命令 (rm -rf) → allowed=False, asked=False, 文案不含「用户拒绝」
  4. 无 TTY + mode=local 任何命令 (含 python3 -c) → allowed=False, asked=False (mode=local=出墙, _dangerous=True → unaskable_policy=deny)
  5. 无 TTY + 无回调 → allowed=False, asked=False, 文案不含「用户拒绝」
"""

import asyncio
import sys

import pytest

from core.multi_agent_v2.tools.permission_gate import check_tool_permission


def _args(mode: str, cmd: str):
    return {"command": cmd, "mode": mode}


def _register_callback(cs, cb, monkeypatch, tty: bool):
    """注册权限回调并模拟 TTY 状态，返回 (cs, saved_callback)。

    显式设置 _permission_ask_requires_tty=True，使 can_ask_human() 真正检查 TTY，
    与真实无人值守环境一致（与 test_regress_unattended_local_message 保持同口径）。
    """
    monkeypatch.setattr(sys.stdin, "isatty", lambda *a, **k: tty, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda *a, **k: tty, raising=False)
    saved_cb = cs._permission_ask_callback
    saved_tty = cs._permission_ask_requires_tty
    cs._permission_ask_callback = cb
    cs._permission_ask_requires_tty = True
    return cs, saved_cb, saved_tty


def _restore(cs, saved_cb, saved_tty):
    cs._permission_ask_callback = saved_cb
    cs._permission_ask_requires_tty = saved_tty


@pytest.mark.asyncio
async def test_local_mode_tty_user_allow(monkeypatch):
    """1: 有 TTY + 用户 allow → allowed=True, asked=True。"""
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    cs, saved_cb, saved_tty = _register_callback(cs, lambda q: "allow", monkeypatch, tty=True)
    try:
        assert cs.can_ask_human() is True
        out = await check_tool_permission("execute_shell", _args("local", "python3 -c \"print(1)\""), None)
        assert out.allowed is True, f"期望允许: {out.message}"
        assert out.asked is True, "有人在场且回调返回 allow → asked=True"
    finally:
        _restore(cs, saved_cb, saved_tty)


@pytest.mark.asyncio
async def test_local_mode_tty_user_deny(monkeypatch):
    """2: 有 TTY + 用户 deny → allowed=False, asked=True, 文案含「用户拒绝」。"""
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    cs, saved_cb, saved_tty = _register_callback(cs, lambda q: "deny", monkeypatch, tty=True)
    try:
        out = await check_tool_permission("execute_shell", _args("local", "rm -rf /tmp/test_dir"), None)
        assert out.allowed is False, f"期望拒绝: {out.message}"
        assert out.asked is True, "有人在场且明确拒绝 → asked=True"
        assert "用户拒绝" in out.message, f"必须说明是用户拒绝: {out.message}"
    finally:
        _restore(cs, saved_cb, saved_tty)


@pytest.mark.asyncio
async def test_local_mode_unattended_dangerous_denied(monkeypatch):
    """3: 无 TTY + 危险命令 (rm -rf) → allowed=False, asked=False, 文案不含「用户拒绝」。"""
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    cs, saved_cb, saved_tty = _register_callback(cs, lambda q: None, monkeypatch, tty=False)
    try:
        assert cs.can_ask_human() is False, "非 TTY 下不能算'有人可问'"
        out = await check_tool_permission("execute_shell", _args("local", "rm -rf /tmp/dangerous"), None)
        assert out.allowed is False, f"危险命令足够宿主，无人值守必须拒绝: {out.message}"
        assert out.asked is False, "无法应答 → asked 必须为 False"
        assert "用户拒绝" not in out.message, (
            f"问不到人时不许谎报'用户拒绝': {out.message}")
        assert "无人值守" in out.message or "无法弹出" in out.message, out.message
    finally:
        _restore(cs, saved_cb, saved_tty)


@pytest.mark.asyncio
async def test_local_mode_unattended_any_command_denied(monkeypatch):
    """4: 无 TTY + mode=local 任何命令 → 都被拒绝 (mode=local 本身=出墙, 无沙盒隔离)。

    即使是非破坏性命令 (python3 -c), 只要 mode=local 就足够宿主、无隔离,
    无人值守时必须拒绝, 不能静默放行。unaskable_policy 因 _dangerous=True
    (mode=local 总被标记危险) 且 _reaches_host=True 而裁决 deny。
    """
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    cs, saved_cb, saved_tty = _register_callback(cs, lambda q: None, monkeypatch, tty=False)
    try:
        out = await check_tool_permission("execute_shell", _args("local", "python3 -c \"print(1)\""), None)
        assert out.allowed is False, f"mode=local 无人值守必须拒绝: {out.message}"
        assert out.asked is False, "无法应答 → asked 必须为 False"
        assert "用户拒绝" not in out.message, (
            f"问不到人时不许谎报'用户拒绝': {out.message}")
        assert "无人值守" in out.message or "无法弹出" in out.message, out.message
    finally:
        _restore(cs, saved_cb, saved_tty)


@pytest.mark.asyncio
async def test_local_mode_unattended_no_callback(monkeypatch):
    """5: 无 TTY + 无回调 → allowed=False, asked=False, 文案不含「用户拒绝」。"""
    from core.services.clarification_service import get_clarification_service
    cs = get_clarification_service()
    saved_cb = cs._permission_ask_callback
    saved_tty = cs._permission_ask_requires_tty
    cs._permission_ask_callback = None  # 完全没有回调
    cs._permission_ask_requires_tty = True
    monkeypatch.setattr(sys.stdin, "isatty", lambda *a, **k: False, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda *a, **k: False, raising=False)
    try:
        assert cs.can_ask_human() is False
        out = await check_tool_permission("execute_shell", _args("local", "python3 -c \"print(1)\""), None)
        assert out.allowed is False, f"无回调且无 TTY → 拒绝: {out.message}"
        assert out.asked is False, "无法应答 → asked 必须为 False"
        assert "用户拒绝" not in out.message, (
            f"无法联系用户时不许谎报'用户拒绝': {out.message}")
    finally:
        cs._permission_ask_callback = saved_cb
        cs._permission_ask_requires_tty = saved_tty
