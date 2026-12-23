"""回归: write_file observe 合成消息不得以 role=tool 孤儿形式进入 LLM 消息流 (DeepSeek 400)。

根因 (2026-10-06, gate_cli2 取证暴露): react_core.py:1886-1891 在 write_file 交付物
验证通过后向 ctx._conversation_history 追加合成消息 {"role": "tool", "tool_call_id":
f"observe:{path}", "name": "observe"}。但"没有任何前置 assistant 消息的 tool_calls
包含 observe:{path} 这个 id" — DeepSeek 校验规则"tool 消息必须是对某条带 tool_calls
的 assistant 消息的响应"不成立 → 400 连发 → 兜底 mock 接管 → 后续 update_goal 永远
没机会被调用。

流式路径 (llm_backend:1347 seen-id 累积清理) 会自动删掉它，但工具循环内的 _chat_impl
(:871 按"第一条带 tool_calls 的 assistant 之前"清洗) 不校验 id 配对 → observe 穿透。

修复位置: core/multi_agent_v2/agents/react_core.py:1886-1891
  合成消息改 role="user" (对齐 :1815 _extra_contexts 已验证模式)，
  去 tool_call_id/name 字段 — 两条 LLM 路径均不再见到孤儿 tool 消息。

场景 (mock-LLM 全链路, 对齐 test_regress_postcondition_gate_retry_continue 的 fixture):
  LLM#1 调 write_file (真实落盘到 tmp_path) → qa_passed → observe 合成消息被追加 →
  LLM#2 入参捕获: 修复前 messages 里含 observe:* 孤儿 tool 消息 → 红;
  修复后 observe 内容以 user 角色到达且 messages 无孤儿 tool 消息 → 绿。
  同时断言观察内容未被删除 (防止"修 bug 顺手把信息面丢了"的回归)。
"""
import json
import os
from pathlib import Path

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

TASK = "写一份 Markdown 报告"
REPORT_REL = "report.md"


def _tc(name: str, arguments: dict) -> str:
    return json.dumps({"type": "function", "function": {"name": name, "arguments": arguments}})


def _orphan_tool_messages(messages) -> list:
    """DeepSeek 契约校验: 每条 role=tool 消息的 tool_call_id 必须出现在
    更早的某条 assistant 消息的 tool_calls 里, 否则是孤儿 → API 400。"""
    seen_ids = set()
    orphans = []
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                tid = tc.get("id") if isinstance(tc, dict) else None
                if tid:
                    seen_ids.add(tid)
        elif m.get("role") == "tool":
            if m.get("tool_call_id") not in seen_ids:
                orphans.append(m)
    return orphans


@pytest.fixture
def scenario(tmp_path):
    """Mock-LLM 全链路: 真实落盘 write_file handler + 捕获完整 LLM 入参 messages。"""
    from core.multi_agent_v2.tools.tool_registry import (
        ToolRegistry, ToolDefinition,
    )
    from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware

    cap_store = {}  # cap_key → 该会话全部 LLM 入参 messages (完整 dict, 非 content)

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
                return "done"

        async def _chat_stream(messages, **kwargs):
            cap.append([dict(m) for m in messages])
            return LLMResponse(content=_n(), tool_calls=None)
        router.chat_structured_stream = AsyncMock(side_effect=_chat_stream)

        async def _chat(messages, **kwargs):
            cap.append([dict(m) for m in messages])
            return _n()
        router.chat = AsyncMock(side_effect=_chat)

        async def _compat(messages, **kwargs):
            cap.append([dict(m) for m in messages])
            reply = _StreamReply(_n())
            reply.truncated = False
            return reply
        router.chat_stream_compat = AsyncMock(side_effect=_compat)

        async def _chat_structured(messages, **kwargs):
            cap.append([dict(m) for m in messages])
            return LLMResponse(content=_n(), truncated=False)
        router.chat_structured = AsyncMock(side_effect=_chat_structured)
        router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
        _lb.get_llm_router.return_value = router
        return router

    def messages(cap_key="main"):
        """该 cap_key 全部 LLM 入参 (每轮 list[messages])"""
        return cap_store.get(cap_key, [])

    # write_file handler: 真实落盘到 tmp_path (observe 分支要求 os.path.exists)
    report_path = tmp_path / REPORT_REL

    async def fake_write(args):
        p = Path(str(args.get("path", "")))
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(args.get("content", "")), encoding="utf-8")
        # report_path 同步落盘, 供断言
        report_path.write_text(str(args.get("content", "")), encoding="utf-8")
        return {"ok": True, "data": f"written {args.get('path')}"}

    reg = ToolRegistry()
    defs = [
        ("write_file", fake_write,
         {"type": "object", "properties": {"path": {"type": "string"},
                                            "content": {"type": "string"}},
          "required": ["path", "content"]}),
    ]
    for name, handler, params in defs:
        reg._tools[name] = ToolDefinition(
            name=name, tool_name=name, server="__builtin__",
            description=f"tool {name}", parameters=params, handler=handler,
        )
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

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
    yield {
        "make_router": make_router,
        "messages": messages,
        "report_path": report_path,
        "task_path": str(tmp_path / REPORT_REL),
    }
    for p in patches:
        p.stop()


def _reply_script():
    """一轮: 写报告 (观察内容不引用实抓条目, 保持任务简单) → 收尾文本。"""
    return [
        _tc("write_file", {
            "path": "report.md",
            "content": "# 聚合统计报告\n\n经统计, 主题在各大平台热度持续攀升, "
                       "头部项目社区活跃度高, 建议结合场景评估后选型。\n",
        }),
        "✅ 报告已写入 report.md。",
    ]


@pytest.mark.asyncio
async def test_no_orphan_tool_messages_in_llm_inputs(scenario):
    """DeepSeek 契约: 任何 LLM 入参 messages 里不得含孤儿 tool 消息。

    修复前: observe 合成消息 {role: tool, tool_call_id: observe:report.md} 追加进
    历史后, 下一轮 LLM 入参含该孤儿 → _orphan_tool_messages 非空 → 红。
    修复后: observe 改 role=user, 全部 messages 的 tool 消息均有前置 assistant
    tool_calls 配对 → 绿。
    """
    from core.multi_agent_v2.agents.react_core import run_react

    task_with_path = f"写一份 Markdown 报告到 {scenario['task_path']}"
    scenario["make_router"](_reply_script(), "s1")
    await run_react(task_with_path, max_rounds=3, use_plan=False)

    all_msgs = scenario["messages"]("s1")
    assert all_msgs, "LLM 入参未被捕获 — fixture 接线问题, 非断言目标"
    total_orphans = []
    for mlist in all_msgs:
        total_orphans.extend(_orphan_tool_messages(mlist))
    assert not total_orphans, (
        f"LLM 入参含孤儿 tool 消息 (DeepSeek 会 400): {total_orphans[:2]}"
    )


@pytest.mark.asyncio
async def test_observe_note_reaches_llm_as_user(scenario):
    """防退化: observe 观察内容不能被删除 — 修复后须以 user 角色到达 LLM 入参。

    修复前: observe 内容在 role=tool 消息里 (孤儿, 且会被部分路径清洗器删掉) → 红。
    修复后: 内容保留且 role=user → 绿。
    """
    from core.multi_agent_v2.agents.react_core import run_react

    task_with_path = f"写一份 Markdown 报告到 {scenario['task_path']}"
    scenario["make_router"](_reply_script(), "s2")
    await run_react(task_with_path, max_rounds=3, use_plan=False)

    all_msgs = scenario["messages"]("s2")
    assert all_msgs, "LLM 入参未被捕获 — fixture 接线问题, 非断言目标"

    # 观察标记: observe 分支内容均含 "系统观察" 或 "交付物" 验证语境;
    # 且不得以 role=tool 出现 (修复前是 role=tool 孤儿)。
    user_obs = [
        m for mlist in all_msgs for m in mlist
        if m.get("role") == "user" and "系统观察" in str(m.get("content", ""))
    ]
    tool_obs = [
        m for mlist in all_msgs for m in mlist
        if m.get("role") == "tool" and "系统观察" in str(m.get("content", ""))
    ]
    assert not tool_obs, f"observe 观察内容仍以 role=tool 进入 LLM 入参: {tool_obs[:1]}"
    assert user_obs, "observe 观察内容未到达 LLM 入参 (被误删) — 修复不得丢信息面"
