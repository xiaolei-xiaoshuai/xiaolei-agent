"""端到端测试: 续接重复读回执不会被 agent 泛化成"工具通道故障" (oil-pipe 900de45f).

## 真实现场

agent 在续接任务里反复读同一批断点文件 (task.md / facts.json)，同段第>=3次读
命中 `read_file` 的短路分支，旧回执字面量是"本次**不再附正文**"。agent 把这句
局部去重提示泛化成"所有工具回执都被压成成功、看不到正文"，然后陷入抛方案循环。

## 本测试覆盖的链路

真 run_react + 真 read_file 工具 + 脚本化 router:
  轮1 read_file(同一文件) → 轮2 read_file(同一文件) → 轮3 read_file(同一文件, 命中短路)
  → 轮4  router 收到含第3次回执的上下文, 给最终答复

断言:
  1. router 实际收到的工具结果里, 第3次回执不含"不再附正文"、含"工具通道正常";
  2. 第3次回执仍带存档路径; 2026-12-21 语义换防: 主树 2650ba2e 废止第3次短路后
     重复读一律附全文, 故第3次同样必须附真实正文 (旧断言"不重附全文"已翻转);
  3. 全程读到的是同一会话同一段 (真的命中了重复读分支, 不是从没触发)。
"""
import asyncio
import os
import shutil
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

FINAL = ("已完成断点核对: task.md 的正文已在前文给出, 本段是去重占位; "
         "需要其他段用 offset 读取, 无需重读本段。")


def _tc(name, args):
    import json
    return json.dumps({"type": "function",
                       "function": {"name": name, "arguments": args}},
                      ensure_ascii=False)


@pytest.fixture
def clean_work():
    d = tempfile.mkdtemp(prefix="xl_e2e_repeat_",
                         dir=os.path.realpath(tempfile.gettempdir()))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _is_quality_request(messages):
    from core.multi_agent_v2.agents.react_core import QUALITY_PROMPT_MARKER
    return (isinstance(messages, list) and len(messages) == 1
            and QUALITY_PROMPT_MARKER in str((messages[0] or {}).get("content", "")))


@pytest.mark.asyncio
async def test_e2e_repeat_read_receipt_no_channel_failure_claim(clean_work, monkeypatch):
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")

    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    import core.multi_agent_v2.tools.tool_registry as _tr
    from core.engine.llm_backend import LLMResponse, _StreamReply
    from core.multi_agent_v2.agents.tool_cache import get_tool_cache
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, _SANDBOX_TOOL_DEFS

    task_md = os.path.join(clean_work, "task.md")
    with open(task_md, "w", encoding="utf-8") as f:
        f.write("# 原任务\n打开 oil-pipe 项目的前后端与所有端口。\n")

    SID = "e2e-repeat-read-sid"
    cmds = [_tc("read_file", {"path": task_md}) for _ in range(3)] + [FINAL] * 8
    it = iter(cmds)
    seen = []
    n = {"round": 0}

    def _next():
        try:
            return next(it)
        except StopIteration:
            return FINAL

    def _observe(messages):
        """两条路由路径都走这里观察上下文, 否则 stream 路径会漏记。"""
        n["round"] += 1
        seen.append(str(messages))

    def _route(messages, **_kw):
        _observe(messages)
        if _is_quality_request(messages):
            return LLMResponse(content="PASS", tool_calls=None)
        return LLMResponse(content=_next(), tool_calls=None)

    async def _route_async(messages, **kw):
        return _route(messages, **kw)

    async def _route_stream(messages, **kw):
        _observe(messages)
        if _is_quality_request(messages):
            r = _StreamReply("PASS")
        else:
            r = _StreamReply(_next())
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
        if td.name in {"read_file", "write_file", "execute_shell", "update_goal"}:
            reg._tools[td.name] = td
    reg._initialized = True

    async def _discover():
        return None

    reg.discover_all = _discover
    reg.get_handler = lambda name: reg._tools[name].handler if name in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

    _tr._written_file_registry.clear()
    await get_tool_cache().clear()

    from core.services.clarification_service import get_clarification_service
    get_clarification_service().set_permission_ask_callback(
        lambda q: asyncio.sleep(0, result="allow"), requires_tty=False)

    try:
        with patch.object(_tr, "get_tool_registry", return_value=reg), \
             patch.object(_lb, "get_llm_router", return_value=router), \
             patch.object(_rc.ReActCoreMiddleware, "on_start", new=AsyncMock()):
            _rc.ReActCoreMiddleware.on_start.side_effect = lambda c: setattr(
                c, "_tool_cache", list(reg._tools.values())) or None
            res = await _rc.run_react(
                "续接: 反复核对 task.md 断点后总结", max_rounds=6, session_id=SID)
    finally:
        get_clarification_service().set_permission_ask_callback(None)

    # ① run_react 整条链跑通, 能正常收尾 (端到端不崩)
    assert n["round"] >= 3, f"没跑够轮次: rounds={n['round']}"
    # 反复读同一文件的探查型任务走 idle 收尾, 答复在 answer 字段 (真实形态)
    assert res.get("answer") or res.get("final_answer"), (
        f"没有最终答复: exit={res.get('exit_reason')}")

    # ② 真 run_react 全链路没把诱导性措辞塞回上下文
    all_seen = "\n".join(seen)
    assert "不再附正文" not in all_seen, (
        "端到端链路里仍出现'不再附正文', agent 会据此泛化成通道故障")

    # ③ 同一文件连续读3次, 第3次回执的文案 = 修复后的新文案 (真工具, 确定性)
    from core.multi_agent_v2.tools.tool_registry import _handle_read_file as _read
    outs = []
    for _ in range(3):
        outs.append((await _read({"path": task_md, "_session_id": SID + "-det"}))["data"])
    third = outs[2]
    assert "不再附正文" not in third, f"第3次回执仍是旧文案: {third[:160]!r}"
    assert "工具通道正常" in third, f"第3次回执缺通道正常声明: {third[:160]!r}"
    assert "去重提示" in third, f"第3次回执缺去重提示说明: {third[:160]!r}"
    assert "完整文件已存档" in third, "存档路径丢失"
    # 2026-12-21 语义换防: 主树 2650ba2e 废止第3次短路, 重复读一律附全文;
    # 旧断言「第3次不重附全文 (省token语义回归)」翻转为必须附真实正文。
    assert "打开 oil-pipe 项目的前后端" in third, "第3次未附全文: 短路扣货语义回来了"
