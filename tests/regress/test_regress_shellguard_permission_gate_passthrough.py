"""
回归测试：ShellGuard 高危风险不再直接拦截，而交给 check_tool_permission() 决定
（对应 2026-12-19 P0：shell_guard 对 compile( 的匹配规则调整 + 权限闸穿透）

根因：
  middlewares.py ToolInterceptionMiddleware.on_wrap_tool_call 中，ShellGuard.scan()
  发现 high 风险时直接返回「安全扫描失败：检测到高危操作」，在 check_tool_permission()
  → request_permission() → CLI 弹窗**之前**就已 return，导致用户失去 allow/deny 机会。
  _execute_shell_body() (tool_registry.py) 有同款直接拦截。

修法：
  ShellGuard 只做风险探测 + 日志 + ctx.warnings，不再直接拦截 high 风险；
  high 风险命令落到 check_tool_permission()，由 classify_shell_command 分级：
    - banned (mkfs/dd/shutdown 等) → 硬拒，不弹窗
    - safe (grep/ls 等) → 直接放行（如 grep -n "compile("）
    - ask → 弹窗，由用户决定 allow/deny
  无人值守时由 unaskable_policy 裁决（危险宿主操作 deny，否则 allow）。

守卫：
  1. grep -n "compile(" 被 ShellGuard 放行（safe=True，无 high 风险）
  2. compile(...) 独立出现仍被 ShellGuard 标 high（未放宽真危险）
  3. check_tool_permission 对 grep 命令返回 allowed=True（grep ∈ SAFE_COMMANDS）
  4. check_tool_permission 对 eval(...) 返回 tier="ask"（会弹窗，不被 ShellGuard 直接拦截）
"""

import pytest
from core.multi_agent_v2.tools.shell_guard import ShellGuard
from core.multi_agent_v2.tools.permission_gate import check_tool_permission


class TestShellGuardCompileFalsePositiveFixed:
    """P0: shell_guard 对 compile( 的匹配不再误杀 grep 搜索该文本。"""

    @pytest.mark.parametrize("cmd", [
        'grep -n "compile(" src/',
        "grep -rn 'compile(' src/",
    ])
    def test_grep_compile_not_high_risk(self, cmd):
        """字符串内的 compile( 不应被 ShellGuard 高危拦截。"""
        guard = ShellGuard()
        r = guard.scan(cmd)
        assert r.safe is True, (
            f"grep 搜索 compile( 不应被高危拦截: {cmd!r}, "
            f"risks={[x.description for x in r.risks]}"
        )
        assert not any(x.level == "high" for x in r.risks), (
            f"字符串内 compile( 不应产生 high 风险: {cmd!r}"
        )

    def test_standalone_compile_still_high(self):
        """独立出现的 compile(...) 仍被标 high，未放宽真危险。"""
        guard = ShellGuard()
        r = guard.scan("compile('x','','exec')")
        assert r.safe is False
        assert any(x.level == "high" for x in r.risks)


class TestShellGuardFallsThroughToPermissionGate:
    """ShellGuard high 风险不再直接拦截，交给 check_tool_permission 分级。"""

    @pytest.mark.asyncio
    async def test_grep_compile_allowed_by_permission_gate(self):
        """grep 命令 ∈ SAFE_COMMANDS，check_tool_permission 直接放行（不弹窗）。"""
        gate = await check_tool_permission(
            "execute_shell",
            {"command": 'grep -n "compile(" src/', "mode": "sandbox"},
        )
        assert gate.allowed is True
        assert gate.tier == "safe"

    @pytest.mark.asyncio
    async def test_eval_reaches_ask_not_blocked_by_shellguard(self):
        """eval(...) 是 ShellGuard high 风险，但不应被直接拦截，
        应落到 check_tool_permission 的 ask 分支（会弹窗让用户决定）。

        无人值守时 unaskable_policy 对非危险宿主操作默认 allow，
        所以 allowed=True；关键断言是 tier=="ask"（经过了权限闸分级，
        而不是被 ShellGuard 直接拦截），且 not banned。
        """
        gate = await check_tool_permission(
            "execute_shell",
            {"command": "eval('malicious')", "mode": "sandbox"},
        )
        # ShellGuard 不再直接拦截 → check_tool_permission 负责分级：
        # eval 不在 SAFE_COMMANDS → tier="ask" → 有 TTY 时会弹窗
        assert gate.tier == "ask"
        assert not gate.banned  # 不是 banned（mkfs/dd/shutdown 那类才是 banned）
