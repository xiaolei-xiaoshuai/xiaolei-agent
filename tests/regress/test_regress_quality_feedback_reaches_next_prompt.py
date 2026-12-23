"""回归守卫：质检打回的判词必须真进模型下一轮 prompt（反馈断链修复）。

来源：2026-11-20 超级玛丽「游戏对象」现场（XIAOLEI_QUALITY_GATE=1 真机编排,
会话 bd329a16 的 866 行终端日志）。

根因：`_audit_answer_quality` 的「未耗尽」分支把质检判词写进
`ctx._quality_last_feedback` —— 全仓零消费者的死变量（注释还谎称
「模型下轮会看到提示自行修正」）。模型被 continue 进下一轮但拿不到任何
改的线索 → 盲跑、重复几乎相同的正文 → 三连 FAIL（"输出只是询问用户选方案"
×3 逐字雷同）耗尽 3 次预算 → exit_reason=quality_check_failed → DAG 节点
失败 → 下游 集成 全 skip（4/6 done）。

修法（react_core._audit_answer_quality 未耗尽分支）：判词追加进
`ctx.forced_instructions`（既有打回通道）→ `on_llm_invoke` 下一次 LLM 调用
注入 system（:4110）+ user（:4248）→ 下一轮模型**真看到**「上轮质检判了什么、
针对什么改」。

本守卫钉住：
  1. 循环级：QC FAIL（未耗尽）之后，下一次主循环 LLM prompt（非质检请求）
     必须含判词 + 「交付验收打回」标记 —— 这是"唤醒带理由"的核心断言；
  2. 结果口径不变：三连 FAIL 仍 exit_reason=quality_check_failed / success=False
     （修反馈不断预算，预算耗尽照旧如实失败）；
  3. PASS 场景零副作用：好正文正常完成，主循环 prompt 里不许出现打回标记；
  4. 源码守卫：旧「仅诊断，不强制注入」措辞不许回来（它正是断链的遮羞布）。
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

# 判词核心子串（断言用它，避开 FAIL: 前缀/截断边界）
VERDICT_CORE = "输出只是询问用户选方案，没有实质交付"
QUALITY_REPLY = "FAIL 输出只是询问用户选方案，没有实质交付"


def _tc(name, args):
    return json.dumps({"type": "function",
                       "function": {"name": name, "arguments": args}},
                      ensure_ascii=False)


def _is_quality_request(messages):
    """与 `_ai_quality_check` 发的 prompt 对齐：单条 user 消息 + 模块级标记。"""
    from core.multi_agent_v2.agents.react_core import QUALITY_PROMPT_MARKER
    return (isinstance(messages, list) and len(messages) == 1
            and QUALITY_PROMPT_MARKER in str((messages[0] or {}).get("content", "")))


def _serialize(messages):
    return json.dumps(messages, ensure_ascii=False, default=str)


async def _run_case_capture(tmp_path, final_text, quality_reply, max_rounds=8,
                            task=TASK, cmds=None):
    """真 run_react + 真工具 + 脚本化 router；**按调用顺序**记录每次 LLM 请求
    （质检/主循环）的消息快照。

    返回 (result, seq)；seq = [(is_quality, serialized_messages), ...]。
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

    seq = []
    it = iter(cmds)

    def _next_text():
        try:
            return next(it)
        except StopIteration:
            return final_text

    def _route(messages, **_kw):
        seq.append((_is_quality_request(messages), _serialize(messages)))
        if _is_quality_request(messages):
            return LLMResponse(content=quality_reply, tool_calls=None)
        # 2026-12-10: 辅助单消息请求（如 spec 验收准则抽取器）不消耗脚本，
        # 避免其抢走主循环脚本入口导致写文件指令错位（missing_deliverable 假红）。
        if len(messages) == 1:
            return LLMResponse(content="", tool_calls=None)
        return LLMResponse(content=_next_text(), tool_calls=None)

    async def _route_async(messages, **kw):
        return _route(messages, **kw)

    async def _route_stream(messages, **kw):
        seq.append((_is_quality_request(messages), _serialize(messages)))
        if _is_quality_request(messages):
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
        res = await _rc.run_react(task, max_rounds=max_rounds)

    get_clarification_service().set_permission_ask_callback(None, requires_tty=False)
    return res, seq


def _first_quality_index(seq):
    for i, (is_q, _t) in enumerate(seq):
        if is_q:
            return i
    return -1


# ── 1. 核心：判词必须真进下一轮主循环 prompt ─────────────────────────────


@pytest.mark.asyncio
async def test_qc_verdict_reaches_next_round_prompt(tmp_path, monkeypatch):
    """QC FAIL（未耗尽）后，下一次主循环 LLM 请求必须携带判词 —— 唤醒带理由。

    旧实现（_quality_last_feedback 死变量）下本断言必红：主循环 prompt
    里找不到任何判词，模型盲跑下一轮。
    """
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, seq = await _run_case_capture(tmp_path, BAD, QUALITY_REPLY)

    qi = _first_quality_index(seq)
    assert qi >= 0, "质检 LLM 一次都没被调用 —— 门没触发"
    later_main = [t for (is_q, t) in seq[qi + 1:] if not is_q]
    assert later_main, "第一次 QC FAIL 之后没有主循环 LLM 调用（循环没继续?）"
    hit = [t for t in later_main if VERDICT_CORE in t]
    assert hit, (
        "判词没进后续任何主循环 prompt —— 反馈断链复现。\n"
        f"首次质检后共 {len(later_main)} 次主循环调用，均不含 {VERDICT_CORE!r}"
    )
    assert "交付验收打回" in hit[0], "判词进了 prompt 但没带打回语义标记"


@pytest.mark.asyncio
async def test_qc_budget_semantics_unchanged(tmp_path, monkeypatch):
    """修反馈不断预算：三连 FAIL 仍 1 初审 + 2 催改 = 3 次，耗尽如实失败。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, seq = await _run_case_capture(tmp_path, BAD, QUALITY_REPLY)
    qc_count = sum(1 for (is_q, _t) in seq if is_q)
    assert qc_count == 3, f"审 {qc_count} 次，预期 3 次（初审 + 2 次催改）"
    assert res["exit_reason"] == "quality_check_failed", res["exit_reason"]
    assert res["success"] is False, "空壳正文不得假完成"


# ── 2. 负向对照：好正文不许被误伤 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_good_answer_no_rework_marker(tmp_path, monkeypatch):
    """PASS 正常完成，且全程主循环 prompt 不得出现打回标记（零误杀）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, seq = await _run_case_capture(tmp_path, GOOD, "PASS")
    assert res["success"] is True, f"好正文被误杀: exit={res['exit_reason']}"
    main_texts = [t for (is_q, t) in seq if not is_q]
    assert main_texts, "主循环一次 LLM 都没调?"
    assert not any("交付验收打回" in t for t in main_texts), (
        "PASS 场景主循环 prompt 里出现了打回标记 —— forced_instructions 误注入"
    )


# ── 3. 源码守卫：断链遮羞布措辞不许回来 ─────────────────────────────────


def test_react_core_no_diagnosis_only_wording():
    """旧注释「仅诊断，不强制注入」是断链的遮羞布 —— 不许回来。

    判词要么进 forced_instructions（下一轮真看到），要么有消费者；
    「只写死变量 + 注释声称模型会看到」的组合被本守卫永久封死。
    """
    src_path = os.path.join(REPO, "core", "multi_agent_v2", "agents", "react_core.py")
    src = open(src_path, encoding="utf-8").read()
    # 只钉「质检未通过（仅诊断，不强制注入）」这一组合 —— 断链分支的签名。
    # 「仅诊断，不强制注入」在只读 agent 文本交付分支是合法用法（那个分支
    # 真的只做诊断），全库禁词会误杀。
    assert "质检未通过（仅诊断，不强制注入）" not in src, (
        "质检分支「仅诊断，不强制注入」措辞回归 —— 判词再次变成死变量"
    )
    # 未耗尽分支必须把判词写进 forced_instructions（打回通道的单一事实源）。
    # _audit_answer_quality 是 run_react 内嵌套函数，取不了源码对象 → 按正文
    # 窗口断言：死变量赋值点之后 1500 字内必须有 forced_instructions 注入。
    marker = "ctx._quality_last_feedback = str(_feedback)"
    assert marker in src, "判词落点消失 —— _audit_answer_quality 未耗尽分支被改面目全非?"
    idx = src.index(marker)
    window = src[idx: idx + 1500]
    assert "forced_instructions" in window, (
        "判词写进 _quality_last_feedback 后没有注入 forced_instructions —— 反馈断链复现"
    )
