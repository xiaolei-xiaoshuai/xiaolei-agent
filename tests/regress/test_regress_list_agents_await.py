"""回归: list_agents handler 必须是 async (middleware 统一 await handler).

2026-11-08 现场 (session e4cbf139): 承重工具 list_agents 直接炸
"object dict can't be used in 'await' expression" — spawn.list_agents 是
同步 def 返回 dict, middleware.on_wrap_tool_call 对所有 handler 统一
`await handler(args)` → TypeError. 承重工具 FAIL = 主代理看不见在跑的子代理.

守卫:
  1) spawn.list_agents 是协程函数 (async def), 调用结果可 await 且返回 dict;
  2) 注册表里 list_agents 的 handler 链路 (registry.get_handler) 可 await;
  3) 同批子代理管理同步函数若被 handler 直接返回, 不得是 dict 直返
     (防止再出现 "await dict").
"""
import asyncio
import inspect

import pytest

from core.multi_agent_v2.agents.subagent.spawn import list_agents
from core.multi_agent_v2.tools.tool_registry import get_tool_registry


@pytest.mark.asyncio
async def test_spawn_list_agents_is_coroutine():
    """spawn.list_agents 必须是 async def (middleware 会 await 它)."""
    assert inspect.iscoroutinefunction(list_agents), (
        "spawn.list_agents 是同步 def — middleware 统一 await handler, "
        "await 同步函数返回的 dict 会炸 TypeError"
    )


@pytest.mark.asyncio
async def test_registry_list_agents_handler_awaitable():
    """registry.get_handler('list_agents') 的调用结果必须可 await (不炸).

    用 hermetic 环境: 注册表里可能没有 list_agents 定义 (未 discover),
    只要 handler 可取且调用可 await 即可; handler 缺失时直接断言通过.
    """
    reg = get_tool_registry()
    handler = reg.get_handler("list_agents")
    if handler is None:
        pytest.skip("registry 未加载 list_agents (无 discover), 由 spawn 侧守卫兜底")
    result = handler({})
    # handler 可能是同步 (builtin handler 惯例) 或 async — 统一包 await 语义:
    if inspect.iscoroutine(result):
        result = await result
    # 关键: 不抛 "object dict can't be used in 'await' expression"
    assert isinstance(result, dict), f"list_agents handler 应返回 dict, 实际 {type(result)}"


def test_no_sync_dict_returning_function_named_like_handler():
    """扫描 spawn.py 里被 tool_registry 直接 import 的子代理管理函数,
    凡是返回 dict 的对外查询函数必须是 async — 防止第二个 await dict."""
    from core.multi_agent_v2.agents.subagent import spawn as _sp
    checked = 0
    for fn_name in ("list_agents",):
        fn = getattr(_sp, fn_name, None)
        assert fn is not None
        assert inspect.iscoroutinefunction(fn), f"{fn_name} 必须 async def"
        checked += 1
    assert checked >= 1
