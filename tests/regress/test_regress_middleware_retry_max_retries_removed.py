"""回归守卫: retry_on_timeout 不再声明不生效的 max_retries (2026-10-05 T3.3)

根因: retry_on_timeout 返回 HookResult(retry=True, max_retries=2)，
但 HookMiddleware.on_tool_end 只检查 retry 布尔值，完全忽略 max_retries，
导致"声明了但不生效"的坑。

修复: retry_on_timeout 仅返回 HookResult(retry=True)，移除 max_retries 参数。
HookResult.max_retries 字段保留供未来扩展。
"""

import core.multi_agent_v2.tools.hooks as hooks_mod
import re


class TestRetryOnTimeoutNoMaxRetries:
    """确保 retry_on_timeout 不再声明未用的 max_retries"""

    def test_retry_on_timeout_returns_no_max_retries(self):
        """retry_on_timeout 返回的 HookResult 不含 max_retries"""
        # 验证 get_hook_manager 注册的 error hook 含 retry_on_timeout
        mgr = hooks_mod.get_hook_manager()
        error_names = [h.name for h in mgr.error_hooks]
        assert "retry_on_timeout" in error_names, "retry_on_timeout 应在 error_hooks 中"

        # 验证 retry_on_timeout 函数源码（非 docstring）不含 max_retries=2
        src = open(hooks_mod.__file__, encoding="utf-8").read()
        # 找到实际的 retry_on_timeout 函数实现（跳过 docstring 里的示例）
        # 实际实现在 @on_error 装饰器之后，格式为：
        # @on_error("retry_on_timeout", "*")
        # async def retry_on_timeout(...):
        #     if ...:
        #         return HookResult(retry=True)
        matches = re.findall(r'@on_error\("retry_on_timeout".*?async def retry_on_timeout\(.*?return HookResult\([^)]*\)', src, re.S)
        assert len(matches) >= 1, "应找到 retry_on_timeout 实现"
        # 取最后一个匹配（实际实现，非 docstring 示例）
        func_impl = matches[-1]
        assert 'return HookResult(retry=True' in func_impl, \
            "retry_on_timeout 应返回 HookResult(retry=True)"
        assert 'max_retries' not in func_impl, \
            f"retry_on_timeout 实现不应含 max_retries，实际: {func_impl}"