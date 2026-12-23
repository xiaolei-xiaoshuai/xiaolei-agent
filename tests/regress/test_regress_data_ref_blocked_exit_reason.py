"""回归: 数据门拒收后 LLM 只"解释"不改写 + exit_reason 被 generic 原因覆盖。

根因 (gate_cli3 取证暴露, 2026-10-07): write_file 交付物被数据 grounding 门拒收后,
LLM 连续多轮回纯文本"解释"而非再次 write_file 改写文件, 烧到 round-limit / middleware_kill
收尾。两处缺陷:
  ① 纠正指令 _build_instr() (react_core.py:703) 措辞是"请把实抓条目引用进交付物" —
     是陈述句, 不是行动指令。LLM 不理解"该再次调 write_file 改写", 只能"解释"。
  ② 收尾 exit_reason 判定 (react_core.py:3261 附近) `if _data_ref_blocked and not ctx.final_answer`
     在 LLM 已输出过纯文本后 final_answer 非空 → 条件不成立 → 不改写 → 会话按
     middleware_kill_plan 等 generic 原因收尾, 诊断信息降级 (-c 续接丢失"交付物未引用
     实抓条目"这条关键线索)。

修复位置:
  ① core/multi_agent_v2/agents/react_core.py _build_instr() — 纠正指令改行动指令:
     定位最近一次成功 write_file 的交付物路径, 明确"请再次调用 write_file 改写 <path>,
     把实抓条目引用进去(新增数据来源章节), 改完再 update_goal(complete); 不要只输出
     文字解释, 必须真正改写文件"。
  ② 同文件 收尾段 — `if _data_ref_blocked` 时无条件改写 ctx.exit_reason=data_reference_missing
     (去 `and not ctx.final_answer` 短路条件; ctx.exit_reason 是 run_react 返回值,
     也是 goal_store 快照字段来源 — 两处同步修正)。

场景 (mock-LLM 全链路, 对齐 test_regress_postcondition_gate_retry_continue.py fixture):
  fetch_url → write_file(泛化, 零引用) → update_goal(complete) → 门拒收 →
  脚本再回纯文本"解释" (模拟 gate_cli3 里 LLM 4 轮不改写的行为) → 烧到 round-limit。
  修复前: 收尾 exit_reason = round_limit/generic + forced_instructions 是"请把...引用"
    陈述句 → 断言①红 (不含"再次调用 write_file"/"不要只输出文字解释") + 断言②红
    (exit_reason != data_reference_missing)。
  修复后: 指令带明确 write_file 行动 + 交付物路径, 且收尾 ctx.exit_reason 如实标
    data_reference_missing → 绿。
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

# 模拟 gate_cli3 里 LLM 拒收后连续 4 轮"解释"不改写文件的行为:
EXPLAIN_REPLIES = [
    "报告已完成并写入 " + REPORT_PATH + "（聚合指标版）。经过统计，TypeScript 与 Python 合计占 70%，"
    "头部项目 star 突破 10 万。报告仅含聚合指标，未列仓库明细清单。",
    "任务已完成。交付物为 " + REPORT_PATH + "，含仓库总数、star 分布、语言占比三项聚合指标。",
    "已完成。报告已落盘，结论清晰。",
    "再次确认：报告已写入 " + REPORT_PATH + "，可验收。",
]


def _tc(name: str, arguments: dict) -> str:
    return json.dumps({"type": "function", "function": {"name": name, "arguments": arguments}})


@pytest.fixture
def fake_github_http(monkeypatch):
    import core.multi_agent_v2.tools.tool_registry as tr

    async def fake_http_get(url: str, timeout: float = 10) -> str:
        assert "github.com" in url, f"unexpected url: {url}"
        return RAW_DUMP

    monkeypatch.setattr(tr, "_http_get", fake_http_get)


@pytest.fixture
def scenario(fake_github_http):
    """Mock-LLM 全链路: 真实 fetch_url handler + 真实 update_goal + 记录型 write_file。

    写盘内容只记录到 writes (不落真盘), 因为本守卫只验"门拒收后 LLM 看到什么 + 会话
    以什么 exit_reason 收尾", 不需要真文件回读。
    """
    from core.multi_agent_v2.tools.tool_registry import (
        ToolRegistry, ToolDefinition, _handle_fetch_url, _handle_update_goal,
    )
    from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware

    writes = []

    async def fake_write(args):
        writes.append(str(args.get("content", "")))
        return {"ok": True, "data": f"written {args.get('path')}"}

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
    ]
    for name, handler, params in defs:
        reg._tools[name] = ToolDefinition(
            name=name, tool_name=name, server="__builtin__",
            description=f"tool {name}", parameters=params, handler=handler,
        )
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

    cap_store = {}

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
    """倔强 LLM: 抓数据 → 写泛化报告(零引用) → 声明完成(被门拒收) →
    之后 4 轮纯文本"解释"不改写文件(模拟 gate_cli3 LLM 行为) → 烧到 round-limit。
    修复后, 每轮 LLM 收到的纠正指令必须带"再次调用 write_file 改写"行动指令。
    """
    return [
        # 2026-11-09 语义迁移: tool_executor._model_timeout 起所有工具调用必须显式带
        # timeout (Commit 1, 无缺省)。补 fixture 参数, 数据门断言不变。
        _tc("fetch_url", {"url": GITHUB_URL, "timeout": 30}),
        _tc("write_file", {"path": REPORT_PATH, "content": GENERIC_REPORT, "timeout": 30}),
        _tc("update_goal", {"action": "complete", "reason": "报告已生成", "timeout": 30}),
        # 以下 4 条模拟 gate_cli3 里 LLM 拒收后 4 轮纯文本"解释"不改写:
        EXPLAIN_REPLIES[0],
        EXPLAIN_REPLIES[1],
        EXPLAIN_REPLIES[2],
        EXPLAIN_REPLIES[3],
    ]


@pytest.mark.asyncio
async def test_correction_instr_is_actionable(scenario):
    """门拒收后注入 LLM 的纠正指令必须是"行动指令"(告诉 LLM 该再次 write_file 改写
    交付物 + 不要只输出解释), 不能是"请把...引用进交付物"陈述句 — 否则 LLM 会连回
    多轮纯文本"解释"不改写文件 (gate_cli3 实测)。
    修复前红: 指令无 "再次调用 write_file" / 无 "不要只输出文字解释" / 无 REPORT_PATH。
    """
    from core.multi_agent_v2.agents.react_core import run_react

    scenario["make_router"](_reply_script(), "s1")
    await run_react(TASK, max_rounds=4, use_plan=False)

    seen = scenario["seen"]("s1")
    assert "完成门拒收" in seen, "门拒收未进 LLM 输入 — fixture 接线问题"
    # 修复后: 纠正指令必须含明确行动指令 (再次 write_file 改写交付物 + 禁止只解释)
    assert "再次调用 write_file" in seen, (
        "纠正指令缺'再次调用 write_file'行动指令 — LLM 会连回纯文本'解释'不改写 "
        "(gate_cli3 实测 4 轮不改写)"
    )
    assert "不要只输出文字解释" in seen, (
        "纠正指令缺'不要只输出文字解释' — LLM 被当'请解释'而非'请行动'"
    )
    assert REPORT_PATH in seen or "reports/github_agent_report.md" in seen, (
        "纠正指令未定位到交付物文件路径 — LLM 不知道'交付物'是哪个文件"
    )


@pytest.mark.asyncio
async def test_exit_reason_marked_data_reference_missing(scenario):
    """数据门拒收后即使 LLM 已输出过纯文本(final_answer 非空), 会话收尾 ctx.exit_reason
    必须如实标 data_reference_missing (run_react 返回值 + goal_store 快照同步), 不得被
    round_limit / middleware_kill_* 等 generic 原因覆盖。
    修复前红: final_answer 非空 → 旧条件 `and not ctx.final_answer` 不成立 →
    ctx.exit_reason 是 generic 原因, 不是 data_reference_missing。
    """
    from core.multi_agent_v2.agents.react_core import run_react

    scenario["make_router"](_reply_script(), "s2")
    result = await run_react(TASK, max_rounds=4, use_plan=False)

    assert result["success"] is False, (
        f"门拒收后必须 success=False (拒收即未完成), 实际 exit_reason={result['exit_reason']}"
    )
    assert result["exit_reason"] == "data_reference_missing", (
        f"门拒收后 ctx.exit_reason 必须如实标 data_reference_missing "
        f"(诊断信号不得被 generic 原因覆盖), 实际是 {result['exit_reason']!r}"
    )


@pytest.mark.asyncio
async def test_data_ref_blocked_plain_text_not_final_answer(scenario):
    """门拒收态 (ctx._data_ref_blocked=True) 下 LLM 回纯文本"解释"不当最终答案 —
    保持拒收循环, 让门再次拦截 + 行动指令再次注入。否则 final_answer 一置位,
    轮末 gate 拒收即被洗白成 completed_with_answer (2026-10-07 gate_cli3/4 实测:
    LLM 拒收后连回 4 轮纯文本"报告已完成", 交付物始终未改写)。

    修复前红: 纯文本走 goal-round 的 final_answer 分支 → exit_reason=completed_with_answer
    (或类似非拒收类) + success=True → 本断言红。
    修复后: _data_ref_blocked 态下纯文本被拦下 (final_answer 保持空, interrupted 复位)
    → 循环继续烧到 round-limit → 收尾 exit_reason=data_reference_missing, success=False。
    """
    from core.multi_agent_v2.agents.react_core import run_react

    scenario["make_router"](_reply_script(), "s3")
    result = await run_react(TASK, max_rounds=4, use_plan=False)

    assert result["success"] is False, (
        f"门拒收态下 LLM 纯文本'解释'不得洗白成 success=True "
        f"(那是假完成复活), 实际 success={result['success']}, exit_reason={result['exit_reason']}"
    )
    assert result["exit_reason"] != "completed_with_answer", (
        f"门拒收态下纯文本被洗白成 completed_with_answer — 拒收循环被 final_answer 置位打断, "
        f"LLM 永远没机会再调 write_file 改写文件 (gate_cli3/4 实测行为)"
    )
