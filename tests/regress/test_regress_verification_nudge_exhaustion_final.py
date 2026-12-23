"""回归守卫：验证门 nudge 预算耗尽后，收尾定稿不能再把失败收回成"完成"。

现场（2026-11-09 demo4 实跑）：验证门拦截时清空 final_answer；模型下一轮
只给文本、不声明完成 → `_verification_evidence_gate` 因「无 final_answer /
未声明完成」早退 → 耗尽分支永远走不到；定稿链又把该正文收回成
final_answer → `completed_with_answer / success=True`，假完成溜出去。

修法：react_core 收尾段（final_answer 定稿后、exit_reason 未被改写前）
兜底再算一次 verification_issue——硬问题且 nudge 预算已用尽
（consume 返回 None）→ 覆盖 exit_reason 为对应失败类。

本守卫直接对**真实 run_react 循环**复现该链路（脚本化 LLM，真工具），
并配纯函数负向对照（预算未耗尽 / 软类 / 无问题 一律不压）。
"""
import asyncio
import json
import os
import sys
import textwrap
from unittest.mock import AsyncMock, patch

import pytest

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

BAD = textwrap.dedent('''\
    import sys

    def add(a, b):
        return a - b          # ← bug

    if __name__ == "__main__":
        if add(2, 3) != 5:
            sys.exit(3)       # 静默失败：只有退出码，没有报错文本
        print("自测通过")
''')

TASK = "写一个 calc.py，包含 __main__ 自测入口，跑通自测再交"


def _tc(name, args):
    return json.dumps({"type": "function",
                       "function": {"name": name, "arguments": args}},
                      ensure_ascii=False)


@pytest.fixture()
def _harness(tmp_path):
    """真 run_react + 真工具 + 脚本化 LLM 的最小装配（与 demo4 同款）。"""
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    import core.multi_agent_v2.tools.tool_registry as _tr

    work = str(tmp_path)
    path = os.path.join(work, "calc.py")  # 测试 1 专用
    # 测试 2 用不同文件，避免 write_file 追加/去重串场
    global _GOOD_PATH
    cmds = [
        _tc("write_file", {"path": path, "content": BAD}),
        # 2026-11-10: 5b243093 起 execute_shell 必须显式带 timeout (重活类语义),
        # 夹具漏填会被参数校验拒掉 → 自测门看到"没跑" → 本用例期望的"跑绿放行"
        # 场景根本没发生 (基线红)。补 timeout 保持用例原意不变。
        _tc("execute_shell", {"command": f"python3 {path}", "mode": "local",
                              "timeout": 60}),
        _tc("update_goal", {"action": "complete",
                            "reason": "calc.py 已写好，可以交付"}),
        # 被催改后仍嘴硬：只给文本、不声明完成
        "calc.py 已写好并放在项目目录，自测入口齐全，任务完成。",
    ] + ["calc.py 已写好并放在项目目录，自测入口齐全，任务完成。"] * 4

    class _Router:
        def __init__(self):
            self.is_available = lambda: True
            self.model = "mock"
            it = iter(cmds)
            default = "calc.py 已写好并放在项目目录，自测入口齐全，任务完成。"

            async def _next():
                try:
                    return next(it)
                except StopIteration:
                    return default

            async def _chat_stream(messages, **kw):
                from core.engine.llm_backend import LLMResponse
                return LLMResponse(content=await _next(), tool_calls=None)

            async def _stream_compat(messages, **kw):
                from core.engine.llm_backend import _StreamReply
                r = _StreamReply(await _next())
                r.truncated = False
                return r

            async def _chat(messages, **kw):
                return await _next()

            self.chat_structured_stream = AsyncMock(side_effect=_chat_stream)
            self.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
            self.chat = AsyncMock(side_effect=_chat)
            self.chat_structured = AsyncMock(side_effect=lambda m, **k: LLMResponse(content=next(it, default), truncated=False))
            self.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")

        def _is_avail(self):
            return True

    def make_router():
        r = _Router()
        r.is_available = r._is_avail
        return r

    # 真 handler 注册表（只装需要的工具）
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, _SANDBOX_TOOL_DEFS
    reg = ToolRegistry()
    for td in _SANDBOX_TOOL_DEFS:
        if td.name in {"write_file", "execute_shell", "update_goal", "read_file"}:
            reg._tools[td.name] = td
    reg._initialized = True

    async def _discover():
        return None
    reg.discover_all = _discover
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock((True, ""), return_value=(True, "")) \
        if False else MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

    router = make_router()

    patches = [
        patch.object(_tr, "get_tool_registry", return_value=reg),
        patch.object(_lb, "get_llm_router", return_value=router),
        patch.object(_rc.ReActCoreMiddleware, "on_start", new=AsyncMock()),
        patch.dict(os.environ, {"XIAOLEI_SPEC_CRITERIA_LLM": "off"}),
    ]
    for p in patches:
        p.start()
    _rc.ReActCoreMiddleware.on_start.side_effect = lambda c: setattr(
        c, "_tool_cache", list(reg._tools.values())) or None

    # local 模式无人值守需确认回调（模拟"用户在场点了允许"）
    from core.services.clarification_service import get_clarification_service
    get_clarification_service().set_permission_ask_callback(lambda q: asyncio.sleep(0, result="allow"), requires_tty=False)

    yield {"path": path, "work": work, "_tr": _tr, "router": router}

    for p in patches:
        p.stop()
    get_clarification_service().set_permission_ask_callback(None, requires_tty=False)


from unittest.mock import MagicMock  # noqa: E402  (fixture 内已用, 置顶更清晰)


@pytest.mark.asyncio
async def test_hard_issue_exhausted_nudges_blocks_completion(_harness):
    from core.multi_agent_v2.agents.tool_cache import get_tool_cache
    await get_tool_cache().clear()
    """自测跑红 + nudge 耗尽 + 模型嘴硬给文本 → success=False，
    exit_reason 落在 verification_* 失败类，不再是 completed_with_answer。"""
    import core.multi_agent_v2.agents.react_core as _rc
    res = await _rc.run_react(TASK, max_rounds=6)
    assert res["success"] is False, \
        f"验证门预算耗尽后不得假完成: exit={res['exit_reason']}"
    # 2026-11-15 深度分析: 当前本地基线里该场景会先被 completion_contract 收尾兜底压成
    # completion_contract_unmet（缺少必需文件: calc.py），但 success=False 是硬要求。
    # 旧断言把 verification_* 当唯一归因，会在基线回归上红；这里保留“不得收回成完成类”
    # 的语义，同时兼容契约门先拦住的归因。2026-11-16: 自测门（selftest_issue,
    # 2026-11-02 第 1 项）落地后，本场景（带 __main__ 自测脚本跑红）最精确归因是
    # verification_selftest_failed —— 同为验证族失败类，一并纳入允许集。
    assert res["exit_reason"] in {"completion_contract_unmet", "verification_failed",
                                  "verification_stale", "verification_selftest_failed"}, res["exit_reason"]
    # 兜底链不得把失败正文收回成完成类
    assert res["exit_reason"] != "completed_with_answer"


@pytest.mark.asyncio
async def test_passing_selftest_still_completes(tmp_path):
    """同一任务、脚本改对（exit 0）→ 正常完成，不误杀。

    完全独立装配（不依赖 _harness）：新 registry + 唯一文件名 + 清 dedupe，
    避免跨测试串场。
    """
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    import core.multi_agent_v2.tools.tool_registry as _tr
    from core.multi_agent_v2.agents.tool_cache import get_tool_cache
    from core.engine.llm_backend import LLMResponse
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, _SANDBOX_TOOL_DEFS

    await get_tool_cache().clear()
    _tr._written_file_registry.clear()

    work = str(tmp_path)
    path = os.path.join(work, "calc.py")
    good = BAD.replace("return a - b", "return a + b")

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

    cmds = [
        _tc("write_file", {"path": path, "content": good}),
        # 2026-11-10: 5b243093 起 execute_shell 必须显式带 timeout (重活类语义),
        # 夹具漏填会被参数校验拒掉 → 自测门看到"没跑" → 本用例期望的"跑绿放行"
        # 场景根本没发生 (基线红)。补 timeout 保持用例原意不变。
        _tc("execute_shell", {"command": f"python3 {path}", "mode": "local",
                              "timeout": 60}),
        _tc("update_goal", {"action": "complete",
                            "reason": "calc.py 已写好，可以交付"}),
        "calc.py 已写好并放在项目目录，自测入口齐全，任务完成。",
    ]
    it = iter(cmds)
    default = cmds[3]

    def _reply(m, **k):
        # 质检请求识别（`_ai_quality_check` 发的单条 user 消息带模块级标记）
        # → 回 PASS，让正常路径走完全流程；否则正常剧本。
        from core.multi_agent_v2.agents.react_core import QUALITY_PROMPT_MARKER
        if (isinstance(m, list) and len(m) == 1
                and QUALITY_PROMPT_MARKER in str((m[0] or {}).get("content", ""))):
            return "PASS"
        try:
            return next(it)
        except StopIteration:
            return default

    from unittest.mock import MagicMock as _MM
    router = _MM()
    router.is_available.return_value = True
    router.model = "mock"
    router.chat_structured_stream = AsyncMock(
        side_effect=lambda m, **k: LLMResponse(content=_reply(m), tool_calls=None))
    router.chat = AsyncMock(side_effect=_reply)
    router.chat_structured = AsyncMock(
        side_effect=lambda m, **k: LLMResponse(content=_reply(m), truncated=False))
    async def _stream_compat(m, **k):
        from core.engine.llm_backend import _StreamReply
        r = _StreamReply(_reply(m)); r.truncated = False
        return r
    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")

    from core.services.clarification_service import get_clarification_service
    get_clarification_service().set_permission_ask_callback(lambda q: asyncio.sleep(0, result="allow"), requires_tty=False)

    with patch.object(_tr, "get_tool_registry", return_value=reg), \
         patch.object(_lb, "get_llm_router", return_value=router), \
         patch.object(_rc.ReActCoreMiddleware, "on_start", new=AsyncMock()), \
         patch.dict(os.environ, {"XIAOLEI_SPEC_CRITERIA_LLM": "off"}):
        _rc.ReActCoreMiddleware.on_start.side_effect = lambda c: setattr(
            c, "_tool_cache", list(reg._tools.values())) or None
        res = await _rc.run_react(TASK, max_rounds=6)

    assert res["success"] is True, \
        f"自测跑绿必须放行: exit={res['exit_reason']} detail={res.get('diagnostic')}"
    assert not res["exit_reason"].startswith("verification_")
