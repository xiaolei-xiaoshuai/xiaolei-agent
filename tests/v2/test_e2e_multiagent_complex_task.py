"""
真实场景 e2e：复杂任务的多 Agent 协作能力（ReAct 原生 task/orchestrate 路径）

范围 = 明确排除 /agents 的 JS Workflow 编排（js_workflow.run_claude_workflow）；
本文件测的是另一条多 agent 协作：主代理(ReAct) 把复杂任务动态拆解 →
task/orchestrate 工具 → spawn_subagent/orchestrate_subagents → 子代理各跑自己的
ReAct 循环（实抓数据/写文件）→ 结果回传主代理 → 主代理汇总成最终交付物。

真实度锚点：
- 子代理跑真实 run_react 循环（mock LLM，按会话消息路由每个 agent 的回复队列）
- 真实 fetch_url handler（HTTP 打桩）、真实 spawn/orchestrate 机制
  （超时/并发/递归防护/产出 ground truth 全走 spawn.py 真逻辑，只打桩 LLM 与 HTTP）

验证的效果（对照 2026-09-21 四件套之后的复杂任务链路）：
1. 复杂任务 fan-out：一次 orchestrate → 3 个子代理真并行（LLM 调用时间轴重叠）
2. 数据溯源：子代理实抓的具体条目 流入主代理 LLM 输入 并 进最终交付物
3. 递归防护 P1③：子代理默认 task/orchestrate 进 Disallowed；allow_recursion=True 放开
4. 超时容错 P0③：task_timeout 结构化超时错误（主流程不挂死）
5. 产出校验 P1④：文本声称写了文件但没真调 write_file → 判失败
6. executor 兜底绳：TOOL_TIMEOUTS["task"/"orchestrate"] = 内层上限 + 2×MARGIN（单一来源）
"""
import asyncio
import json
import os

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

# ── 仿真数据源（HTTP 打桩用）────────────────────────────────────────
HOT_URL = "https://stub.example/baidu/hot"
GH_URL = "https://stub.example/github/trending"
NEWS_URL = "https://stub.example/baidu/news"

_HOT_ITEMS = [
    {"title": "OpenAI 新模型发布", "hot": 9800000, "url": "https://stub.example/hot/1"},
    {"title": "神舟二十三号发射成功", "hot": 7600000, "url": "https://stub.example/hot/2"},
    {"title": "量子计算原型机升级", "hot": 6100000, "url": "https://stub.example/hot/3"},
    {"title": "AI 芯片国产替代提速", "hot": 5200000, "url": "https://stub.example/hot/4"},
    {"title": "大模型开放日活动", "hot": 4300000, "url": "https://stub.example/hot/5"},
]
_GH_PAYLOAD = {
    "total_count": 42,
    "incomplete_results": False,
    "items": [
        {"full_name": "langchain-ai/langchain", "description": "Build context-aware reasoning apps.",
         "stargazers_count": 12800, "html_url": "https://github.com/langchain-ai/langchain",
         "language": "Python"},
        {"full_name": "openai/agents-python", "description": "Agent framework from OpenAI.",
         "stargazers_count": 9600, "html_url": "https://github.com/openai/agents-python",
         "language": "Python"},
        {"full_name": "microsoft/autogen", "description": "Multi-agent conversation framework.",
         "stargazers_count": 8100, "html_url": "https://github.com/microsoft/autogen",
         "language": "Python"},
        {"full_name": "bytedance/trafilatura", "description": "Fast web content extraction.",
         "stargazers_count": 3900, "html_url": "https://github.com/bytedance/trafilatura",
         "language": "Python"},
        {"full_name": "huggingface/transformers", "description": "State-of-the-art NLP models.",
         "stargazers_count": 15200, "html_url": "https://github.com/huggingface/transformers",
         "language": "Python"},
    ],
}
_NEWS_ITEMS = [
    {"title": "量子计算原型机再破纪录", "summary": "200 比特纠缠态首次实现"},
    {"title": "自动驾驶新规正式落地", "summary": "L3 责任划分明确"},
    {"title": "AI 医疗大模型获批", "summary": "辅助诊断覆盖 12 科"},
]

_STUB_URLS = {
    HOT_URL: json.dumps(_HOT_ITEMS, ensure_ascii=False),
    GH_URL: json.dumps(_GH_PAYLOAD, ensure_ascii=False),
    NEWS_URL: json.dumps(_NEWS_ITEMS, ensure_ascii=False),
}

MAIN_MARK = "MAIN_TASK"


def _tc(name: str, args: dict) -> str:
    return json.dumps({"type": "function", "function": {"name": name, "arguments": args}})


class KeyedRouter:
    """mock LLM router — 按消息内容里的会话标记路由到各 agent 的回复队列。

    主代理会话带 MAIN_TASK（子代理会话永不包含它）→ 先匹配主；
    各子代理会话只含自己的标记（SUB_A/SUB_B/...）。
    每次 LLM 调用加 0.15s 延迟：让"并行重叠"可测（且贴近真实节奏）。
    """
    # 子代理 marker 在前（子代理会话同时含主任务文本，主 marker 必须最后兜底）
    PRIORITY = ("SUB_A", "SUB_B", "SUB_C", "SUB_D", "SUB_E",
                "SUBAG_A", "SUBAG_B", "SUBREX0", "SUBREX1", MAIN_MARK)

    def __init__(self):
        self.queues = {}
        self.caps = {}   # marker → [消息内容]
        self.spans = {}  # marker → [(t_start, t_end)] 每次 LLM 调用的时间轴

    def set(self, marker, replies):
        self.queues[marker] = list(replies)

    def _route(self, messages):
        # 会话身份以"首个 user 消息"判定 — 历史 tool 结果里会混入别的 agent 的
        # marker（主代理的 orchestrate 参数含子任务 prompt；子代理任务文本经
        # _build_parent_context 携带主任务），全文扫描会误路由。
        first_user = ""
        for m in messages:
            if m.get("role") == "user" and m.get("content"):
                first_user = str(m.get("content"))
                break
        text = first_user or "\n".join(
            str(m.get("content", "")) for m in messages if m.get("content"))
        for marker in self.PRIORITY:
            if marker in text:
                return marker
        return "default"

    def _make_router(self):
        from core.engine.llm_backend import LLMResponse, _StreamReply
        router = MagicMock()
        router.is_available.return_value = True
        router.model = "mock"

        def _next(marker):
            if marker not in self.queues:
                self.queues[marker] = []
            q = self.queues[marker]
            item = q.pop(0) if q else "任务已完成，这是最终答案。"
            return item

        async def _resolve(item):
            if asyncio.iscoroutinefunction(item) or callable(item):
                return await item()
            return item

        async def _call(marker, messages):
            loop = asyncio.get_running_loop()
            t0 = loop.time()

            t0 = loop.time()
            self.spans.setdefault(marker, []).append([t0, None])
            await asyncio.sleep(0.05)  # 模拟 LLM 延迟（小值保超时用例余量，重叠仍可测）
            self.spans[marker][-1][1] = loop.time()
            self.caps.setdefault(marker, []).extend(
                str(m.get("content", "")) for m in messages if m.get("content"))
            content = await _resolve(_next(marker))
            return content

        async def _cs(messages, **kw):
            return LLMResponse(content=await _call(self._route(messages), messages), tool_calls=None)
        router.chat_structured_stream = AsyncMock(side_effect=_cs)

        async def _chat(messages, **kw):
            return await _call(self._route(messages), messages)
        router.chat = AsyncMock(side_effect=_chat)

        async def _compat(messages, **kw):
            reply = _StreamReply(await _call(self._route(messages), messages))
            reply.truncated = False
            return reply
        router.chat_stream_compat = AsyncMock(side_effect=_compat)

        async def _cs2(messages, **kw):
            return LLMResponse(content=await _call(self._route(messages), messages), truncated=False)
        router.chat_structured = AsyncMock(side_effect=_cs2)
        router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")
        return router


@pytest.fixture
def ma_env(monkeypatch):
    """多 agent 场景环境：HTTP 打桩 + 真实 fetch/task/orchestrate handler + 消息路由 mock LLM"""
    import core.multi_agent_v2.tools.tool_registry as tr
    from core.multi_agent_v2.tools.tool_registry import (
        ToolRegistry, ToolDefinition, _handle_fetch_url, _handle_update_goal,
        _handle_task, _handle_orchestrate,
    )
    from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware

    async def fake_http(url: str, timeout: float = 10) -> str:
        assert url in _STUB_URLS, f"无打桩 URL: {url}"
        return _STUB_URLS[url]

    monkeypatch.setattr(tr, "_http_get", fake_http)

    writes = []  # (path, content) 记录主/子代理的 write_file

    async def fake_write(args):
        writes.append((str(args.get("path", "")), str(args.get("content", ""))))
        return {"ok": True, "data": f"written {args.get('path')}"}

    reg = ToolRegistry()
    for name, handler, params in [
        ("fetch_url", _handle_fetch_url,
         {"type": "object", "properties": {"url": {"type": "string"}, "fields": {"type": "string"},
                                            "per_page": {"type": "integer"}}, "required": ["url"]}),
        ("update_goal", _handle_update_goal,
         {"type": "object", "properties": {"action": {"type": "string"}, "reason": {"type": "string"}},
          "required": ["action"]}),
        ("task", _handle_task,
         {"type": "object", "properties": {"description": {"type": "string"},
                                            "prompt": {"type": "string"},
                                            "subagent_type": {"type": "string"}},
          "required": ["description"]}),
        ("orchestrate", _handle_orchestrate,
         {"type": "object", "properties": {"tasks": {"type": "array"},
                                            "max_concurrent": {"type": "integer"}},
          "required": ["tasks"]}),
        ("write_file", fake_write,
         {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
          "required": ["path", "content"]}),
    ]:
        reg._tools[name] = ToolDefinition(name=name, tool_name=name, server="__builtin__",
                                           description=f"tool {name}", parameters=params, handler=handler)
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

    kr = KeyedRouter()
    patches = [
        patch("core.engine.llm_backend.get_llm_router"),
        patch("core.multi_agent_v2.tools.tool_registry.get_tool_registry", return_value=reg),
        patch.object(ReActCoreMiddleware, "on_start", new=AsyncMock()),
        patch.dict(os.environ, {"XIAOLEI_SPEC_CRITERIA_LLM": "off"}),
    ]
    for p in patches:
        p.start()
    import core.engine.llm_backend as _lb
    _lb.get_llm_router.return_value = kr._make_router()
    ReActCoreMiddleware.on_start.side_effect = (
        lambda ctx: setattr(ctx, "_tool_cache", list(reg._tools.values())) or None
    )
    yield {"kr": kr, "writes": writes, "reg": reg}
    for p in patches:
        p.stop()


# ═══════════════════════════════════════════════════════════════
# 1. 复杂任务 fan-out：一次 orchestrate → 3 子代理并行 → 数据回传主代理
# ═══════════════════════════════════════════════════════════════

class TestMultiAgentFanout:
    @pytest.mark.asyncio
    async def test_fanout_parallel_data_provenance(self, ma_env):
        from core.multi_agent_v2.agents.react_core import run_react
        kr = ma_env["kr"]

        _sum_a = ("百度热搜前五: 1.OpenAI 新模型发布(热度 980 万) 2.神舟二十三号发射成功(热度 760 万) "
                  "3.量子计算原型机升级(热度 610 万) 4.AI 芯片国产替代提速(热度 520 万) "
                  "5.大模型开放日活动(热度 430 万)")
        _sum_b = ("GitHub 趋势 AI 框架前五: 1.huggingface/transformers(stars 15200) "
                  "2.langchain-ai/langchain(stars 12800) 3.openai/agents-python(stars 9600)")
        _sum_c = "百度AI新闻前三: 1.量子计算原型机再破纪录 2.自动驾驶新规正式落地 3.AI 医疗大模型获批"
        kr.set("SUB_A", [
            _tc("fetch_url", {"url": HOT_URL}),
            _tc("write_file", {"path": "sub_a_summary.txt", "content": _sum_a}),
            "已写入 sub_a_summary.txt。内容: " + _sum_a,
        ])
        kr.set("SUB_B", [
            _tc("fetch_url", {"url": GH_URL}),
            _tc("write_file", {"path": "sub_b_summary.txt", "content": _sum_b}),
            "已写入 sub_b_summary.txt。内容: " + _sum_b,
        ])
        kr.set("SUB_C", [
            _tc("fetch_url", {"url": NEWS_URL}),
            _tc("write_file", {"path": "sub_c_summary.txt", "content": _sum_c}),
            "已写入 sub_c_summary.txt。内容: " + _sum_c,
        ])
        report = (
            "# 综合调研报告\n\n"
            "## 百度热搜线\n1. OpenAI 新模型发布（热度 980 万）\n2. 神舟二十三号发射成功（热度 760 万）\n\n"
            "## GitHub 趋势线\n1. huggingface/transformers（stars 15200）\n2. langchain-ai/langchain（stars 12800）\n\n"
            "## 百度AI新闻线\n1. 量子计算原型机再破纪录\n2. 自动驾驶新规正式落地\n"
        )
        kr.set(MAIN_MARK, [
            _tc("orchestrate", {"tasks": [
                {"id": "a", "description": "百度热搜前五",
                 "prompt": "SUB_A: 抓 " + HOT_URL + " 的百度热搜前五并总结"},
                {"id": "b", "description": "GitHub 趋势 AI 框架前五",
                 "prompt": "SUB_B: 抓 " + GH_URL + " 的趋势 AI 框架前五并总结"},
                {"id": "c", "description": "百度AI新闻前三",
                 "prompt": "SUB_C: 抓 " + NEWS_URL + " 的 AI 新闻前三并总结"},
            ], "max_concurrent": 3,
                # 2026-11-16: orchestrate 须模型显式指定 timeout (重活类语义),
                # 脚本化夹具漏填会被参数校验拒掉 → 编排没跑 → 本用例期望的
                # 「子代理结果流回主代理」场景没发生 (预存红)。补 timeout 保持原意。
                "timeout": 120}),
            _tc("write_file", {"path": "research_report.md", "content": report}),
            _tc("update_goal", {"action": "complete", "reason": "三条线调研完成并汇总"}),
            "✅ 综合调研报告已生成: research_report.md，引用了热搜(神舟二十三号发射成功)、"
            "趋势框架(langchain-ai/langchain)、新闻(量子计算原型机再破纪录)三类实抓条目。",
        ])

        result = await run_react(
            MAIN_MARK + ": 综合调研——派子代理并行抓百度热搜/GitHub 趋势框架/百度 AI 新闻，"
            "最后汇总成 research_report.md 并引用各线具体条目",
            max_rounds=10, use_plan=False)

        assert result["success"] is True
        assert result["exit_reason"] in ("completed_with_answer", "deliverable_complete",
                                        "agent_declared_complete")

        main_seen = "\n".join(kr.caps.get(MAIN_MARK, []))
        # 效果1: 子代理结果流回主代理 LLM 输入（带各线具体条目）
        assert "[a] ✓" in main_seen and "神舟二十三号发射成功" in main_seen
        assert "langchain-ai/langchain" in main_seen
        assert "量子计算原型机再破纪录" in main_seen
        # 效果2: 子代理实抓条目最终进了主代理交付物（数据溯源端到端）
        rep_path, rep_content = next(w for w in ma_env["writes"] if w[0] == "research_report.md")
        for item in ("神舟二十三号发射成功", "langchain-ai/langchain", "量子计算原型机再破纪录"):
            assert item in rep_content, f"交付物缺 {item}"
        # 效果3: 子代理自己的 LLM 输入里是投影后的紧凑数据（非 11KB 残片）
        a_seen = "\n".join(kr.caps.get("SUB_A", []))
        assert "JSON 投影" in a_seen and "OpenAI 新模型发布" in a_seen
        # 效果4: 递归防护 — 子代理带 Disallowed(task, orchestrate)，主代理不带
        assert "Disallowed" in a_seen and "task" in a_seen and "orchestrate" in a_seen
        assert not any("Disallowed" in c for c in kr.caps.get(MAIN_MARK, []))
        # 效果5: 3 个子代理真并行（LLM 调用时间轴重叠）
        overlaps = 0
        for x in ("SUB_A", "SUB_B", "SUB_C"):
            for y in ("SUB_A", "SUB_B", "SUB_C"):
                if x == y or not (kr.spans.get(x) and kr.spans.get(y)):
                    continue
                sx, ex = kr.spans[x][0]
                sy, ey = kr.spans[y][0]
                if sx < ey and sy < ex:
                    overlaps += 1
        assert overlaps >= 2, f"子代理 LLM 调用未并行重叠 (overlaps={overlaps})"


# ═══════════════════════════════════════════════════════════════
# 2. 超时容错（P0③）：task_timeout 结构化错误，主流程不挂死
# ═══════════════════════════════════════════════════════════════

class TestOrchestrateTimeoutContainment:
    @pytest.mark.asyncio
    async def test_partial_failure_and_structured_timeout(self, ma_env, monkeypatch):
        """一个节点卡死、另一个正常 → 部分失败不炸掉主流程，卡死节点给出**可读死因**。

        2026-11-15 (P1) 语义迁移: 子代理判死从「总时长硬墙」改成「按进度判生死」
        （默认 450s 无产出才砍）。本用例原来靠 `task_timeout=5` 把睡 5s 的假
        subagent 砍掉、断言错误里有「超时」「5s」；现在 `task_timeout` 只是软预算
        （只喂 60% 收尾提示），不再砍人。为保留原意（卡死节点必须判死 + 死因可读 +
        另一个节点照常完成），这里把「无产出窗口」压到 1s，让看门狗真判死，
        断言改成看门狗文案「无产出」；软预算 5s 仍出现在文案里。
        回滚路径（`XIAOLEI_SUBAGENT_STALL_MS=0`）的固定墙语义由
        `tests/regress/test_regress_subagent_progress_not_wall.py` 覆盖。
        """
        from core.multi_agent_v2.agents.subagent.spawn import orchestrate_subagents
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS", "1")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_STALL_MS_CAP", "0")
        kr = ma_env["kr"]
        kr.set("SUBAG_A", [
            _tc("fetch_url", {"url": HOT_URL}),
            _tc("write_file", {"path": "subag_a.txt", "content": "热搜: 1.OpenAI 新模型发布(980 万)"}),
            "已写入 subag_a.txt",
        ])

        async def hang_then_reply():
            await asyncio.sleep(5)
            return "永不返回"

        kr.set("SUBAG_B", [hang_then_reply])


        res = await orchestrate_subagents(
            tasks=[{"id": "a", "prompt": "SUBAG_A: 抓热搜并写入 subag_a.txt"},
                   {"id": "b", "prompt": "SUBAG_B: 抓 GitHub 并写入 subag_b.txt"}],
            max_concurrent=2, task_timeout=5,
        )
        assert res["total"] == 2 and res["completed"] == 1
        by_id = {r["id"]: r for r in res["results"]}
        assert by_id["a"]["success"] is True and "subag_a.txt" in by_id["a"]["output"]
        assert by_id["b"]["success"] is False
        # 死因必须是「连续无产出」（看门狗），且软预算 5s 一并透出
        assert "无产出" in by_id["b"]["error"] and "5s" in by_id["b"]["error"]
        assert res["success"] is True  # 1/2 成功 → 编排整体仍可用（部分失败不炸掉主流程）

    def test_executor_backstop_single_source(self):
        """兜底绳单一来源推导（勿改回裸字面量）

        迁移说明 (2026-10-25 合 main)：orchestrate 兜底按**波次预算** = 内层×4 + 2×MARGIN
        （任务数可多于并发槽位, 4 任务/2 并发 = 2 波, 兜底绳要覆盖 4 波；旧断言 内层+2×MARGIN
        已过期, 见 tool_executor._ORCH_EXECUTOR_GUARD）。task 仍是 内层+2×MARGIN。
        """
        from core.multi_agent_v2.agents.tool_executor import TOOL_TIMEOUTS
        from core.multi_agent_v2.agents.subagent.spawn import (
            _SUBAGENT_TIMEOUT, _SUBAGENT_TIMEOUT_MARGIN,
        )
        assert TOOL_TIMEOUTS["task"] == _SUBAGENT_TIMEOUT + 2 * _SUBAGENT_TIMEOUT_MARGIN, "task"
        assert TOOL_TIMEOUTS["orchestrate"] == _SUBAGENT_TIMEOUT * 4 + 2 * _SUBAGENT_TIMEOUT_MARGIN, "orchestrate"


# ═══════════════════════════════════════════════════════════════
# 3. 产出校验 P1④：声称写了文件 ≠ 真写了
# ═══════════════════════════════════════════════════════════════

class TestSubagentDeliverableGroundTruth:
    @pytest.mark.asyncio
    async def test_wrote_file_passes_ground_truth(self, ma_env):
        from core.multi_agent_v2.agents.subagent.spawn import spawn_subagent
        kr = ma_env["kr"]
        kr.set("SUB_D", [
            _tc("fetch_url", {"url": HOT_URL}),
            _tc("write_file", {"path": "hot_baidu.txt",
                               "content": "热搜前五: 1.OpenAI 新模型发布(980 万) 2.神舟二十三号发射成功(760 万)"}),
            "已写入 hot_baidu.txt（热搜前五，引用具体条目）",
        ])
        r = await spawn_subagent("SUB_D: 把热搜前五写入 hot_baidu.txt")
        assert r["success"] is True, r.get("error")

    @pytest.mark.asyncio
    async def test_claimed_but_not_written_rejected(self, ma_env):
        from core.multi_agent_v2.agents.subagent.spawn import spawn_subagent
        kr = ma_env["kr"]
        # 任务要求 hot_baidu.txt，模型却把内容写进 wrong_file.txt 就声称完成 → P1④ 拒收
        kr.set("SUB_E", [
            _tc("write_file", {"path": "wrong_file.txt", "content": "内容错写到了别的文件"}),
            "已完成 hot_baidu.txt 的整理",
        ])
        r = await spawn_subagent("SUB_E: 把热搜整理到 hot_baidu.txt")
        assert r["success"] is False
        assert "预期产出文件未创建" in r["error"] and "hot_baidu.txt" in r["error"]


# ═══════════════════════════════════════════════════════════════
# 4. 递归防护 P1③：默认锁死 / 显式授权放开
# ═══════════════════════════════════════════════════════════════

class TestRecursionGuard:
    @pytest.mark.asyncio
    async def test_subagent_default_no_recursion(self, ma_env):
        from core.multi_agent_v2.agents.subagent.spawn import spawn_subagent
        kr = ma_env["kr"]
        kr.set("SUBREX0", [
            _tc("write_file", {"path": "rec0_answer.txt", "content": "1+1=2"}),
            "答案是 2，已写入 rec0_answer.txt",
        ])
        r = await spawn_subagent("SUBREX0: 回答 1+1 等于几，写入 rec0_answer.txt")
        assert r["success"] is True, r.get("error")
        seen = "\n".join(kr.caps.get("SUBREX0", []))
        assert "Disallowed" in seen and "task" in seen and "orchestrate" in seen

    @pytest.mark.asyncio
    async def test_subagent_recursion_opt_in(self, ma_env):
        from core.multi_agent_v2.agents.subagent.spawn import spawn_subagent
        kr = ma_env["kr"]
        kr.set("SUBREX1", [
            _tc("write_file", {"path": "rec1_answer.txt", "content": "1+1=2"}),
            "答案 2，已写入 rec1_answer.txt；已授权可再派子代理",
        ])
        r = await spawn_subagent("SUBREX1: 回答 1+1 等于几，写入 rec1_answer.txt", allow_recursion=True)
        assert r["success"] is True, r.get("error")
        seen = "\n".join(kr.caps.get("SUBREX1", []))
        assert "Disallowed" not in seen, "allow_recursion=True 时子代理应放开 task/orchestrate"
