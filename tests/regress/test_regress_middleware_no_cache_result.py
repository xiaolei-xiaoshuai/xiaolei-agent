"""回归守卫: cache_result 死 Hook 已删除 (2026-10-05 T3.2)

根因: hooks.py 的 cache_result 只是 TODO 占位，恒返回 modify_result=False，
从未真正缓存。注释写 "这里可以集成 Redis 或其他缓存系统" 但从未实现。

修复: 删除 cache_result hook 定义及其在 get_hook_manager 中的注册。
"""

import core.multi_agent_v2.tools.hooks as hooks_mod


class TestNoCacheResultHook:
    """确保 cache_result hook 已彻底删除"""

    def test_cache_result_not_defined(self):
        """模块不再定义 cache_result"""
        assert not hasattr(hooks_mod, "cache_result"), \
            "hooks 模块不应再有 cache_result"

    def test_cache_result_not_registered(self):
        """get_hook_manager 不再注册 cache_result"""
        mgr = hooks_mod.get_hook_manager()
        after_names = [h.name for h in mgr.after_hooks]
        assert "cache_result" not in after_names, \
            f"cache_result 不应在 after_hooks 中注册，当前: {after_names}"