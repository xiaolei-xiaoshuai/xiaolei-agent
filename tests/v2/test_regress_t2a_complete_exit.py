"""回归守卫 (T2-a): update_goal(complete) 后步骤循环应立即收尾, 不多跑一轮 LLM。

根因 (2026-09-17 天气任务实测): LLM 调 update_goal(action=complete) 置了
ctx._agent_declared_complete, 但步骤循环 (react_core while steps<15) 不检查该标志,
继续跑下一个 step 又调一次 LLM -> 实测 complete 之后还多执行了一轮 fetch_url,
直到步骤耗尽才到轮末完成门裁决。

修复位置: core/multi_agent_v2/agents/react_core.py 步骤循环内 —
工具执行 + TaskProgress.update() 之后, 检测 _agent_declared_complete
(或 blocked streak>=3) 立即 break 跳出步骤循环, 交给轮末完成门。

守卫目标: LLM 第一轮发 update_goal(complete) + 第二轮发 fetch_url 时,
fetch_url 绝不应被执行 (修复前它会跑, 修复后步骤循环提前 break)。

2026-10-18 陈旧 xfail 清理 (原两用例常年 xfail/XPASS ~ 一个月):
- 旧 first 用例任务文本含词表词 "总结" → 2026-10-16 "产出型零交付完成门" 语义下
  声明 complete **应当被拒收**, 旧断言 (exit_reason ∈ agent_declared_complete…) 已
  不合契约。迁移为产出型零交付绿钉: fetch_url==0 (T2-a break 的可观测效果) +
  missing_deliverable 终态 (完成门拒收, 不假完成)。
- 旧 second 用例底层 mock 交互问题早已消失 (实跑 XPASS 实锤) → 直接摘 xfail marker。
"""
import pytest
import os

from unittest.mock import AsyncMock, MagicMock, patch

from core.engine.llm_backend import LLMResponse, _StreamReply
from core.multi_agent_v2.agents.react_core import run_react


def _make_router(replies):
    """mock LLM: chat_stream_compat 顺序消费 replies (主循环实际调用路径)"""
    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    it = iter(replies)

    async def _stream_compat(messages, **kwargs):
        text = next(it, "done")
        reply = _StreamReply(text)
        reply.truncated = False
        return reply
    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    async def _chat(messages, **kw):
        return LLMResponse(content=next(it, "done"), tool_calls=None)
    router.chat = AsyncMock(side_effect=_chat)
    router.chat_structured = AsyncMock(side_effect=lambda m, **kw: LLMResponse(content=next(it, "done"), truncated=False))
    router.chat_structured_stream = AsyncMock()
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
    return router


@pytest.fixture(autouse=True)
def _mock_all():
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.tools.tool_registry as tr
    import core.multi_agent_v2.agents.react_core as _rc

    # 工具表: update_goal 用真实 handler (置 _agent_declared_complete),
    # fetch_url 用 spy (断言是否被调用), 其余最小集。
    calls = {"fetch_url": 0, "update_goal": 0}

    async def _fetch_spy(args, ctx=None):
        calls["fetch_url"] += 1
        return {"result": {"content": [{"text": "weather data"}]}}

    router = _make_router([
        # round1 step1: LLM 声明完成 (真实 update_goal handler 会置 _agent_declared_complete)
        '{"type":"function","function":{"name":"update_goal","arguments":{"action":"complete","reason":"任务已完成"}}}',
        # round1 step2 (修复前会到这里): LLM 多发一个 fetch_url
        '{"type":"function","function":{"name":"fetch_url","arguments":{"url":"https://wttr.in/Beijing"}}}',
        "done",
    ])

    reg = MagicMock()
    real_update_goal = tr._handle_update_goal

    async def _uf(args, ctx=None):
        calls["update_goal"] += 1
        return await real_update_goal(args, ctx=ctx)

    handlers = {
        "update_goal": _uf,
        "fetch_url": _fetch_spy,
        "read_file": AsyncMock(return_value={"result": {"content": [{"text": "ok"}]}}),
        "write_file": AsyncMock(return_value={"result": {"content": [{"text": "ok"}]}}),
    }

    def _get_handler(name):
        return handlers.get(name)

    reg.get_handler = _get_handler
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=[
        MagicMock(name=n, tool_name=n, server="__builtin__",
                  description=n, parameters={"type": "object"}, handler=h, id=n, n=n)
        for n, h in handlers.items()
    ])

    # tool_defs 用真实工具名 (合法名过滤); 直接给最小 ToolDefinition-like dict 列表
    class _TD:
        def __init__(s, n):
            s.name = n
            s.tool_name = n
            s.server = "__builtin__"
            s.description = n
            s.parameters = {"type": "object"}
            s.handler = handlers[n]
    reg.get_tools_for_task = AsyncMock(return_value=[_TD(n) for n in handlers])

    # 不 mock on_start — 让它真跑, 但把 reg._tools 替换成 mock 工具表,
    # 这样 ctx._tool_cache 会被设为 4 个 mock 工具, 工具链正常打通。
    reg._tools = {n: _TD(n) for n in handlers}
    reg.discover_all = AsyncMock()  # no-op, 避免真 MCP 发现

    lb_patches = patch("core.engine.llm_backend.get_llm_router", return_value=router)
    tr_patches = patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=reg)
    env_patches = patch.dict(os.environ, {"XIAOLEI_SPEC_CRITERIA_LLM": "off"})
    lb_patches.start(); tr_patches.start(); env_patches.start()

    import core.multi_agent_v2.tools.tool_registry as _tr_mod
    _tr_mod.get_tool_registry = lambda *a, **k: reg

    yield {"calls": calls, "router": router}

    for p in (lb_patches, tr_patches, env_patches):
        p.stop()


@pytest.mark.asyncio
async def test_production_complete_without_deliverable_blocks_and_stops(_mock_all):
    """T2-a 核心断言 (2026-10-18 迁移第一半): 产出型任务零交付声明 complete →
    同一轮内不得再执行任何工具 (fetch_url == 0), 且**不得假完成** —
    以 missing_deliverable 收尾 (完成门拒收路线, 非 agent_declared_complete)。

    迁移理由: 原任务 "搜索并总结天气" 含词表词 "总结" 且无交付物, 在 2026-10-16
    "产出型零交付完成门" 语义下应当**拒收**; 旧断言期望 exit_reason∈
    (agent_declared_complete, complete_rejected_twice) 已不合新契约 →
    改为断言拒收终态。step 循环内的 `_agent_declared_complete` → break
    (T2-a 修复点) 是本用例 fetch_url==0 的前提: 去掉 break 后第 2 步
    fetch_url 会先跑掉, 断言即红。
    """
    calls = _mock_all["calls"]
    result = await run_react("搜索并总结天气并生成报告文件", use_plan=False)

    assert calls["update_goal"] == 1, f"update_goal 应执行 1 次, 实际 {calls['update_goal']}"
    assert calls["fetch_url"] == 0, (
        f"complete 声明后同轮 fetch_url 不应再执行 (T2-a 多跑一轮 bug), 实际执行 {calls['fetch_url']} 次"
    )
    assert result.get("exit_reason") == "missing_deliverable", (
        f"零交付的产出型任务必须以 missing_deliverable 收尾, 实际 {result.get('exit_reason')}"
    )


@pytest.mark.asyncio
async def test_non_complete_still_runs_tools(_mock_all):
    """反向确认: 没声明 complete 时工具照跑 (不误伤正常流程)。"""
    # 重新装一个 router: 先 fetch_url 后 complete
    import core.engine.llm_backend as _lb
    r2 = _make_router([
        '{"type":"function","function":{"name":"fetch_url","arguments":{"url":"https://wttr.in/Beijing"}}}',
        '{"type":"function","function":{"name":"update_goal","arguments":{"action":"complete","reason":"完成"}}}',
        "done",
    ])
    with patch("core.engine.llm_backend.get_llm_router", return_value=r2):
        result = await run_react("搜索天气", use_plan=False)
    # fetch_url 先跑 (还没声明完成), 应当被执行过
    assert _mock_all["calls"]["fetch_url"] >= 1, "未声明完成前工具应正常执行"
