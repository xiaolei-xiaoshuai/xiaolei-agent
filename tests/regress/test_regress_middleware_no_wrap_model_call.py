"""回归守卫: on_wrap_model_call 死钩子已删除 (2026-10-05 T3.1)

根因: middleware.py 定义了 on_wrap_model_call 但 react_core.py 直接调 router.chat_structured，
从未接入洋葱式 LLM 调用。注释明写 "TODO 修复 #017: 接入洋葱式 LLM 调用" 多年未动。

修复: 删除 BaseMiddleware.on_wrap_model_call + MiddlewareChain.on_wrap_model_call 及相关 docstring。
"""

import core.multi_agent_v2.agents.middleware as mw


class TestNoWrapModelCall:
    """确保 on_wrap_model_call 不再存在于基类和链中"""

    def test_base_middleware_no_wrap_model_call(self):
        """BaseMiddleware 不再有 on_wrap_model_call 方法"""
        assert not hasattr(mw.BaseMiddleware, "on_wrap_model_call"), \
            "BaseMiddleware.on_wrap_model_call 应已删除"

    def test_middleware_chain_no_wrap_model_call(self):
        """MiddlewareChain 不再有 on_wrap_model_call 方法"""
        assert not hasattr(mw.MiddlewareChain, "on_wrap_model_call"), \
            "MiddlewareChain.on_wrap_model_call 应已删除"

    def test_docstring_not_mention_wrap_model_call(self):
        """模块 docstring 不再列出 on_wrap_model_call"""
        assert "on_wrap_model_call" not in mw.__doc__, \
            "模块 docstring 不应再提及 on_wrap_model_call"