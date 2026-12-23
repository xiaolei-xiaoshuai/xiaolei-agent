"""回归: 死代码删除 (决策点 E) — 2026-10-08.

守卫两处删除 + 存活面:
  1) recovery.RecoveryManager.execute_with_recovery 已删, 但
     create_recovery_plan / get_recovery_manager 仍存活可用;
  2) llm_backend 的 MultiLLMRouter / RoutingStrategy / LLMProvider /
     get_multi_router 已删, LLMRouter 门面与其核心方法完好。

红→绿: 修复前 hasattr 断言失败 (符号仍存在)。
"""

from core.multi_agent_v2.tools import recovery


def test_execute_with_recovery_removed():
    assert not hasattr(recovery.RecoveryManager, "execute_with_recovery")  # 修复前存在 → RED
    assert not hasattr(recovery, "execute_with_recovery")  # 模块级也不得回流


def test_recovery_public_api_survives():
    assert callable(recovery.get_recovery_manager)
    mgr = recovery.get_recovery_manager()
    assert isinstance(mgr, recovery.RecoveryManager)
    assert callable(mgr.create_recovery_plan)


def test_router_stack_removed():
    import core.engine.llm_backend as lb

    assert not hasattr(lb, "MultiLLMRouter")   # 修复前存在 → RED
    assert not hasattr(lb, "RoutingStrategy")  # 修复前存在 → RED
    assert not hasattr(lb, "LLMProvider")      # 修复前存在 → RED
    assert not hasattr(lb, "get_multi_router")  # multi_router 引用必须归零


def test_llm_router_facade_survives():
    import core.engine.llm_backend as lb

    for name in (
        "chat", "chat_stream_compat", "chat_structured", "simple_chat",
        "chat_structured_stream", "is_available", "get_model", "get_token_stats",
    ):
        assert callable(getattr(lb.LLMRouter, name)), name
    assert callable(lb.get_llm_router)
    assert callable(lb.get_llm_backend)
    # __init__ 的 multi_router 接线删除后仍可构造
    router = lb.LLMRouter()
    assert router.backend is not None


def test_sibling_modules_import_clean():
    import core.multi_agent_v2.agents.tool_executor as tool_executor
    import core.multi_agent_v2.agents.tool_evaluator as tool_evaluator

    assert callable(tool_executor.execute_tool_call)
    assert callable(tool_evaluator.get_error_suggestion)
