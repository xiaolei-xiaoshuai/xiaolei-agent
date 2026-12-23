"""回归守卫: 决策点「方案选择」弹窗链路 (2026-11-06, 对标 OpenCode 多方案选择体验)

根因: LLM 决策点（任务歧义 / 工具连续失败）习惯给一个方案直接干，
或反问开放问题（问号密集但无编号行）→ parse_numbered_options 返回 [] →
弹窗链路（ClarificationMiddleware → ctx.clarification_options → select_option）
从不被触发。用户体验 = 只有「允许/不允许」，没有「给我几个方案让我挑」。

修法（core 零 UI, 单挂点）:
  - core/multi_agent_v2/agents/middlewares.py 新增 DecisionPointMiddleware
    (on_tool_end): 同一工具连续失败 ≥2 次 → 向 ctx.warnings 注入编号方案指令
    （要求 LLM 停下给出 1./2./3. 方案让用户选, 措辞对齐 parse_numbered_options 正则）;
    单轮守卫: 每个工具每个 RunContext 只注入一次。
  react_core 既有行为（不改）:
  - ctx.warnings 在下一轮 LLM 调用前并入 system（<warnings> 块）→ LLM 产出编号方案;
  - LLM 纯文本收尾 → ClarificationMiddleware 解析 ≥2 编号行 → ctx.clarification_options
    → run_react 返回 dict → WorkAgent metadata → CLI select_option 弹窗。

守卫（与 test_regress_decision_point_option_popup 同一批）:
  1. 中间件在「工具连续失败 ≥2」时注入指令, 且指令含编号方案要求
  2. 只失败 1 次不注入（不误伤正常任务）
  3. 单轮守卫: 同工具再失败也不重复注入
  4. 失败后成功 → 计数清零, 后续再失败可再注入一次
  5. 指令措辞含 "1." "2." 编号样式（保证 LLM 产出可被 parse_numbered_options 解析）
  6. LLM 带 ≥2 编号行的回复经 parse_numbered_options 解析 → 非空 options
     （中段链路验证: 中间件指令 → 弹窗数据）
  7. 中间件不碰 ctx.interrupted / final_answer（弹窗由既有澄清链路负责, 本中间件只加指令）
"""
import pytest

from core.multi_agent_v2.agents.middlewares import (
    ClarificationMiddleware,
    DecisionPointMiddleware,
)


class _FakeCtx:
    """最小 RunContext 替身: 只带中间件读写的属性。

    consecutive_failures 由 ReActDepthMiddleware.on_tool_end 维护（真实 RunContext）;
    这里模拟: 按 tool_results 里每个工具"末尾连续失败次数"计算（成功清零）。
    """

    def __init__(self):
        self.warnings = []
        self.tool_results = []
        self.consecutive_failures = {}
        self.interrupted = False
        self.needs_user_intervention = False
        self.interrupted_reason = None
        self.last_error = None
        self.final_answer = ""

    def refresh_failures(self):
        """模拟 ReActDepthMiddleware 的统计语义 (逐条, 成功清零)。"""
        for r in self.tool_results:
            name = r.get("tool_call", {}).get("name", "")
            if not name:
                continue
            if not r.get("success"):
                self.consecutive_failures[name] = self.consecutive_failures.get(name, 0) + 1
            else:
                self.consecutive_failures[name] = 0


def _result(name: str, success: bool, result: str = "ok"):
    return {"tool_call": {"name": name}, "success": success, "result": result}


@pytest.mark.asyncio
async def test_inject_on_two_consecutive_failures():
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx()
    ctx.tool_results = [_result("web_search", False, "timeout"),
                        _result("web_search", False, "timeout")]
    ctx.refresh_failures()
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1
    w = ctx.warnings[0]
    assert "web_search" in w
    assert "1." in w and "2." in w, "指令必须要求 LLM 用编号行给 ≥2 方案"


@pytest.mark.asyncio
async def test_single_failure_no_inject():
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx()
    ctx.tool_results = [_result("web_search", False, "timeout")]
    ctx.refresh_failures()
    await mw.on_tool_end(ctx)
    assert ctx.warnings == []


@pytest.mark.asyncio
async def test_single_round_guard_no_double_inject():
    """同工具每会话只注入一次: 第 3 次连续失败不再追加指令。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx()
    ctx.tool_results = [_result("web_search", False, "timeout")] * 3
    ctx.refresh_failures()
    await mw.on_tool_end(ctx)
    ctx.tool_results.append(_result("web_search", False, "timeout"))
    ctx.refresh_failures()
    await mw.on_tool_end(ctx)  # 同一 RunContext 再触发一次也不重复
    assert len(ctx.warnings) == 1


@pytest.mark.asyncio
async def test_success_resets_streak_allow_second_inject():
    """失败×2 注入 → reset_task_state (新 run) → 再失败×2 可再注入一次。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx()
    ctx.tool_results = [_result("web_search", False, "a"), _result("web_search", False, "b")]
    ctx.refresh_failures()
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1

    # 模拟新一轮: 同一中间件实例跨 run 走 reset_task_state（对齐 TodoMiddleware 契约,
    # MiddlewareChain.on_start 统一调用）
    mw.reset_task_state()
    ctx2 = _FakeCtx()
    ctx2.tool_results = [
        _result("web_search", True, "ok"),
        _result("web_search", False, "c"),
        _result("web_search", False, "d"),
    ]
    ctx2.refresh_failures()
    await mw.on_tool_end(ctx2)
    assert len(ctx2.warnings) == 1, "新 run 里成功的旧计数清零后, 新的连续失败×2 必须可再注入"


@pytest.mark.asyncio
async def test_inject_touches_warnings_only():
    """红线: 中间件只写 ctx.warnings, 不碰 interrupted/final_answer（弹窗归澄清链路）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx()
    ctx.tool_results = [_result("fetch_url", False, "404"), _result("fetch_url", False, "404")]
    ctx.refresh_failures()
    await mw.on_tool_end(ctx)
    assert ctx.interrupted is False
    assert ctx.needs_user_intervention is False
    assert ctx.final_answer == ""


@pytest.mark.asyncio
async def test_instruction_produces_parseable_options():
    """中段链路: LLM 按指令产出编号方案 → parse_numbered_options 可解析 → 弹窗数据非空。"""
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    mw = DecisionPointMiddleware()
    ctx = _FakeCtx()
    ctx.tool_results = [_result("fetch_url", False, "x")] * 2
    ctx.refresh_failures()
    await mw.on_tool_end(ctx)

    # 模拟 LLM 读到 <warnings> 指令后的产出（对齐指令要求的格式）
    llm_reply = (
        "抓取失败了，我停下来给你几个方案：\n"
        "1. 换个引擎（web_search）重新获取\n"
        "2. 直接基于已有数据继续写报告\n"
        "3. 放弃这一步，跳过相关章节\n"
    )
    question, options = parse_numbered_options(llm_reply)
    assert len(options) == 3
    assert "换个引擎" in options[0]["label"]
    assert question.endswith("我停下来给你几个方案："), \
        f"编号行之前的问句必须完整保留, 实际: {question!r}"


# ── 2026-11-07 扩场景: 同参数重复调用 + 任务歧义犹豫词 ─────────────────────

class _FakeCtx2(_FakeCtx):
    """扩展 _FakeCtx, 增加 _pending_tool_calls / tool_results 用于同参数重复检测。"""

    def __init__(self):
        super().__init__()
        self._pending_tool_calls = []


@pytest.mark.asyncio
async def test_same_args_repeat_triggers_inject():
    """同工具同参数 pending ≥2 次 → 注入编号方案指令（doom loop 类卡住信号）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx._pending_tool_calls = [
        {"function": {"name": "web_search", "arguments": "{\"query\": \"foo\"}"}},
        {"function": {"name": "web_search", "arguments": "{\"query\": \"foo\"}"}},
    ]
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1
    w = ctx.warnings[0]
    assert "web_search" in w and "1." in w


@pytest.mark.asyncio
async def test_same_args_repeat_no_double_inject():
    """同参数第 3 次不再追加指令（单轮守卫）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx._pending_tool_calls = [
        {"function": {"name": "web_search", "arguments": "{\"query\": \"foo\"}"}},
        {"function": {"name": "web_search", "arguments": "{\"query\": \"foo\"}"}},
    ]
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1
    # 第 3 次（同参数）— 已注入过, 跳过
    ctx._pending_tool_calls.append(
        {"function": {"name": "web_search", "arguments": "{\"query\": \"foo\"}"}}
    )
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1, "同参数重复只注入一次"


@pytest.mark.asyncio
async def test_ambiguity_keywords_trigger_inject():
    """犹豫词 + 短回复 + 已有工具调用 → 注入歧义指令（任务歧义场景）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = [_result("read_file", True, "ok")]  # 已有工具调用
    ctx.final_answer = "不确定要不要继续，或者换个思路？也可以直接跳过。"
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1
    w = ctx.warnings[0]
    assert "任务描述可能存在歧义" in w or "执行路径" in w
    assert "1." in w and "2." in w


@pytest.mark.asyncio
async def test_ambiguity_no_tools_no_inject():
    """无工具调用的首轮纯文本回复不注入（正常任务描述讨论, 防误伤）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = []  # 无工具调用
    ctx.final_answer = "不确定要不要继续，或者换个思路？也可以直接跳过。"
    await mw.on_tool_end(ctx)
    assert ctx.warnings == [], "无工具调用的首轮犹豫不注入"


@pytest.mark.asyncio
async def test_ambiguity_long_reply_no_inject():
    """长回复（>2000 字, 2026-11-07 门由 500 放宽至 2000）含犹豫词也不注入（已展开说明, 非决策点）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = [_result("read_file", True, "ok")]
    # 构造 >2000 字回复（含犹豫词但长文展开）。
    # 2026-11-07 迁移: 原构造 ~481 字且不含犹豫词 — 实际是被关键词未命中放走的, 没锁住长度门;
    # 现改为「犹豫词前缀 + 超长填充」, 长度门是唯一放行/拦截因子。
    ctx.final_answer = ("不确定要不要继续，或者换个思路？"
                        "这个模块的架构设计存在多种取舍，" + "x" * 2100)
    await mw.on_tool_end(ctx)
    assert ctx.warnings == [], "长回复（>2000 字）不注入歧义指令"


@pytest.mark.asyncio
async def test_ambiguity_medium_reply_now_injects():
    """2026-11-07 门放宽 500→2000 的正向形态: 犹豫词 + 已有工具 + 500~2000 字回复必须注入
    （旧 500 字门会把真 LLM 常见的中等长度歧义回复拦掉 — 本次修复的现场形态）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = [_result("read_file", True, "ok")]
    ctx.final_answer = "不确定要不要走路径A，或者先补齐测试？" + "补充" * 200  # ~818 字
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1, "犹豫词 + 中等长度回复（500<len≤2000）必须注入"
    assert "1." in ctx.warnings[0]


@pytest.mark.asyncio
async def test_ambiguity_single_inject_guard():
    """犹豫词指令每 run 只注入一次（防刷屏）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = [_result("read_file", True, "ok")]
    ctx.final_answer = "不确定要不要继续？"
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1
    # 第二次（同 run, 犹豫词仍在）— 已注入过, 跳过
    ctx.final_answer = "或者换个思路也可以。"
    await mw.on_tool_end(ctx)
    assert len(ctx.warnings) == 1, "犹豫词指令每 run 只注入一次"


# ── 2026-11-07 D: 决策性方案词 (on_plan_check, LLM 自决"选 A/B/C"停下让用户挑) ──

@pytest.mark.asyncio
async def test_decision_keyword_injects_on_plan_check():
    """LLM 自决语 ('我打算采用方案A') → on_plan_check 注入决策指令。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = [_result("read_file", True, "ok")]
    ctx.final_answer = "我分析了两种路径, 我打算采用方案A（基于 LangGraph 流式架构）, 因为它延迟更低。"
    await mw.on_plan_check(ctx)
    assert len(ctx.warnings) == 1
    w = ctx.warnings[0]
    assert "决策点" in w
    assert "1." in w and "2." in w, "决策指令必须要求 LLM 给编号方案"
    assert "路径" in w or "方案" in w


@pytest.mark.asyncio
async def test_decision_no_keyword_no_inject():
    """无决策词的正常回复 → on_plan_check 不注入（防误伤）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.final_answer = "我已经读取了项目结构, 接下来我会实现核心模块。"
    await mw.on_plan_check(ctx)
    assert ctx.warnings == [], "无决策词的正常回复不注入"


@pytest.mark.asyncio
async def test_decision_long_reply_no_inject():
    """长回复（>2000 字, 2026-11-07 门由 500 放宽至 2000）含决策词也不注入（已展开说明, 非自决点）。

    2026-11-07 迁移: 原乘数 200（≈809 字）在新门下会注入 — 乘数改 500（≈2009 字 > 2000）。
    """
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.final_answer = "我打算采用方案A。" + "详细说明" * 500  # ≈2009 字
    await mw.on_plan_check(ctx)
    assert ctx.warnings == [], "长回复（>2000 字）不注入"


@pytest.mark.asyncio
async def test_decision_medium_reply_now_injects():
    """2026-11-07 门放宽 500→2000 的正向形态: 决策词 + 500~2000 字回复必须注入
    （真 LLM 的『我打算采用方案A，因为…』常 500~1500 字, 旧门全拦 → 弹窗不出现 — 本次修复的现场形态）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = [_result("read_file", True, "ok")]
    ctx.final_answer = "我打算采用方案A。" + "细节" * 150  # ≈609 字 (旧 500 字门下不注入)
    await mw.on_plan_check(ctx)
    assert len(ctx.warnings) == 1, "决策词 + 中等长度回复（500<len≤2000）必须注入"
    assert "1." in ctx.warnings[0] and "2." in ctx.warnings[0]


@pytest.mark.asyncio
async def test_decision_single_inject_guard():
    """决策指令每 run 只注入一次（_decision_injected 守卫, 防刷屏）。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.final_answer = "我打算采用方案A。"
    await mw.on_plan_check(ctx)
    assert len(ctx.warnings) == 1
    ctx.final_answer = "我计划选择方案B。"
    await mw.on_plan_check(ctx)
    assert len(ctx.warnings) == 1, "决策指令每 run 只注入一次"


@pytest.mark.asyncio
async def test_decision_reset_task_state_clears():
    """reset_task_state 清 _decision_injected → 新 run 可再注入。"""
    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.final_answer = "我打算采用方案A。"
    await mw.on_plan_check(ctx)
    assert len(ctx.warnings) == 1

    mw.reset_task_state()
    ctx2 = _FakeCtx2()
    ctx2.final_answer = "我计划选择方案B。"
    await mw.on_plan_check(ctx2)
    assert len(ctx2.warnings) == 1, "reset 后新 run 可再注入"


@pytest.mark.asyncio
async def test_decision_instruction_produces_parseable_options():
    """中段链路: LLM 按决策指令产出编号方案 → parse_numbered_options 可解析。"""
    from core.multi_agent_v2.agents.clarification_options import parse_numbered_options

    mw = DecisionPointMiddleware()
    ctx = _FakeCtx2()
    ctx.tool_results = [_result("read_file", True, "ok")]
    ctx.final_answer = "我打算采用方案A。"
    await mw.on_plan_check(ctx)

    # 模拟 LLM 读到 <warnings> 决策指令后的产出（对齐指令要求格式）
    llm_reply = (
        "我面临三个路径选择：\n"
        "1. 方案A：基于 LangGraph 流式架构, 延迟低, 适合实时场景\n"
        "2. 方案B：基于 FastAPI 同步架构, 简单稳定, 适合批处理\n"
        "3. 方案C：混合架构, 兼顾两者, 复杂度高\n"
    )
    question, options = parse_numbered_options(llm_reply)
    assert len(options) == 3
    assert "LangGraph" in options[0]["label"]
    assert "FastAPI" in options[1]["label"]


# ═══ ClarificationMiddleware 方案呈示捕获（2026-11-07 弹窗数据通道接通）═══
# cli.py 实跑暴露: LLM 按 decision_points 契约停下给 ≥2 编号方案但**无显式
# [CLARIFICATION] 标记、不触发问号密集分支** → clarification_options 从不置位 →
# CLI select_option 不弹, 选项清单只进答案卡。第三触发源:
# ≥2 可解析编号行 + 呈示语义（挑一条/请选/选 1 还是 2…）+ 2000 字门内 → 中断挂选项。

def _clarify_ctx(answer: str):
    ctx = _FakeCtx()
    ctx.final_answer = answer
    ctx._pending_tool_calls = None
    return ctx


@pytest.mark.asyncio
async def test_presentation_options_now_interrupts():
    """≥2 编号行（方案本体）+ 呈示语义「挑一条路」→ 中断 + 弹窗数据非空。"""
    mw = ClarificationMiddleware()
    ctx = _clarify_ctx(
        "两条路都能走通，差别在你要这个服务活多久。请你挑一条路，我再开写：\n"
        "1. 方案A：纯 Python 标准库 http.server（零依赖；缺点：重启即丢数据）\n"
        "2. 方案B：Flask + SQLite（多装一个包；持久化，适合长期用）\n"
        "选 1 还是 2？"
    )
    res = await mw.on_plan_check(ctx)
    assert res is not None and res.jump_to == "end", "呈示捕获必须中断"
    assert ctx.interrupted is True
    assert len(ctx.clarification_options) == 2
    assert "方案A" in ctx.clarification_options[0]["label"]
    assert "方案B" in ctx.clarification_options[1]["label"]
    # final_answer 前缀保持 react_core 依赖的 "需要您的确认："（既有语义不漂移）
    assert ctx.final_answer.startswith("需要您的确认：")


@pytest.mark.asyncio
async def test_presentation_long_reply_no_interrupt():
    """>2000 字门：有呈示语义 + 编号行但已展开成长文 → 不拦（不误杀长分析）。"""
    mw = ClarificationMiddleware()
    ctx = _clarify_ctx(
        ("深度分析" * 1100)
        + "请你挑一条路：\n"
        "1. 方案A：纯 Python 标准库 http.server（零依赖）\n"
        "2. 方案B：Flask + SQLite（持久化）"
    )
    assert len(ctx.final_answer) > 2000
    res = await mw.on_plan_check(ctx)
    assert res is None
    assert ctx.interrupted is False
    assert not getattr(ctx, "clarification_options", None)


@pytest.mark.asyncio
async def test_numbered_steps_without_presentation_no_interrupt():
    """≥2 编号行但无呈示动词（步骤列举叙述）→ 不拦, 不把正常执行计划当方案弹窗。"""
    mw = ClarificationMiddleware()
    ctx = _clarify_ctx(
        "我的执行步骤：\n"
        "1. 先读 README 了解项目结构\n"
        "2. 再写测试用例锁定现有行为\n"
        "3. 最后跑一遍全量验证"
    )
    res = await mw.on_plan_check(ctx)
    assert res is None
    assert ctx.interrupted is False


@pytest.mark.asyncio
async def test_marker_still_wins_over_presentation():
    """显式 [请确认] 标记命中时走标记分支（先于呈示捕获）, 语义不变。"""
    mw = ClarificationMiddleware()
    ctx = _clarify_ctx(
        "[请确认] 我列了两条路，请你挑一条：\n"
        "1. 方案A：保守改法, 只动配置\n"
        "2. 方案B：彻底重构, 动到接口"
    )
    res = await mw.on_plan_check(ctx)
    assert res is not None and res.jump_to == "end"
    assert "澄清" in res.reason, "标记分支 reason 不变（'需要用户澄清'）"
    assert len(ctx.clarification_options) == 2
