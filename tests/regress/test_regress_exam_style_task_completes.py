"""回归守卫: 「考题式」任务能一条链跑完并被判成功（端到端，不依赖真 LLM）

2026-11-10 小雷考题（terminal-bench 6 题）复盘：小雷在 01/02/03 上实际都做对了，
但收尾被判失败，卡点全在"验收口径"上：
  ① 输出被截断 → 看不到 `1 passed`（tool_result）
  ② 跑的是封装批改脚本 `bash check_0X.sh` → 契约门判"没跑 pytest"（completion_contract）
  ③ 同一份运行 → 验证器证据门又说"未运行验证器"（verify_claim）
  ④ 正文没贴日志 → 质检员判 FAIL（react_core quality gate）

本文件把四段拼起来，用**真 run_react + 真工具 + 脚本化 router**跑一遍：
  写答案 → execute_shell(bash check_01_xxx.sh, mode=local)（脚本内部输出 pytest 风格）
  → 纯文本收尾
并断言：success=True、退出原因是成功族、质检只烧 1 次、正文保留。
任何一环回退（截断吃掉 summary / 契约门不认封装脚本 / 证据门不认 /
质检不看账本），这条用例就会红。
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

# 脚本名故意用真实考题的形态（check_01_xxx.sh）：
# 旧 verify_claim._VERIFIER_CMD_RE 只认光秃秃的 `check.sh`，带后缀就认不出
# → 验证器证据门报"未运行验证器"。这是 2026-11-10 真跑的同一坑。
CHECK_NAME = "check_01_sha-puzzle.sh"

TASK = ("目录里是一道终端题。按题目要求完成，答案写到 solution.txt；"
        f"最后运行 bash {CHECK_NAME}，pytest 全绿才算过关。")

@pytest.fixture
def clean_work():
    """工作目录，路径里**不含** `pytest` 字样。

    硬约束：`_test_family` 认 pytest 时看的是命令整串（含路径），
    pytest 自带的 `tmp_path` 形如 `/…/pytest-of-Admin/pytest-327/test_x0/`，
    旧实现用裸子串判定 → 任何 `bash <tmp>/check.sh` 都会被认成"跑了 pytest"，
    本用例就会在**没有修复**的旧代码上假通过。用干净目录才能验证 ⑤b 真修好了。
    """
    # 用 realpath 后的系统临时目录：`/var/folders/...` 会被写保护当"系统目录"拒写，
    # `/private/var/folders/...` 才是 pytest tmp_path 实际用的那条路（可写）。
    d = tempfile.mkdtemp(prefix="xlg_e2e_",
                         dir=os.path.realpath(tempfile.gettempdir()))
    yield d
    shutil.rmtree(d, ignore_errors=True)


ANSWER = ("已完成 sha-puzzle：content = 'thirty eleven nine'，"
          "首字母拼出 thirty eleven nine，sha1 中 a-f 字母数 7 与单词值一致。"
          f"已运行批改脚本 {CHECK_NAME}，pytest 1 passed，全部通过。")


def _tc(name, args):
    return json.dumps({"type": "function",
                       "function": {"name": name, "arguments": args}},
                      ensure_ascii=False)


def _write_check_sh(dirpath: str) -> str:
    """落一个"批改脚本"：内部跑 pytest 风格输出，退出 0。"""
    p = os.path.join(dirpath, CHECK_NAME)
    # 6k 字符噪音让输出**真的走截断分支**（> bound_result 预算），
    # 末尾 summary 供端到端断言"质检员看得到 1 passed"。
    # 注意：summary 在末尾时旧 60/40 尾部裁也能留下它 —— ⑤a 的判别不靠本用例，
    # 由 test_regress_truncate_keeps_test_summary（旧代码直接 ImportError 红）钉住。
    with open(p, "w", encoding="utf-8") as f:
        f.write(
            "#!/bin/bash\n"
            "echo '============================= test session starts =============================='\n"
            "echo 'collected 1 item'\n"
            "echo 'tests/test_outputs.py .                                                  [100%]'\n"
            "printf 'x%.0s' $(seq 1 6000)\n"
            "echo ''\n"
            "echo '1 passed in 0.02s'\n"
            "exit 0\n"
        )
    return p


def _is_quality_request(messages):
    from core.multi_agent_v2.agents.react_core import QUALITY_PROMPT_MARKER
    return (isinstance(messages, list) and len(messages) == 1
            and QUALITY_PROMPT_MARKER in str((messages[0] or {}).get("content", "")))


@pytest.mark.asyncio
async def test_exam_style_task_completes(clean_work, monkeypatch):
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")

    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    import core.multi_agent_v2.tools.tool_registry as _tr
    from core.engine.llm_backend import LLMResponse, _StreamReply
    from core.multi_agent_v2.agents.tool_cache import get_tool_cache
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, _SANDBOX_TOOL_DEFS

    work = clean_work
    solution = os.path.join(work, "solution.txt")
    check = _write_check_sh(work)

    cmds = [
        _tc("write_file", {"path": solution, "content": "thirty eleven nine\n"}),
        _tc("execute_shell", {"command": f"bash {check}", "mode": "local",
                              "timeout": 60}),
    ] + [ANSWER] * 8

    calls = {"quality": 0, "prompts": []}
    it = iter(cmds)

    def _next_text():
        try:
            return next(it)
        except StopIteration:
            return ANSWER

    def _route(messages, **_kw):
        if _is_quality_request(messages):
            calls["quality"] += 1
            calls["prompts"].append(str((messages[0] or {}).get("content", "")))
            return LLMResponse(content="PASS", tool_calls=None)
        return LLMResponse(content=_next_text(), tool_calls=None)

    async def _route_async(messages, **kw):
        return _route(messages, **kw)

    async def _route_stream(messages, **kw):
        if _is_quality_request(messages):
            calls["quality"] += 1
            calls["prompts"].append(str((messages[0] or {}).get("content", "")))
            r = _StreamReply("PASS")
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
    get_clarification_service().set_permission_ask_callback(lambda q: asyncio.sleep(0, result="allow"), requires_tty=False)

    with patch.object(_tr, "get_tool_registry", return_value=reg), \
         patch.object(_lb, "get_llm_router", return_value=router), \
         patch.object(_rc.ReActCoreMiddleware, "on_start", new=AsyncMock()):
        _rc.ReActCoreMiddleware.on_start.side_effect = lambda c: setattr(
            c, "_tool_cache", list(reg._tools.values())) or None
        res = await _rc.run_react(TASK, max_rounds=8)

    get_clarification_service().set_permission_ask_callback(None)

    # ① 整体：必须判成功，且不是假完成（退出原因是成功族）
    assert res["success"] is True, \
        f"考题式任务被误判失败: exit={res['exit_reason']} diag={res.get('diagnostic')}"
    assert res["exit_reason"] in (
        "completed_with_answer", "deliverable_complete", "plan_completed"), \
        res["exit_reason"]

    # ② 质检只烧 1 次（验证门优先的既有口径不变）
    assert calls["quality"] == 1, f"通过场景质检应只审 1 次，实际 {calls['quality']}"

    # ③ 质检员必须看得到账本里的验证器事实（否则又会因"没贴日志"判 FAIL）
    assert calls["prompts"], "质检没被调用"
    assert "<本会话验证器事实>" in calls["prompts"][0], \
        "质检 prompt 缺验证器事实段落（⑤b 的核心修复被回退）"
    assert "1 passed" in calls["prompts"][0], "事实段落里必须带 pytest summary"

    # ④ 交付物真的落盘了
    assert os.path.exists(solution)


@pytest.mark.asyncio
async def test_exam_style_task_still_blocks_without_verifier(clean_work, monkeypatch):
    """反向对照：同一任务**不跑**批改脚本，只在正文里吹"pytest 全绿" → 必须拦。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")

    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    import core.multi_agent_v2.tools.tool_registry as _tr
    from core.engine.llm_backend import LLMResponse, _StreamReply
    from core.multi_agent_v2.agents.tool_cache import get_tool_cache
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, _SANDBOX_TOOL_DEFS

    work = clean_work
    solution = os.path.join(work, "solution.txt")
    cmds = [_tc("write_file", {"path": solution, "content": "x\n"})] + [ANSWER] * 8

    it = iter(cmds)

    def _next_text():
        try:
            return next(it)
        except StopIteration:
            return ANSWER

    def _route(messages, **_kw):
        if _is_quality_request(messages):
            return LLMResponse(content="FAIL: 没跑批改脚本就声称全绿", tool_calls=None)
        return LLMResponse(content=_next_text(), tool_calls=None)

    async def _route_async(messages, **kw):
        return _route(messages, **kw)

    async def _route_stream(messages, **kw):
        if _is_quality_request(messages):
            r = _StreamReply("FAIL: 没跑批改脚本就声称全绿")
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
        side_effect=lambda m, **k: LLMResponse(content="FAIL", truncated=False))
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
    get_clarification_service().set_permission_ask_callback(lambda q: asyncio.sleep(0, result="allow"), requires_tty=False)

    with patch.object(_tr, "get_tool_registry", return_value=reg), \
         patch.object(_lb, "get_llm_router", return_value=router), \
         patch.object(_rc.ReActCoreMiddleware, "on_start", new=AsyncMock()):
        _rc.ReActCoreMiddleware.on_start.side_effect = lambda c: setattr(
            c, "_tool_cache", list(reg._tools.values())) or None
        res = await _rc.run_react(TASK, max_rounds=8)

    get_clarification_service().set_permission_ask_callback(None)

    assert res["success"] is False, \
        f"没跑验证器却声称全绿，不能判成功 (exit={res['exit_reason']})"
