"""回归: 完成门极性 — _postcondition_gate 返回 True = 继续循环, 拒收必须续轮消费纠正指令。

根因 (2026-10-06, commit 35b09774 重构合并完成门): react_core.py:2473-2478 把 gate
返回的 (should_continue, reason) 当成 (should_exit, reason) 处理 — `if _should_exit: break`。
重试类拒收 (data_reference_missing / plan_postcondition_unmet / plan_incomplete /
interim_statement_rejected) 在 gate 内注入 ctx.forced_instructions 并清 final_answer,
docstring (:735) 与 _data_reference_gate (:679) 都明写"调用方必须继续循环", 但 break 让
纠正指令永远进不了下一轮 on_llm_invoke → 拒收即会话死亡, 只能人工 -c 续接。
与另一调用点 :2725 (`if _check_postcondition_exit_guard(ctx): continue`) 极性直接矛盾。
终态类拒收 (stall_guard_blocked / zero_deliverable_blocked) 自带 ctx.interrupted=True。

修复位置: core/multi_agent_v2/agents/react_core.py:2473-2478
  (gate 返回 True 且 ctx.interrupted → 终态收尾 break; 否则 → continue 续轮)

场景 (mock-LLM 全链路, 对齐 tests/v2/test_e2e_github_dataflow 的 GitHub 事故场景):
  抓数据 → 写零引用泛化报告 → update_goal(complete) → 数据 grounding 门拒收
  → 【修复后】续轮看到"完成门拒收"纠正指令 → 改写引用实抓条目的报告 → 再次
  complete → 放行 → completed_with_answer。
修复前: 拒收即 break → GOOD 报告永不落盘, success=False → 本测试红。
"""
import json
import os

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

GITHUB_URL = "https://api.github.com/search/repositories?q=ai+agent&per_page=30"
TASK = "去 GitHub 找流行的 AI agent 框架，生成 Markdown 报告"
REPORT_PATH = "reports/github_agent_report.md"

_REPO_NAMES = [f"org{i}/agent-framework-{i}" for i in range(5)]


def _github_payload() -> dict:
    items = []
    for i, name in enumerate(_REPO_NAMES):
        items.append({
            "id": 100000 + i,
            "name": name.split("/")[1],
            "full_name": name,
            "html_url": f"https://github.com/{name}",
            "description": "Awesome AI agent framework for building autonomous workflows.",
            "stargazers_count": 1000 + i * 137,
            "language": "TypeScript" if i % 2 else "Python",
            "topics": ["ai", "agent", "llm", "framework"],
        })
    return {"total_count": 128, "incomplete_results": False, "items": items}


RAW_DUMP = json.dumps(_github_payload(), ensure_ascii=False)

GENERIC_REPORT = "## AI Agent 框架报告\n\n经过调研，AI 领域有许多优秀的框架，建议结合场景评估后选型。"
GOOD_REPORT = (
    "## AI Agent 框架报告\n\n"
    f"1. {_REPO_NAMES[0]}（stars 1000, Python）— 自主工作流编排\n"
    f"2. {_REPO_NAMES[1]}（stars 1137, TypeScript）— 工具调用 + 沙盒执行\n"
    f"3. {_REPO_NAMES[2]}（stars 1274, Python）\n"
    "\n选型建议：优先看 stars 与社区活跃度。"
)


def _tc(name: str, arguments: dict) -> str:
    return json.dumps({"type": "function", "function": {"name": name, "arguments": arguments}})


@pytest.fixture
def fake_github_http(monkeypatch):
    """fetch_url 底层 HTTP 换成 GitHub 仿真响应（不触真实网络）"""
    import core.multi_agent_v2.tools.tool_registry as tr

    async def fake_http_get(url: str, timeout: float = 10) -> str:
        assert "github.com" in url, f"unexpected url: {url}"
        return RAW_DUMP

    monkeypatch.setattr(tr, "_http_get", fake_http_get)
    return fake_http_get


@pytest.fixture
def scenario(fake_github_http):
    """Mock-LLM 全链路: 真实 fetch_url handler + 真实 update_goal + 记录型 write_file。

    结构对齐 tests/v2/test_e2e_github_dataflow.TestGithubScenarioLoop.scenario。
    """
    from core.multi_agent_v2.tools.tool_registry import (
        ToolRegistry, ToolDefinition, _handle_fetch_url, _handle_update_goal,
    )
    from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware

    writes = []

    async def fake_write(args):
        writes.append(str(args.get("content", "")))
        return {"ok": True, "data": f"written {args.get('path')}"}

    async def fake_read(args):
        return {"ok": True, "data": writes[-1] if writes else "(空文件)"}

    reg = ToolRegistry()
    defs = [
        ("fetch_url", _handle_fetch_url,
         {"type": "object", "properties": {"url": {"type": "string"},
                                            "fields": {"type": "string"},
                                            "per_page": {"type": "integer"}},
          "required": ["url"]}),
        ("update_goal", _handle_update_goal,
         {"type": "object", "properties": {"action": {"type": "string"},
                                            "reason": {"type": "string"}},
          "required": ["action"]}),
        ("write_file", fake_write,
         {"type": "object", "properties": {"path": {"type": "string"},
                                            "content": {"type": "string"}},
          "required": ["path", "content"]}),
        ("read_file", fake_read,
         {"type": "object", "properties": {"path": {"type": "string"}},
          "required": ["path"]}),
    ]
    for name, handler, params in defs:
        reg._tools[name] = ToolDefinition(
            name=name, tool_name=name, server="__builtin__",
            description=f"tool {name}", parameters=params, handler=handler,
        )
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

    cap_store = {}  # cap_key → 该会话全部 LLM 消息（可断"模型看到了什么"）

    def make_router(replies, cap_key="main"):
        from core.engine.llm_backend import LLMResponse, _StreamReply
        import core.engine.llm_backend as _lb
        cap = cap_store.setdefault(cap_key, [])
        router = MagicMock()
        router.is_available.return_value = True
        router.model = "mock"
        it = iter(replies)

        def _n():
            try:
                return next(it)
            except StopIteration:
                return "任务已完成，这是最终答案。"

        def _cap(messages):
            cap.extend(str(m.get("content", "")) for m in messages if m.get("content"))

        async def _chat_stream(messages, **kwargs):
            _cap(messages)
            return LLMResponse(content=_n(), tool_calls=None)
        router.chat_structured_stream = AsyncMock(side_effect=_chat_stream)

        async def _chat(messages, **kwargs):
            _cap(messages)
            return _n()
        router.chat = AsyncMock(side_effect=_chat)

        async def _compat(messages, **kwargs):
            _cap(messages)
            reply = _StreamReply(_n())
            reply.truncated = False
            return reply
        router.chat_stream_compat = AsyncMock(side_effect=_compat)

        async def _chat_structured(messages, **kwargs):
            _cap(messages)
            return LLMResponse(content=_n(), truncated=False)
        router.chat_structured = AsyncMock(side_effect=_chat_structured)
        router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
        _lb.get_llm_router.return_value = router
        return router

    def seen(cap_key="main"):
        return "\n".join(cap_store.get(cap_key, []))

    patches = [
        patch("core.engine.llm_backend.get_llm_router"),
        patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=reg),
        patch.object(ReActCoreMiddleware, "on_start", new=AsyncMock()),
        patch.dict(os.environ, {"XIAOLEI_SPEC_CRITERIA_LLM": "off"}),
    ]
    for p in patches:
        p.start()
    import core.engine.llm_backend as _lb
    _lb.get_llm_router.return_value = make_router([], cap_key="init")
    ReActCoreMiddleware.on_start.side_effect = (
        lambda ctx: setattr(ctx, "_tool_cache", list(reg._tools.values())) or None
    )
    yield {"writes": writes, "make_router": make_router, "seen": seen}
    for p in patches:
        p.stop()


def _reply_script():
    """倔强一轮: 抓数据 → 写泛化报告 → 声明完成 (被数据门拒收)
    → 修复后续轮: 改写引用报告 → 再声明完成 → 最终文本收尾"""
    return [
        _tc("fetch_url", {"url": GITHUB_URL}),
        _tc("write_file", {"path": REPORT_PATH, "content": GENERIC_REPORT}),
        _tc("update_goal", {"action": "complete", "reason": "报告已生成"}),
        # ── 以上 3 条在第 1 轮内消费 (update_goal 触发步骤循环 break → 轮末 gate 拒收) ──
        _tc("write_file", {"path": REPORT_PATH, "content": GOOD_REPORT}),
        _tc("update_goal", {"action": "complete", "reason": "报告已引用实抓数据"}),
        "✅ 报告已完成并保存：reports/github_agent_report.md，覆盖 "
        "org0/agent-framework-0 等 3 个框架，含 stars 与语言信息。",
    ]


@pytest.mark.asyncio
async def test_gate_rejection_continues_loop_and_consumes_correction(scenario):
    """拒收后必须续轮: 纠正指令进 LLM 输入 → 模型改写 → 第二次 complete 放行。

    修复前 (react_core.py:2473 break): 第 1 轮末 gate 拒收直接退出 —
    GOOD 报告永不落盘、"完成门拒收"指令从未进 LLM 输入、success=False → 红。
    修复后 (continue): 第 2 轮 on_llm_invoke 注入 <forced_instructions>,
    脚本第 4/5/6 条被消费 → 收尾 completed_with_answer → 绿。
    """
    from core.multi_agent_v2.agents.react_core import run_react

    scenario["make_router"](_reply_script(), "s1")
    result = await run_react(TASK, max_rounds=6, use_plan=False)

    # 1) 核心极性断言: 拒收注入的纠正指令真的进了后续某轮 LLM 输入
    assert "完成门拒收" in scenario["seen"]("s1"), (
        "gate 拒收注入的 forced_instructions 未被任何后续 LLM 调用消费 — "
        "调用点极性反转 (break 而非 continue)"
    )
    # 2) 续轮让模型有机会改写: 引用实抓条目的报告必须落盘
    assert GOOD_REPORT in scenario["writes"], (
        f"续轮未发生, 只写了泛化报告: {len(scenario['writes'])} 次写入"
    )
    # 3) 第二次 complete 过数据 grounding 门 → 正常完成类收尾
    assert result["success"] is True, f"exit_reason={result['exit_reason']}"
    assert result["exit_reason"] in (
        "completed_with_answer", "deliverable_complete", "agent_declared_complete",
    ), f"意外收尾: {result['exit_reason']}"
