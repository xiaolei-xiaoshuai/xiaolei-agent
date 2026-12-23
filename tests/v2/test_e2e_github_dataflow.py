"""
真实场景 e2e：GitHub 数据流全链路（"反过抓"四件套串联验证，2026-09-21）

场景 = 2026-09-20 GitHub 任务事故：「去 GitHub 找流行的 AI agent 框架，生成 Markdown 报告」。
GitHub search 完整 JSON (~11KB) 撞 4k 截断线 → 模型只见残片 → 被迫自传 max_length 硬扛、
补抓、报告泛化（不引用实抓条目）、退出后 -c 无门。

本测试不依赖真实网络/真实 LLM，把四个修复点串成一条数据流验证效果：
  1. 工具层 JSON 投影 (tool_registry._project_json_items / _handle_fetch_url)：
     模型收到 top-N × 紧凑字段，而非 11KB 原始 dump
  2. 语义判定 (tool_evaluator)："数据够了"按具体条目数，4k 残片不再触发"别搜了"假信号
  3. -c 续接 (task_continuation)：data_reference_missing 可续接 + <任务接续> 硬约束 + REPL 文本识别
  4. 循环内完成门 (react_core._data_reference_gate)：零引用实抓数据的假 ✅ 在循环内被拒收，
     纠正指令注入 LLM 输入，引用实抓条目后才放行
"""
import json
import os

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

GITHUB_URL = "https://api.github.com/search/repositories?q=ai+agent&per_page=30"
TASK = "去 GitHub 找流行的 AI agent 框架，生成 Markdown 报告"
REPORT_PATH = "reports/github_agent_report.md"

_REPO_NAMES = [f"org{i}/agent-framework-{i}" for i in range(30)]


def _github_search_payload(n: int = 30) -> dict:
    """仿真 GitHub search API 响应：单条 ~300 字节 × 30 ≈ 11KB（>旧 4k 截断线）"""
    items = []
    for i in range(n):
        items.append({
            "id": 100000 + i,
            "node_id": f"R_kgDob{8000 + i}",
            "name": _REPO_NAMES[i].split("/")[1],
            "full_name": _REPO_NAMES[i],
            "private": False,
            "owner": {
                "login": _REPO_NAMES[i].split("/")[0],
                "id": 42 + i,
                "avatar_url": f"https://avatars.githubusercontent.com/{_REPO_NAMES[i].split('/')[0]}",
            },
            "html_url": f"https://github.com/{_REPO_NAMES[i]}",
            "description": "Awesome AI agent framework for building autonomous workflows. v2 adds tool calling and sandboxed execution.",
            "forks": False,
            "stargazers_count": 1000 + i * 137,
            "watchers_count": (1000 + i * 137) // 10,
            "language": "TypeScript" if i % 2 else "Python",
            "forks_count": (1000 + i * 137) // 9,
            "open_issues_count": 17,
            "updated_at": "2026-09-20T08:15:00Z",
            "created_at": "2024-03-01T00:00:00Z",
            "topics": ["ai", "agent", "llm", "framework", "autonomous"],
            "license": {"key": "mit", "name": "MIT License"},
            "allow_forking": True,
        })
    return {"total_count": 128, "incomplete_results": False, "items": items}


RAW_DUMP = json.dumps(_github_search_payload(), ensure_ascii=False)


@pytest.fixture
def fake_github_http(monkeypatch):
    """fetch_url 底层 HTTP 换成 GitHub 仿真响应（不触真实网络）"""
    import core.multi_agent_v2.tools.tool_registry as tr

    async def fake_http_get(url: str, timeout: float = 10) -> str:
        assert "github.com" in url, f"unexpected url: {url}"
        return RAW_DUMP

    monkeypatch.setattr(tr, "_http_get", fake_http_get)
    return fake_http_get


def _tc(name: str, arguments: dict) -> str:
    return json.dumps({"type": "function", "function": {"name": name, "arguments": arguments}})


# ═══════════════════════════════════════════════════════════════
# 1. 工具层 JSON 投影 — 模型收到紧凑 top-N，不再 11KB 残片
# ═══════════════════════════════════════════════════════════════

class TestFetchProjection:
    @pytest.mark.asyncio
    async def test_default_projection_compact(self, fake_github_http):
        from core.multi_agent_v2.tools.tool_registry import _handle_fetch_url

        assert len(RAW_DUMP) > 10_000  # 前提：原始 dump 确实超旧 4k 截断线
        res = await _handle_fetch_url({"url": GITHUB_URL})
        assert res["ok"] is True
        text = str(res["data"])
        assert text.startswith("[JSON 投影] 字段 'items' 共 30 条")
        assert "full_name=org0/agent-framework-0" in text
        assert "stargazers_count=1000" in text
        assert "total_count=128" in text
        assert len(text) < 4_000  # 11KB 原始 → 紧凑投影留在 fetch_url 4k 输出边界内，一次看全不截断
        # extra_contexts 引导"再抓用 per_page"，模型不必自传 max_length 硬扛
        assert any("per_page" in c for c in res.get("_extra_contexts", []))

    @pytest.mark.asyncio
    async def test_fields_and_per_page_params(self, fake_github_http):
        from core.multi_agent_v2.tools.tool_registry import _handle_fetch_url

        res = await _handle_fetch_url(
            {"url": GITHUB_URL, "fields": "full_name,stargazers_count", "per_page": 5}
        )
        text = str(res["data"])
        assert "展示前 5 条" in text
        lines = [l for l in text.splitlines() if l[:2] in ("1.", "2.", "3.", "4.", "5.")]
        assert len(lines) == 5
        for line in lines:
            assert "full_name=" in line and "stargazers_count=" in line
            assert "description=" not in line  # 未指定字段不出现在投影里

    @pytest.mark.asyncio
    async def test_plain_html_not_projected(self, monkeypatch):
        import core.multi_agent_v2.tools.tool_registry as tr

        async def fake_html(url: str, timeout: float = 10) -> str:
            return "<html><body><h1>Hello</h1><p>plain page " + "x" * 300 + "</p></body></html>"

        monkeypatch.setattr(tr, "_http_get", fake_html)
        res = await tr._handle_fetch_url({"url": "https://example.com/"})
        assert "[JSON 投影]" not in str(res["data"])  # 非 JSON 保持原行为


# ═══════════════════════════════════════════════════════════════
# 2. 语义判定 — "数据够了"看条目数，残片不触发假信号
# ═══════════════════════════════════════════════════════════════

class TestSemanticSufficiency:
    def test_fragment_no_false_sufficient_signal(self):
        """旧 4k 截断残片：字符数大但 0 个具体条目 → 不得触发'数据充足/别搜了'"""
        from core.multi_agent_v2.agents.tool_evaluator import _count_fetched_items, evaluate_tool_result

        fragment = RAW_DUMP[:4000]  # 事故现场：截断后的残片 JSON
        assert _count_fetched_items(fragment) == 0
        verdict = evaluate_tool_result("fetch_url", fragment, True, {})
        assert "[数据状态: 充足]" not in verdict  # 假信号根除
        assert "无结构化条数" in verdict  # 弱信号：只说"已获取内容"，把判断权还给模型

    def test_projected_text_semantically_sufficient(self, fake_github_http):
        import core.multi_agent_v2.tools.tool_registry as tr
        from core.multi_agent_v2.agents.tool_evaluator import evaluate_tool_result

        proj, total, shown = tr._project_json_items(_github_search_payload())
        assert total == 30 and shown == 15
        verdict = evaluate_tool_result("fetch_url", proj, True, {})
        assert "[数据状态: 充足]" in verdict
        assert "15 个具体条目" in verdict and "语义判定" in verdict  # 按展示数 15，不按源总数 30
        assert "不要继续搜索/补抓" in verdict  # 过抓（补抓）假信号同时被消掉

    def test_few_items_suggests_targeted_refetch(self, fake_github_http):
        """条目不足时给定向建议（加 per_page 补抓），而不是泛泛重试"""
        import core.multi_agent_v2.tools.tool_registry as tr
        from core.multi_agent_v2.agents.tool_evaluator import evaluate_tool_result

        proj, total, shown = tr._project_json_items(_github_search_payload(), per_page=3)
        assert shown == 3
        verdict = evaluate_tool_result("fetch_url", proj, True, {})
        assert "[数据状态: 不足]" in verdict
        assert "per_page" in verdict


# ═══════════════════════════════════════════════════════════════
# 3. -c 续接 — 未完成 exit_reason 可续接 + 硬约束块 + REPL 文本识别
# ═══════════════════════════════════════════════════════════════

class TestContinuationLayer:
    @staticmethod
    def _goals_dir():
        from core.paths import state_dir
        d = state_dir() / "goals"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @staticmethod
    def _write_goal(path, exit_reason, saved_at, files=None):
        path.write_text(json.dumps({
            "task": TASK, "exit_reason": exit_reason,
            "rounds_done": 4, "max_rounds": 10, "saved_at": saved_at,
            "files_written": files or [], "progress_note": "报告写到一半",
        }, ensure_ascii=False), encoding="utf-8")

    def test_unfinished_reasons_continuable(self):
        from core.memory.task_continuation import _is_unfinished_exit_reason
        for reason in ("data_reference_missing", "idle_round_limit", "llm_timeout",
                       "loop_detected", "round_limit", "missing_deliverable", "user_aborted"):
            assert _is_unfinished_exit_reason(reason), reason
        for reason in ("", "plan_completed", "completed_with_answer",
                       "deliverable_complete", "agent_declared_complete"):
            assert not _is_unfinished_exit_reason(reason), reason

    def test_completed_goal_not_pickable_even_if_newer(self):
        from core.memory.task_continuation import find_last_unfinished

        d = self._goals_dir()
        self._write_goal(d / "done.json", "plan_completed", "2026-09-21T11:00:00")
        self._write_goal(d / "left.json", "data_reference_missing", "2026-09-21T10:00:00",
                         files=[REPORT_PATH])
        g = find_last_unfinished()
        assert g is not None
        assert g["exit_reason"] == "data_reference_missing"  # 完成类被跳过，不只看 saved_at

    def test_continuation_block_has_hard_constraints(self):
        from core.memory.task_continuation import build_continuation_context

        d = self._goals_dir()
        self._write_goal(d / "left.json", "data_reference_missing", "2026-09-21T10:00:00",
                         files=[REPORT_PATH])
        block = build_continuation_context()
        assert block.startswith("<任务接续>")
        assert REPORT_PATH in block  # 已产出文件清单在块里
        assert "data_reference_missing" in block  # 中断原因在块里
        assert "read_file" in block and "不要从头重做整个任务" in block and "缺什么" in block

    def test_repl_text_attachment_and_idempotent(self):
        from core.memory.task_continuation import maybe_attach_continuation

        d = self._goals_dir()
        self._write_goal(d / "left.json", "data_reference_missing", "2026-09-21T10:00:00")

        new_text, attached, marker = maybe_attach_continuation("-c 把 GitHub 报告写完")
        assert attached and marker
        assert "<任务接续>" in new_text and "把 GitHub 报告写完" in new_text
        # 幂等：已挂块不重复挂
        _, attached2, _ = maybe_attach_continuation(new_text)
        assert not attached2

        new_text3, attached3, marker3 = maybe_attach_continuation("继续上次：把报告写完")
        assert attached3 and "<任务接续>" in new_text3

        # 无未完成任务：剥掉头部标记，原样继续
        (d / "left.json").unlink()
        text4, attached4, marker4 = maybe_attach_continuation("--continue 写周报")
        assert not attached4 and marker4
        assert "<任务接续>" not in text4 and "写周报" in text4


# ═══════════════════════════════════════════════════════════════
# 4. 循环内完成门 — 假 ✅ 拒收 + 注入纠正指令（纯函数层）
# ═══════════════════════════════════════════════════════════════

class TestDataReferenceGate:
    def _ctx(self, write_content=None):
        from core.multi_agent_v2.agents.middleware import RunContext
        from core.multi_agent_v2.tools.tool_registry import _project_json_items

        proj, _, _ = _project_json_items(_github_search_payload())
        ctx = RunContext(TASK)
        ctx.tool_results = [
            {
                "tool_call": {"name": "fetch_url", "arguments": {"url": GITHUB_URL}},
                "success": True,
                "result": {"ok": True, "data": proj, "_extra_contexts": ["..."]},
                "quality": "success",
            },
        ]
        if write_content is not None:
            ctx.tool_results.append({
                "tool_call": {"name": "write_file",
                              "arguments": {"path": REPORT_PATH, "content": write_content}},
                "success": True, "result": {"ok": True}, "quality": "success",
            })
        return ctx

    def test_unreferenced_report_rejected(self):
        from core.multi_agent_v2.agents.react_core import _data_reference_gate

        ctx = self._ctx(write_content="## 框架报告\n\nAI 领域有很多优秀的框架，建议评估后选型。")
        blocked, instr = _data_reference_gate(ctx)
        assert blocked is True
        assert ctx.exit_reason == "data_reference_missing"
        assert getattr(ctx, "_data_ref_blocked", False) is True
        assert ctx.final_answer == ""  # 假 ✅ 被清掉
        assert "完成门拒收" in instr
        assert "org0/agent-framework-0" in instr  # 纠正指令点名实抓条目

    def test_referenced_report_passes(self):
        from core.multi_agent_v2.agents.react_core import _data_reference_gate

        ctx = self._ctx(write_content="## 报告\norg0/agent-framework-0 星标 1000，Python，MIT 协议")
        blocked, _ = _data_reference_gate(ctx)
        assert blocked is False

    def test_non_production_task_noop(self):
        from core.multi_agent_v2.agents.react_core import _data_reference_gate

        ctx = self._ctx(write_content="whatever")
        ctx.task_description = "今天天气怎么样"  # 非产出型任务 → 门不拦
        blocked, _ = _data_reference_gate(ctx)
        assert blocked is False


# ═══════════════════════════════════════════════════════════════
# 5. 全链路 mock-LLM 循环 — GitHub 事故场景重放
#    真实 fetch_url handler（HTTP 打桩）+ 真实 update_goal + 记录型 write_file
#    验证：模型实际看到的 LLM 输入 + 循环内拒收/放行 + 收尾 exit_reason
# ═══════════════════════════════════════════════════════════════

GENERIC_REPORT = "## AI Agent 框架报告\n\n经过调研，AI 领域有许多优秀的框架，建议结合场景评估后选型。"
GOOD_REPORT = (
    "## AI Agent 框架报告\n\n"
    f"1. {_REPO_NAMES[0]}（stars 1000, Python）— 自主工作流编排\n"
    f"2. {_REPO_NAMES[1]}（stars 1137, TypeScript）— 工具调用 + 沙盒执行\n"
    f"3. {_REPO_NAMES[2]}（stars 1274, Python）\n"
    "\n选型建议：优先看 stars 与社区活跃度。"
)


class TestGithubScenarioLoop:
    @pytest.fixture
    def scenario(self, fake_github_http, monkeypatch):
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
        # read_file 回读 = 上一次会话写下的最新内容（模拟 durable state）
        async def fake_read(args):
            return {"ok": True, "data": writes[-1] if writes else "(空文件)"}
        reg._tools["read_file"] = ToolDefinition(
            name="read_file", tool_name="read_file", server="__builtin__",
            description="tool read_file",
            parameters={"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"]},
            handler=fake_read,
        )
        for name, handler, params in defs:
            reg._tools[name] = ToolDefinition(
                name=name, tool_name=name, server="__builtin__",
                description=f"tool {name}", parameters=params, handler=handler,
            )
        reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
        reg.validate_arguments = MagicMock(return_value=(True, ""))
        reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

        cap_store = {}  # cap_key → 该会话全部 LLM 消息（拼起来可断"模型看到了什么"）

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
            _lb.get_llm_router.return_value = router  # 真正接管（每个会话重设）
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

    @staticmethod
    def _reply_script_b1():
        """倔强模型：抓取 → 写泛化报告（零引用）→ 声明完成"""
        return [
            _tc("fetch_url", {"url": GITHUB_URL}),
            _tc("write_file", {"path": REPORT_PATH, "content": GENERIC_REPORT}),
            _tc("update_goal", {"action": "complete", "reason": "报告已生成"}),
        ]

    @pytest.mark.asyncio
    async def test_fake_completion_rejected_and_continuable(self, scenario):
        """假 ✅ 被循环内完成门拒收：收尾是未完成类 exit_reason（-c 可续接），
        且模型看到的是投影+语义判定，不是 11KB 残片"""
        from core.multi_agent_v2.agents.react_core import run_react
        from core.memory.task_continuation import _is_unfinished_exit_reason

        scenario["make_router"](self._reply_script_b1(), "s1")
        result = await run_react(TASK, max_rounds=4, use_plan=False)

        assert result["success"] is False
        # 收尾 exit_reason 如实记录"数据门拒收" — 可能是 data_reference_missing
        # (门拒收未被 generic 原因覆盖, 2026-10-07 修复后) 或 middleware_kill_plan
        # (中间件强杀先落 generic 原因, goal_store 快照仍经 _data_ref_blocked 如实修正)。
        # 两者都是 -c 可续接的未完成类; 关键语义是 success=False + 拒收诊断保留。
        assert result["exit_reason"] in ("data_reference_missing", "middleware_kill_plan")
        assert _is_unfinished_exit_reason(result["exit_reason"])  # → -c 可续接类

        seen = scenario["seen"]("s1")
        assert "[JSON 投影] 字段 'items' 共 30 条" in seen  # 模型收到的是投影
        assert "语义判定" in seen  # 语义充分性判定进了 LLM 输入
        assert RAW_DUMP[:200] not in seen  # 原始 11KB dump 从未进 LLM 上下文

        fetches = [r for r in result["tool_results"]
                   if r["tool_call"]["name"] == "fetch_url" and r["success"]]
        assert fetches and str(fetches[0]["result"]["data"]).startswith("[JSON 投影]")
        # 写下去的仍是泛化报告（模型倔，系统不替它改），但收尾如实记录"未完成"
        assert scenario["writes"] == [GENERIC_REPORT]

    @staticmethod
    def _reply_script_s2():
        """-c 会话里的'修正模型'：先回读已存报告 → 补抓 → 改写引用实抓条目 → 声明完成"""
        return [
            _tc("read_file", {"path": REPORT_PATH}),
            _tc("fetch_url", {"url": GITHUB_URL, "per_page": 30}),
            _tc("write_file", {"path": REPORT_PATH, "content": GOOD_REPORT}),
            _tc("update_goal", {"action": "complete", "reason": "报告已引用实抓数据"}),
            "✅ 报告已完成并保存：reports/github_agent_report.md，覆盖 "
            "org0/agent-framework-0 等 3 个框架，含 stars 与语言信息。",
        ]

    @pytest.mark.asyncio
    async def test_c_continuation_session_completes(self, scenario):
        """完整事故→修复链路（2026-09-20 GitHub 任务的理想闭环）:
        会话1 泛化报告被完成门拒收（data_reference_missing）
        → 会话2 走 -c：注入 <任务接续> 硬约束 → 回读已存文件、只补抓、引用实抓条目 → 正常收尾"""
        from core.multi_agent_v2.agents.react_core import run_react
        from core.memory.task_continuation import build_continuation_context
        from core.paths import state_dir

        # ── 会话 1: 假 ✅ 拒收 ──
        scenario["make_router"](self._reply_script_b1(), "s1")
        r1 = await run_react(TASK, max_rounds=4, use_plan=False)
        assert not r1["success"]
        # 同 test_fake_completion_rejected_and_continuable: 门拒收收尾可为
        # data_reference_missing (2026-10-07 修复后) 或 middleware_kill_plan (generic),
        # 两者都是 -c 可续接的未完成类, 拒收诊断经 goal_store 快照保留。
        assert r1["exit_reason"] in ("data_reference_missing", "middleware_kill_plan")

        # ── 模拟 -c 触发: 落断点快照（生产环境由 goal 收尾自动落盘）→ 生成续接块 ──
        goals = state_dir() / "goals"
        goals.mkdir(parents=True, exist_ok=True)
        # 拒收诊断必须如实落快照 — 即使本次 run 的 exit_reason 被 generic 原因
        # (middleware_kill_plan) 覆盖, -c 续接看到的也必须是 data_reference_missing
        # (门拒收才是"为什么没完成"的真实诊断, 不是 generic 收尾标签)。
        (goals / "github_task.json").write_text(json.dumps({
            "task": TASK, "exit_reason": "data_reference_missing",
            "rounds_done": r1["iterations"], "max_rounds": 4,
            "saved_at": "2026-09-21T10:00:00",
            "files_written": [REPORT_PATH], "progress_note": "报告已写但无实抓引用",
        }, ensure_ascii=False), encoding="utf-8")
        block = build_continuation_context()
        assert block and "data_reference_missing" in block and REPORT_PATH in block
        s2_task = f"把 GitHub 报告写完\n\n{block}"  # CLI -c 的注入方式：续接块随任务进新会话

        # ── 会话 2: 回读 → 补抓 → 引用实抓条目 → 放行 ──
        scenario["make_router"](self._reply_script_s2(), "s2")
        r2 = await run_react(s2_task, max_rounds=10, use_plan=False)

        assert r2["success"] is True
        assert r2["exit_reason"] in ("completed_with_answer", "deliverable_complete",
                                     "agent_declared_complete")
        # 修正版报告引用了实抓条目，且是在回读已存内容之后写的
        assert GOOD_REPORT in scenario["writes"]
        seen2 = scenario["seen"]("s2")
        assert "任务接续" in seen2  # 硬约束块真的进了新会话的 LLM 输入
        assert "不要从头重做整个任务" in seen2
        assert "语义判定" in seen2  # 补抓结果也按语义判定
        # 完成门对"引用了实抓条目"的交付物放行（不再拒收）
        assert "完成门拒收" not in seen2
