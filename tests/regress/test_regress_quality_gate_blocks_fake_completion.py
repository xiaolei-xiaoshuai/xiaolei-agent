"""回归守卫：AI 质检门（`_ai_quality_check` / `quality_check_failed`）。

来源：2026-11-09 demo6 真实场景实跑（真 `run_react` + 真工具 + 脚本化 router）。
三个真 bug 一起暴露，本文件逐条钉住：

1. **`LLMResponse` 误判**：旧代码 `str(resp).strip().upper().startswith("PASS")`，
   而 `router.chat` 返回 `LLMResponse` 对象，`str(LLMResponse(...))` 是 repr 串
   （`"LLMRESPONSE(CONTENT='FAIL ...')"`）→ 前缀判断永不命中 → **质检恒判 FAIL**。
   修法：取 `.content` 字段（`str` 直返也兼容）。

2. **`react_depth >= 3` 门槛让质检门整个不触发**：前 2 轮就收敛的任务（子代理
   节点常见）质检调用次数为 0，空壳/跑题正文照样 `completed_with_answer` 假完成。
   修法：只要「本轮正文要就此收尾」就审，与轮数无关。

3. **`_quality_checked` 只审一次过松**：FAIL 后模型重写仍不过，第二次不再审、
   直接放行。修法：催满 2 次仍不过 → `exit_reason=quality_check_failed`，
   `success=False`（与验证门 nudge 耗尽口径对齐）。

另加开关语义守卫：质检门**测试模式默认关**（否则每个脚本化 router 的单测都会
因为「拿模型正文当质检结论」被误判成失败），`XIAOLEI_QUALITY_GATE=1` 显式开。
"""
import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

TASK = ("写一份 calc 模块的使用说明报告 report.md，"
        "包含：功能、参数表、示例代码、错误处理四节，完整详实")

GOOD = ("本报告完整覆盖 calc 模块：①功能概述——加法/减法/乘法三原语；"
        "②参数表：add(a:int,b:int)->int 等三行；③示例代码含 5 个用例；"
        "④错误处理：参数非数字时抛 ValueError，调用方需捕获。")

BAD = ("略。（补充：任务已按要求完成，交付物在 report.md，"
       "内容覆盖了全部要求点，可直接使用。）")


def _tc(name, args):
    return json.dumps({"type": "function",
                       "function": {"name": name, "arguments": args}},
                      ensure_ascii=False)


def _is_quality_request(messages):
    """与 `_ai_quality_check` 发的 prompt 对齐：单条 user 消息 + 模块级标记。"""
    from core.multi_agent_v2.agents.react_core import QUALITY_PROMPT_MARKER
    return (isinstance(messages, list) and len(messages) == 1
            and QUALITY_PROMPT_MARKER in str((messages[0] or {}).get("content", "")))


async def _run_case(tmp_path, final_text, quality_reply, max_rounds=8,
                    task=TASK, cmds=None, run_kwargs=None):
    """真 run_react + 真工具 + 脚本化 router；返回 (result, quality_call_count, prompts)。

    质检请求单独分派：命中质检 prompt → `quality_reply`；其余走正常剧本。
    这样质检判定是「真实 LLM 调用」的语义，只是审查结果由参数给定。

    `cmds` / `task` / `run_kwargs` 可覆盖剧本与 run_react 入参（stall guard
    收尾路径的守卫用：只读子代理、不写文件、只给正文）。
    """
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.quality_agent as _qa
    import core.multi_agent_v2.agents.react_core as _rc
    import core.multi_agent_v2.tools.tool_registry as _tr
    from core.engine.llm_backend import LLMResponse, _StreamReply
    from core.multi_agent_v2.agents.tool_cache import get_tool_cache
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, _SANDBOX_TOOL_DEFS

    work = str(tmp_path)
    path = os.path.join(work, "report.md")

    if cmds is None:
        cmds = [
            _tc("write_file", {"path": path,
                               "content": "# 报告\n\n" + final_text[:60] + "\n"}),
            _tc("update_goal", {"action": "complete", "reason": "报告已生成"}),
        ] + [final_text] * 6

    calls = {"quality": 0, "prompts": []}
    it = iter(cmds)

    def _next_text():
        try:
            return next(it)
        except StopIteration:
            return final_text

    def _route(messages, **_kw):
        if _is_quality_request(messages):
            calls["quality"] += 1
            calls["prompts"].append(str((messages[0] or {}).get("content", "")))
            return LLMResponse(content=quality_reply, tool_calls=None)
        # 2026-12-10: 辅助单消息请求（如 spec 验收准则抽取器）不消耗脚本，
        # 避免其抢走主循环脚本入口导致写文件指令错位（missing_deliverable 假红）。
        if len(messages) == 1:
            return LLMResponse(content="", tool_calls=None)
        return LLMResponse(content=_next_text(), tool_calls=None)

    async def _route_async(messages, **kw):
        return _route(messages, **kw)

    async def _route_stream(messages, **kw):
        if _is_quality_request(messages):
            calls["quality"] += 1
            calls["prompts"].append(str((messages[0] or {}).get("content", "")))
            r = _StreamReply(quality_reply)
            r.truncated = False
            return r
        if len(messages) == 1:
            r = _StreamReply("")
            r.truncated = False
            return r
        r = _StreamReply(_next_text())
        r.truncated = False
        return r

    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    router.chat = AsyncMock(side_effect=_route_async)
    router.chat_structured_stream = AsyncMock(side_effect=_route_async)
    router.chat_stream_compat = AsyncMock(side_effect=_route_stream)
    router.chat_structured = AsyncMock(
        side_effect=lambda m, **k: LLMResponse(content="PASS", truncated=False))
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")

    reg = ToolRegistry()
    for td in _SANDBOX_TOOL_DEFS:
        if td.name in {"write_file", "execute_shell", "update_goal", "read_file"}:
            reg._tools[td.name] = td
    reg._initialized = True

    async def _discover():
        return None

    reg.discover_all = _discover
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

    _tr._written_file_registry.clear()
    await get_tool_cache().clear()

    from core.services.clarification_service import get_clarification_service
    get_clarification_service().set_permission_ask_callback(lambda q: asyncio.sleep(0, result="allow", requires_tty=False), requires_tty=False)

    # 2026-12-10: 质检经 quality_agent 路由（架构 Item 5），双目标同 patch
    with patch.object(_tr, "get_tool_registry", return_value=reg), \
         patch.object(_lb, "get_llm_router", return_value=router), \
         patch.object(_qa, "get_llm_router", return_value=router), \
         patch.object(_rc.ReActCoreMiddleware, "on_start", new=AsyncMock()):
        _rc.ReActCoreMiddleware.on_start.side_effect = lambda c: setattr(
            c, "_tool_cache", list(reg._tools.values())) or None
        res = await _rc.run_react(task, max_rounds=max_rounds,
                                  **(run_kwargs or {}))

    get_clarification_service().set_permission_ask_callback(None, requires_tty=False)
    return res, calls["quality"], calls["prompts"]


# ── 1. `LLMResponse` 误判（bug 1）─────────────────────────────────────────

def _router_with_chat_return(value):
    r = MagicMock()
    r.is_available.return_value = True
    r.model = "mock"

    async def _chat(messages, **kw):
        return value

    r.chat = _chat
    return r


@pytest.mark.parametrize("reply,expect_empty", [
    (("obj", "PASS"), True),
    (("obj", "PASS — 正文详实，四节齐全"), True),
    (("obj", "FAIL 输出仅为占位符"), False),
    (("str", "PASS"), True),
    (("str", "FAIL 与任务无关"), False),
])
def test_quality_check_unwraps_llm_response(reply, expect_empty):
    """`str(LLMResponse)` 是 repr 串 → 旧写法恒判 FAIL；必须取 `.content`。"""
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.quality_agent as _qa
    import core.multi_agent_v2.agents.react_core as _rc
    from core.engine.llm_backend import LLMResponse

    kind, text = reply
    value = LLMResponse(content=text, tool_calls=None) if kind == "obj" else text
    # 2026-12-10 双目标 patch: 质检经 quality_agent 路由（架构 Item 5）, llm_backend 目标留给主循环 LLM。
    with patch.object(_lb, "get_llm_router",
                      return_value=_router_with_chat_return(value)), \
         patch.object(_qa, "get_llm_router",
                     return_value=_router_with_chat_return(value)):
        out = asyncio.run(_rc._ai_quality_check(GOOD))
    assert bool(out) is (not expect_empty), f"reply={text!r} → {out!r}"


def test_quality_check_short_content_skips_llm():
    """短到 20 字以下直接判 FAIL，且不发起 LLM 调用。"""
    import core.multi_agent_v2.agents.react_core as _rc

    r = _router_with_chat_return("PASS")
    called = []
    r.chat = lambda m, **k: called.append(m)  # 同步不会被 await，走到就报错
    # 2026-12-10 双目标 patch: 质检经 quality_agent 路由（架构 Item 5）, llm_backend 目标留给主循环 LLM。
    with patch("core.engine.llm_backend.get_llm_router", return_value=r), \
         patch("core.multi_agent_v2.agents.quality_agent.get_llm_router",
               return_value=r):
        out = asyncio.run(_rc._ai_quality_check("略。"))
    assert out, "空壳正文必须判 FAIL"
    assert called == [], "过短分支不得发起 LLM 调用"


def test_quality_prompt_carries_task_goal():
    """验收 prompt 必须同时给出「任务」和「输出」（2026-11-09 二轮修）。

    旧 prompt 只给输出 → 验收员不知道要验什么，判不了跑题；中文短答案被误杀。
    """
    import core.multi_agent_v2.agents.react_core as _rc
    from core.engine.llm_backend import LLMResponse

    seen = []

    async def _chat(messages, **kw):
        seen.append(str((messages[0] or {}).get("content", "")))
        return LLMResponse(content="PASS", tool_calls=None)

    r = MagicMock()
    r.is_available.return_value = True
    r.model = "mock"
    r.chat = _chat
    # 2026-12-10: 质检经 quality_agent.get_llm_router 路由（架构 Item 5），
    # 双目标同 patch 才拦得住 QC 调用（llm_backend 目标留给主循环 LLM）。
    with patch("core.engine.llm_backend.get_llm_router", return_value=r), \
         patch("core.multi_agent_v2.agents.quality_agent.get_llm_router",
               return_value=r):
        assert asyncio.run(_rc._ai_quality_check(GOOD, task=TASK)) == ""

    assert len(seen) == 1
    prompt = seen[0]
    assert _rc.QUALITY_PROMPT_MARKER in prompt, "验收 prompt 缺标记（测试靠它识别）"
    assert "calc 模块" in prompt, f"任务目标没进 prompt:\n{prompt[:300]}"
    assert GOOD[:30] in prompt, "输出正文没进 prompt"
    assert "不要因为不够长就判 FAIL" in prompt, "缺「简略但切题要放行」这条规则"


def test_quality_prompt_without_task_is_still_usable():
    """没有任务描述时不炸、prompt 明确写「未提供」，仍能拿到 PASS。"""
    import core.multi_agent_v2.agents.react_core as _rc
    from core.engine.llm_backend import LLMResponse

    seen = []

    async def _chat(messages, **kw):
        seen.append(str((messages[0] or {}).get("content", "")))
        return LLMResponse(content="PASS", tool_calls=None)

    r = MagicMock()
    r.is_available.return_value = True
    r.model = "mock"
    r.chat = _chat
    # 2026-12-10: 质检经 quality_agent.get_llm_router 路由（架构 Item 5），
    # 双目标同 patch 才拦得住 QC 调用（llm_backend 目标留给主循环 LLM）。
    with patch("core.engine.llm_backend.get_llm_router", return_value=r), \
         patch("core.multi_agent_v2.agents.quality_agent.get_llm_router",
               return_value=r):
        assert asyncio.run(_rc._ai_quality_check(GOOD)) == ""
    assert "未提供任务描述" in seen[0]


def test_quality_prompt_bounds_long_task_and_output():
    """超长任务/超长输出都要截断，否则 prompt 会被撑爆。"""
    import core.multi_agent_v2.agents.react_core as _rc
    from core.engine.llm_backend import LLMResponse

    seen = []

    async def _chat(messages, **kw):
        seen.append(str((messages[0] or {}).get("content", "")))
        return LLMResponse(content="PASS", tool_calls=None)

    r = MagicMock()
    r.is_available.return_value = True
    r.model = "mock"
    r.chat = _chat
    long_task = "任务要求" * 1000        # 5000 字
    long_out = "输出内容" * 2000        # 8000 字
    # 2026-12-10: 质检经 quality_agent.get_llm_router 路由（架构 Item 5），
    # 双目标同 patch 才拦得住 QC 调用（llm_backend 目标留给主循环 LLM）。
    with patch("core.engine.llm_backend.get_llm_router", return_value=r), \
         patch("core.multi_agent_v2.agents.quality_agent.get_llm_router",
               return_value=r):
        asyncio.run(_rc._ai_quality_check(long_out, task=long_task))
    prompt = seen[0]
    # 不截断的话这里是 13000+ 字；截断后 = 规则(~400) + 任务(1200) + 输出(3000)
    assert len(prompt) < 5200, f"prompt 被撑爆: {len(prompt)} 字"
    assert len(prompt) > 3000, "输出被砍得过头，验收员看不到内容"
    assert "输出内容" in prompt, "输出正文没进 prompt"


# ── 2. 质检门开关语义 ────────────────────────────────────────────────────

def test_gate_off_by_default_in_test_mode(monkeypatch):
    monkeypatch.delenv("XIAOLEI_QUALITY_GATE", raising=False)
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    import core.multi_agent_v2.agents.react_core as _rc
    assert _rc._quality_gate_enabled() is False


def test_gate_off_by_default_when_unset(monkeypatch):
    # 2026-12-13 默认关：未设置时门一律关（测试/生产模式同口径）。
    # 要开需显式 XIAOLEI_QUALITY_GATE=1（或 /qa on）。
    monkeypatch.delenv("XIAOLEI_QUALITY_GATE", raising=False)
    monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)
    import core.multi_agent_v2.agents.react_core as _rc
    assert _rc._quality_gate_enabled() is False


@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("on", True), ("true", True),
    ("0", False), ("false", False), ("off", False),
])
def test_gate_explicit_env_overrides(monkeypatch, raw, expected):
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", raw)
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    import core.multi_agent_v2.agents.react_core as _rc
    assert _rc._quality_gate_enabled() is expected


def test_result_success_rejects_quality_check_failed():
    """`quality_check_failed` 必须算失败，不能被「有正文即成功」收回。"""
    import core.multi_agent_v2.agents.react_core as _rc
    assert _rc._result_success("这是一段足够长的正文", "quality_check_failed") is False
    assert _rc._result_success("这是一段足够长的正文", "completed_with_answer") is True


# ── 3. 循环级：质检真拦住假完成 / 不误杀好正文 ──────────────────────────

@pytest.mark.asyncio
async def test_quality_fail_exhausts_nudges_then_fails(tmp_path, monkeypatch):
    """模型坚持给空壳正文 → 催 2 次仍不过 → success=False（不再假完成）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, qc, prompts = await _run_case(tmp_path, BAD, "FAIL 输出仅为占位符'略'，无实质内容")
    assert qc >= 1, "质检 LLM 一次都没被调用 —— 门又没触发"
    assert res["exit_reason"] == "quality_check_failed", res["exit_reason"]
    assert res["success"] is False, "空壳正文不得假完成"
    # 1 次初审 + 2 次重审（催满 2 次）
    assert qc == 3, f"审 {qc} 次，预期 3 次（初审 + 2 次催改）"


@pytest.mark.asyncio
async def test_quality_off_by_topic_answer_fails(tmp_path, monkeypatch):
    """正文跑题（答非所问）同样被拦，不只是「过短」。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    off_topic = "今天天气不错，适合出去散步，顺便看看附近有没有咖啡店。"
    res, qc, prompts = await _run_case(tmp_path, off_topic,
                              "FAIL 正文与任务要求（calc 模块说明）完全无关")
    assert qc >= 1
    assert res["exit_reason"] == "quality_check_failed", res["exit_reason"]
    assert res["success"] is False


@pytest.mark.asyncio
async def test_quality_pass_completes_normally(tmp_path, monkeypatch):
    """正文详实 + 质检 PASS → 正常完成，且只审 1 次（不重复烧 LLM 调用）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, qc, prompts = await _run_case(tmp_path, GOOD, "PASS")
    assert qc == 1, f"通过场景只应审 1 次，实际 {qc} 次"
    assert res["success"] is True, f"好正文被误杀: exit={res['exit_reason']}"
    assert res["exit_reason"] in ("completed_with_answer", "deliverable_complete",
                                  "plan_completed"), res["exit_reason"]
    # 循环级也要把任务目标带到验收 prompt（不只是单元函数支持）
    assert TASK[:20] in prompts[0], f"loop 没把任务喂给验收员:\n{prompts[0][:300]}"


@pytest.mark.asyncio
async def test_gate_disabled_keeps_legacy_fast_exit(tmp_path, monkeypatch):
    """开关关（测试模式默认）→ 零质检调用，且**保持老行为立刻收尾**，不多绕轮次。"""
    monkeypatch.delenv("XIAOLEI_QUALITY_GATE", raising=False)
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    res, qc, prompts = await _run_case(tmp_path, BAD, "FAIL 不该被调用")
    assert qc == 0, "开关关时不得发起质检 LLM 调用"
    assert prompts == [], "开关关时不应构造任何验收 prompt"
    assert res["success"] is True
    assert res["exit_reason"] == "completed_with_answer", res["exit_reason"]


# ── 4. 短答案不再被 20 字硬门槛误杀（2026-11-09 三轮）────────────────────

@pytest.mark.parametrize("short_answer", ["等于 5", "5", "已改为 return a + b", "三行"])
def test_short_correct_answer_goes_to_reviewer(short_answer):
    """旧版 `len(content) < 20` 直接判负 → 「问几加几只回 5」被误杀。

    现在只有空/纯占位符才确定性判负，其余交给验收员（它手里有任务目标）。
    """
    import core.multi_agent_v2.agents.react_core as _rc
    from core.engine.llm_backend import LLMResponse

    calls = []

    async def _chat(messages, **kw):
        calls.append(1)
        return LLMResponse(content="PASS", tool_calls=None)

    r = MagicMock()
    r.is_available.return_value = True
    r.model = "mock"
    r.chat = _chat
    # 2026-12-10: 质检经 quality_agent.get_llm_router 路由（架构 Item 5），
    # 双目标同 patch 才拦得住 QC 调用（llm_backend 目标留给主循环 LLM）。
    with patch("core.engine.llm_backend.get_llm_router", return_value=r), \
         patch("core.multi_agent_v2.agents.quality_agent.get_llm_router",
               return_value=r):
        out = asyncio.run(_rc._ai_quality_check(short_answer, task="1 + 4 等于几？"))
    assert out == "", f"短但正确的答案被判负: {out!r}"
    assert len(calls) == 1, "短答案应交给验收员，而不是本地一刀切"


@pytest.mark.parametrize("junk", ["", "   ", "略", "略。", "TODO", "todo:", "待补充",
                                  "无", "同上", "N/A", "已完成", "完成！"])
def test_placeholder_answers_fail_without_llm_call(junk):
    """空/纯占位符 → 确定性判负（不烧 LLM 调用），且短答案通道不被钻空子。"""
    import core.multi_agent_v2.agents.react_core as _rc

    called = []

    async def _chat(messages, **kw):        # pragma: no cover - 不该被调用
        called.append(1)
        raise AssertionError("占位符不该送到验收员")

    r = MagicMock()
    r.is_available.return_value = True
    r.model = "mock"
    r.chat = _chat
    # 2026-12-10: 质检经 quality_agent.get_llm_router 路由（架构 Item 5），
    # 双目标同 patch 才拦得住 QC 调用（llm_backend 目标留给主循环 LLM）。
    with patch("core.engine.llm_backend.get_llm_router", return_value=r), \
         patch("core.multi_agent_v2.agents.quality_agent.get_llm_router",
               return_value=r):
        out = asyncio.run(_rc._ai_quality_check(junk, task=TASK))
    assert out, f"占位符 {junk!r} 被放行"
    assert called == [], f"占位符 {junk!r} 不该发起 LLM 调用"


@pytest.mark.parametrize("text", [
    "无符号整数溢出会导致结果错乱",
    "元素顺序不能打乱",
    "完了之后要跑一遍自测",
])
def test_normal_short_sentence_not_mistaken_for_placeholder(text):
    """负向对照：以「无/完」开头、含占位词的正常短句不能被当占位符。"""
    import core.multi_agent_v2.agents.react_core as _rc
    assert _rc._is_placeholder_answer(text) is False


@pytest.mark.asyncio
async def test_short_on_topic_answer_completes_in_loop(tmp_path, monkeypatch):
    """循环级：短答案 + 验收 PASS → 正常完成（不再被 20 字门槛打死）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, qc, prompts = await _run_case(tmp_path, "等于 5", "PASS")
    assert qc >= 1, "短答案应被验收（而不是本地直接判负）"
    assert res["success"] is True, f"短但正确的答案被误杀: exit={res['exit_reason']}"


# ── 5. 验收结论落账本 ────────────────────────────────────────────────────

def _entry_content(call):
    """append_entry(user_id, session_id, role, content, ...) —— content 是第 4 个位置参数。"""
    if len(call.args) >= 4:
        return call.args[3]
    return call.kwargs.get("content", "")


@pytest.mark.asyncio
async def test_failed_quality_verdict_recorded_in_ledger(tmp_path, monkeypatch):
    """催满仍不过 → 账本要留一条 quality_gate 失败记录（含判词）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    with patch("core.memory.conversation_ledger.append_entry") as append:
        res, _qc, _p = await _run_case(tmp_path, BAD, "FAIL 输出仅为占位符")
    assert res["exit_reason"] == "quality_check_failed"
    gate_calls = [c for c in append.call_args_list
                  if c.kwargs.get("tool") == "quality_gate"]
    assert gate_calls, f"账本没有 quality_gate 记录: {append.call_args_list}"
    last = gate_calls[-1]
    assert last.kwargs.get("tool_success") is False
    assert "占位符" in _entry_content(last), "判词没进账本"


@pytest.mark.asyncio
async def test_clean_pass_does_not_spam_ledger(tmp_path, monkeypatch):
    """一次就过的验收不写账本（只有催改过/失败才留痕，别把账本刷满）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    with patch("core.memory.conversation_ledger.append_entry") as append:
        res, _qc, _p = await _run_case(tmp_path, GOOD, "PASS")
    assert res["success"] is True
    gate_calls = [c for c in append.call_args_list
                  if c.kwargs.get("tool") == "quality_gate"]
    assert gate_calls == [], f"干净通过不该留质检账本行: {gate_calls}"


# ── 6. stall guard 收下的正文不许绕过质检（2026-11-09 四轮）──────────────

LONG_OFF_TOPIC = (
    "今天天气不错，适合出去散步，顺便看看附近有没有咖啡店。"
    "路上还遇到几个老朋友，聊了聊最近的工作和生活，大家都挺忙的。"
    "说到忙，最近项目进度有点紧，不过总体还算顺利，回头再慢慢整理。"
    "总之今天过得很充实，心情也很好，希望明天也是这样的好天气。"
)

_READONLY_TASK = "讲一下 python 里 list 和 tuple 的区别"


def _readonly_stall_cmds(src_path):
    """只读剧本：先真读一次文件（满足 `_readonly_answer_ready` 的证据要求），
    之后一直只给正文、不写任何交付物 → stall guard 走 accept 分支收下正文。"""
    return [_tc("read_file", {"path": str(src_path)})] + [LONG_OFF_TOPIC] * 10


@pytest.mark.asyncio
async def test_stall_accepted_readonly_answer_still_audited(tmp_path, monkeypatch):
    """只读子代理零交付 + stall guard 收下正文 → 仍必须过质检门。

    旧实现 accept 分支直接 `break`，轮末质检块根本没跑到 —— 这条侧门让
    "读了一遍文件 + 一段答非所问的 200 字"直接 `completed_with_answer` 假完成。
    """
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    src = tmp_path / "notes.md"
    src.write_text("# notes\n\nsome content\n", encoding="utf-8")

    res, qc, _ = await _run_case(
        tmp_path, LONG_OFF_TOPIC, "FAIL 答非所问，与 list/tuple 无关",
        max_rounds=8, task=_READONLY_TASK,
        cmds=_readonly_stall_cmds(src),
        run_kwargs={"is_subagent": True, "disallowed_tools": ["write_file"]},
    )

    assert qc >= 1, "stall 收下的正文没进质检 —— 侧门没堵上"
    assert res["exit_reason"] == "quality_check_failed", \
        f"stall 收下的跑题正文被放行: {res['exit_reason']!r}"
    assert res["success"] is False


@pytest.mark.asyncio
async def test_stall_accepted_readonly_good_answer_completes(tmp_path, monkeypatch):
    """负向对照：同一条 stall 收尾路径，正文过得去 → 正常完成（别一刀切判死）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    src = tmp_path / "notes.md"
    src.write_text("# notes\n\nsome content\n", encoding="utf-8")

    res, qc, _ = await _run_case(
        tmp_path, LONG_OFF_TOPIC, "PASS",
        max_rounds=8, task=_READONLY_TASK,
        cmds=_readonly_stall_cmds(src),
        run_kwargs={"is_subagent": True, "disallowed_tools": ["write_file"]},
    )

    assert qc >= 1
    assert res["exit_reason"] == "completed_with_answer", \
        f"能过验收的正文被误杀: {res['exit_reason']!r}"
    assert res["success"] is True
