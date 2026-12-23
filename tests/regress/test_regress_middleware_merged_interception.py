"""回归守卫: PermissionMiddleware + HookMiddleware 合并为 ToolInterceptionMiddleware (2026-10-05 T3.5)

根因: 两个中间件都用 on_wrap_tool_call（洋葱模式），构成两层洋葱，
增加调用栈深度且职责可合并。

修复: 合并为单一 ToolInterceptionMiddleware，HOOKS=("on_wrap_tool_call","on_tool_end")，
内部依次：权限检查 → ShellGuard 扫描 → BeforeTool Hook；工具后：AfterTool/OnError Hook。
"""

import core.multi_agent_v2.agents.middlewares as mw_mod
import core.multi_agent_v2.agents.react_core as rc


class TestMergedToolInterception:
    """确保合并后的中间件正确替换原两个"""

    def test_permission_and_hook_no_longer_in_chain(self):
        """原 PermissionMiddleware + HookMiddleware 不再出现在默认链"""
        c = rc.build_default_chain()
        names = [type(m).__name__ for m in c._middlewares]
        assert "PermissionMiddleware" not in names, \
            f"PermissionMiddleware 应已合并，不应在链中: {names}"
        assert "HookMiddleware" not in names, \
            f"HookMiddleware 应已合并，不应在链中: {names}"

    def test_tool_interception_in_chain(self):
        """ToolInterceptionMiddleware 在链中"""
        c = rc.build_default_chain()
        names = [type(m).__name__ for m in c._middlewares]
        assert "ToolInterceptionMiddleware" in names, \
            f"ToolInterceptionMiddleware 应在链中: {names}"

    def test_tool_interception_has_both_hooks(self):
        """合并中间件同时有 on_wrap_tool_call 和 on_tool_end"""
        mw = mw_mod.ToolInterceptionMiddleware()
        assert hasattr(mw, "on_wrap_tool_call"), "应有 on_wrap_tool_call"
        assert hasattr(mw, "on_tool_end"), "应有 on_tool_end"

    def test_tool_interception_has_shell_guard_and_hook_manager(self):
        """合并中间件同时持有 ShellGuard 和 HookManager"""
        mw = mw_mod.ToolInterceptionMiddleware()
        assert hasattr(mw, "shell_guard"), "应有 shell_guard (来自 Permission)"
        assert hasattr(mw, "hook_manager"), "应有 hook_manager (来自 Hook)"
        assert hasattr(mw, "permission_service"), "应有 permission_service"