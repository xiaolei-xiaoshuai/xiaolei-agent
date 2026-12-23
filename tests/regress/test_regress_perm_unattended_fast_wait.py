"""回归守卫 (2026-11-21): 非交互权限确认不再干等 60s, 且安全边界不放松。

现场: /run 无人值守, integrator/qa 各有一条 execute_shell 危险命令弹权限请求,
回调 (伪 TTY/阻塞弹窗) 迟迟不应 → wait_for(PERM_TIMEOUT=60s) 到点判 deny →
节点失败。白等 60s + 节点失败双输。

修法 (core/multi_agent_v2/tools/permission_gate.py):
  - 受控开关 XIAOLEI_PERM_FAST_WAIT (秒, 默认 10.0; 设 0 回滚旧行为);
  - _bounded_permission_wait() 在全局锁内给权限回调套短超时包装, 超时返回
    None (不是 "deny") → 走调用方既有 unaskable_policy 裁决:
      · 够到宿主且危险 → deny (危险命令仍被拦, 零副作用)
      · 沙盒/非危险操作 → allow (跳过权限动作继续执行, 不误杀节点)

本文件证明:
  ① 短超时数值解析 + 回滚开关
  ② 挂死回调在短超时后快速返回 (不白等 60s), 沙盒操作继续
  ③ 同样场景下, 够到宿主且危险的命令仍被拒绝 (安全语义保持)
  ④ 提权命令挂死回调 → 仍拒绝
  ⑤ 开关关闭 (0) → 回到旧语义: 由 PERM_TIMEOUT 裁决, 超时判 deny
  ⑥ 无回调 (真无人值守) 语义不变: 沙盒放行 / 本地危险拒绝
"""
import asyncio
import os
import time

import pytest

import core.services.clarification_service as cs_module
from core.multi_agent_v2.tools import permission_gate
from core.multi_agent_v2.tools.permission_gate import (
    _bounded_permission_wait,
    _perm_fast_wait,
    check_tool_permission,
)
from core.services.clarification_service import get_clarification_service


@pytest.fixture(autouse=True)
def _restore_perm_state(monkeypatch):
    """每个用例前后恢复权限回调 / 相关 env / 超时常量 / 档位, 不污染并行测试。"""
    cs = get_clarification_service()
    old_cb = getattr(cs, "_permission_ask_callback", None)
    old_tty = getattr(cs, "_permission_ask_requires_tty", True)
    old_timeout = cs_module.PERM_TIMEOUT
    old_fast = os.environ.get(permission_gate._PERM_FAST_WAIT_ENV)
    from core.services import confirm_tier
    old_tier = confirm_tier.get_tier()
    try:
        confirm_tier.set_tier(0)  # T0 严格: 不自动放行, 强制走询问/unaskable 分支
        yield
    finally:
        cs.set_permission_ask_callback(old_cb, requires_tty=old_tty)
        cs_module.PERM_TIMEOUT = old_timeout
        confirm_tier.set_tier(old_tier)
        if old_fast is None:
            monkeypatch.delenv(permission_gate._PERM_FAST_WAIT_ENV, raising=False)
        else:
            monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, old_fast)


def _hang_cb_factory(seconds=5.0):
    async def _hang(question):
        await asyncio.sleep(seconds)
        return "allow"
    return _hang


class TestFastWaitSwitch:
    """① 数值解析与回滚开关。"""

    def test_default_is_positive(self, monkeypatch):
        monkeypatch.delenv(permission_gate._PERM_FAST_WAIT_ENV, raising=False)
        assert _perm_fast_wait() == 10.0

    @pytest.mark.parametrize("raw,expected", [
        ("2.5", 2.5), ("1", 1.0), ("0", None), ("-3", None), ("bad", None),
    ])
    def test_parse(self, monkeypatch, raw, expected):
        monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, raw)
        assert _perm_fast_wait() == expected

    def test_no_callback_means_no_wrap_needed(self, monkeypatch):
        """无回调时包装器原样 yield, 不改动 svc (ask_permission 立刻回 None)。"""
        monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, "0.2")
        cs = get_clarification_service()
        cs.set_permission_ask_callback(None)
        with _bounded_permission_wait():
            assert cs._permission_ask_callback is None

    def test_wrapper_restores_callback(self, monkeypatch):
        """退出上下文严格还原原回调, 不泄漏包装 (全局锁内调用)。"""
        monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, "0.2")
        cs = get_clarification_service()
        orig = _hang_cb_factory()
        cs.set_permission_ask_callback(orig, requires_tty=False)
        with _bounded_permission_wait():
            assert cs._permission_ask_callback is not orig
        assert cs._permission_ask_callback is orig


class TestUnattendedFastFallback:
    """②③ 短超时快速返回; 安全边界 (危险宿主命令仍拒) 保持。"""

    async def test_safe_sandbox_op_not_blocked_60s(self, monkeypatch):
        """挂死回调 + 沙盒普通命令: 短超时后放行, 总耗时远小于 60s。"""
        monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, "0.3")
        cs_module.PERM_TIMEOUT = 60.0  # 仍是 60s; 靠包装器提前回退
        cs = get_clarification_service()
        cs.set_permission_ask_callback(_hang_cb_factory(5.0), requires_tty=False)

        t0 = time.monotonic()
        out = await check_tool_permission(
            "execute_shell", {"command": "node /tmp/engine_test.mjs"}, ctx=None
        )
        elapsed = time.monotonic() - t0

        assert out.allowed is True, "沙盒普通命令无人应答应跳过权限动作继续"
        assert elapsed < 2.0, f"不应干等 60s, 实际 {elapsed:.2f}s"

    async def test_dangerous_host_command_still_denied(self, monkeypatch):
        """mode=local 破坏性命令 (够到宿主且危险): 短超时后仍拒绝, 零副作用。"""
        monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, "0.3")
        cs_module.PERM_TIMEOUT = 60.0
        cs = get_clarification_service()
        # requires_tty=False → can_ask_human()=True → 越过早期 local 拒绝分支,
        # 真正走到 unaskable_policy 之门 (才能证明安全边界在本门仍生效)。
        cs.set_permission_ask_callback(_hang_cb_factory(5.0), requires_tty=False)

        t0 = time.monotonic()
        out = await check_tool_permission(
            "execute_shell",
            {"command": "rm -rf /etc/some_dir", "mode": "local"},
            ctx=None,
        )
        elapsed = time.monotonic() - t0

        assert out.allowed is False, "够到宿主且危险的命令必须仍被拒绝"
        assert elapsed < 2.0, f"危险命令也不应干等 60s, 实际 {elapsed:.2f}s"

    async def test_priv_command_still_denied(self, monkeypatch):
        """提权命令 (sudo) 挂死回调: unaskable_policy='deny' 硬编码, 仍拒绝。"""
        monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, "0.3")
        cs_module.PERM_TIMEOUT = 60.0
        cs = get_clarification_service()
        cs.set_permission_ask_callback(_hang_cb_factory(5.0), requires_tty=False)

        out = await check_tool_permission(
            "execute_shell", {"command": "sudo ls /etc"}, ctx=None
        )
        assert out.allowed is False, "提权命令无人应答必须拒绝, 绝不静默 sudo"


class TestRollbackAndNoCallback:
    """⑤⑥ 回滚语义 + 真无人值守语义不变。"""

    async def test_switch_off_uses_perm_timeout(self, monkeypatch):
        """XIAOLEI_PERM_FAST_WAIT=0 → 包装器不介入, 仍由 PERM_TIMEOUT 判超时拒绝。"""
        monkeypatch.setenv(permission_gate._PERM_FAST_WAIT_ENV, "0")
        cs_module.PERM_TIMEOUT = 0.3  # 缩短真实超时, 加速用例
        cs = get_clarification_service()
        cs.set_permission_ask_callback(_hang_cb_factory(5.0), requires_tty=False)

        t0 = time.monotonic()
        out = await check_tool_permission(
            "execute_shell", {"command": "rm -rf /etc/x", "mode": "local"}, ctx=None
        )
        elapsed = time.monotonic() - t0

        assert out.allowed is False, "回滚后: 超时仍判 deny (旧行为)"
        assert elapsed < 2.0, f"PERM_TIMEOUT 注入 0.3s 应快速返回, 实际 {elapsed:.2f}s"

    async def test_no_callback_safe_allowed_dangerous_local_denied(self, monkeypatch):
        """真无人值守 (无回调): 沙盒放行 / 本地危险拒绝, 语义不变。"""
        monkeypatch.delenv(permission_gate._PERM_FAST_WAIT_ENV, raising=False)
        cs = get_clarification_service()
        cs.set_permission_ask_callback(None)
        safe = await check_tool_permission(
            "execute_shell", {"command": "ls /repo"}, ctx=None
        )
        assert safe.allowed is True
        danger = await check_tool_permission(
            "execute_shell", {"command": "rm -rf /etc/x", "mode": "local"}, ctx=None
        )
        assert danger.allowed is False
