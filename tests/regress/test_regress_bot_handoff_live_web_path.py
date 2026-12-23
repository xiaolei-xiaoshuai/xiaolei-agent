# tests/regress/test_regress_bot_handoff_live_web_path.py
"""回归守卫：live 网端 @-mention → bot 档案定向私回（2026-12-12）。

根因（2026-12-12 09:52 现场, 8801 index-xlb.html）: 用户在 live 网端 @「EGO活体B」
派活, 期望 B 本人接活、结果定向私回本线程。实际整句（含 @名字）落进主代理当普通
任务, 主代理自己 write_file + 5 步自检完事, /api/bots/handoffs 空、无交接记录。

查实: live 网端 POST 打的是 `/api/sessions/{sid}/chat`（session_adapter.py）, 而
"@→bot 派活" 解析此前**只写进了 legacy `/api/chat`（chat.py）**, session_adapter 的
`_run_agent` 双引擎分流里根本没有这段 → @ 从没被识别成"派给 B"。

修法（本轮锁死）:
1. bots.parse_bot_mention —— @-mention→可派活 bot 档案的**单一来源**解析（legacy 与
   live 共用, 防两套口径漂移）; 只解析非内置/非归档 bot, @explore/@session/@all 命中
   不了就 ([], 原文) 回落, 零回归。
2. session_adapter._run_bot_handoff_session —— live 路径命中 bot → 复用
   bots.run_bot_handoff（8 态状态机 + per-bot 忙排队）单一原语, 结果按本会话 SSE
   （token + done）发回, B 忙时出 wait chip; 不切会话。
3. session_adapter._run_agent 双引擎分流里插 @→bot 分支（slash 之后、双引擎之前）,
   未命中回落双引擎（旧行为零变化）。

纪律: 全程 XIAOLEI_STATE_DIR 沙盒（conftest _hermetic_environment 自动指 tmp）,
run_bot_handoff / run_unified 一律 monkeypatch, 绝不真跑子代理、绝不写生产 ~/.xiaolei/。
"""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from api.routes import bots as bots_mod
from api.routes import session_adapter
from api.routes.bots import BotCreateReq, create_bot, parse_bot_mention


# ---------- 1. parse_bot_mention（纯解析, 单一来源） ----------


def _mk_bot(name: str) -> str:
    row = create_bot(BotCreateReq(name=name, soul=f"{name} 的人设", model="Agnes"))
    return row["id"]


def test_parse_hits_bot_name_and_strips_token():
    bid = _mk_bot("EGO活体C")
    ids, clean = parse_bot_mention("@EGO活体C 把 X 写进 Y")
    assert ids == [bid]
    # @名字去掉, 正文保留
    assert "@EGO活体C" not in clean
    assert "把 X 写进 Y" in clean


def test_parse_no_at_returns_original():
    _mk_bot("EGO活体D")
    assert parse_bot_mention("把 X 写进 Y") == ([], "把 X 写进 Y")


def test_parse_at_all_falls_through():
    _mk_bot("EGO活体E")
    # @all 是扇出哨兵, 不是可派活 bot → 回落原文（交双引擎, 零回归）
    assert parse_bot_mention("@all 把 X 写进 Y") == ([], "@all 把 X 写进 Y")


def test_parse_builtin_profile_falls_through():
    # @explore 是内置 AgentProfile, 不在 handoff_bot_candidates（排除内置）→ 回落原文
    _mk_bot("EGO活体F")
    assert parse_bot_mention("@explore 读一下") == ([], "@explore 读一下")


def test_parse_store_failure_returns_original():
    # 候选库故障（_list_rows 抛）→ ([], 原文), 不炸回合
    with patch.object(bots_mod, "_list_rows", side_effect=RuntimeError("db down")):
        assert parse_bot_mention("@EGO活体G 做X") == ([], "@EGO活体G 做X")


# ---------- 2. live 路径分派行为（drive _run_agent） ----------


def _drive_bot(message: str, handoff_result: dict, auto_approve: bool = True):
    """跑一次 _run_agent（mock run_bot_handoff + run_unified）, 返回
    (events, handoff_calls, engine_calls)。auto_approve=True → 引擎目标=run_unified。"""
    sid = "regress-live"
    session_adapter._sessions[sid] = {
        "messages": [{"role": "user", "content": message}],
        "model": "default",
        "auto_approve": auto_approve,
        "status": "running",
        "created": 0.0,
    }
    q = asyncio.Queue()
    handoff_calls: list = []
    engine_calls: list = []

    async def fake_run_bot_handoff(**kw):
        handoff_calls.append(kw)
        return handoff_result

    async def fake_run_unified(msg, **kw):
        engine_calls.append((msg, kw))
        return {"success": True, "answer": "引擎自己干了", "iterations": 1}

    def _bot_target():
        import api.routes.bots as _b
        return "api.routes.bots.run_bot_handoff"

    with patch(_bot_target(), new=fake_run_bot_handoff), \
         patch("core.multi_agent_v2.agents.unified_agent.run_unified", new=fake_run_unified):
        asyncio.run(session_adapter._run_agent(sid, message, q))

    events = []
    while not q.empty():
        events.append(q.get_nowait())
    return events, handoff_calls, engine_calls


def test_live_at_bot_routes_to_handoff_not_engine():
    bid = _mk_bot("EGO活体H")
    res = {"success": True, "output": "B 干完了", "session_id": "deadbeef",
           "bot_name": "EGO活体H", "bot_id": bid, "provenance": "bot_result",
           "queued_wait_s": 0.0, "error": ""}
    events, hcalls, ecalls = _drive_bot(f"@EGO活体H 把 X 写进 Y", res, auto_approve=True)
    # 命中 bot → 走交接原语, 不进双引擎
    assert len(hcalls) == 1
    assert hcalls[0]["target_bot_id"] == bid
    assert hcalls[0]["initiator_sid"] == "regress-live"
    assert not ecalls, "命中 @bot 时不得再进主代理双引擎（整句当任务）"
    done = next(e for e in events if e.get("type") == "done")
    assert done["success"] is True
    assert "bot 本人接活" in done["answer"]
    assert "已定向私回" in done["answer"]
    assert "B 干完了" in done["answer"]
    # 服务端 messages 落账同一份
    assert done["answer"] in session_adapter._sessions["regress-live"]["messages"][-1]["content"]


def test_live_busy_bot_shows_wait_chip():
    bid = _mk_bot("EGO活体I")
    res = {"success": True, "output": "B 排到队后干完了", "session_id": "beefcafe",
           "bot_name": "EGO活体I", "bot_id": bid, "provenance": "bot_result",
           "queued_wait_s": 42.0, "error": ""}
    events, _, _ = _drive_bot("@EGO活体I 做 X", res, auto_approve=True)
    done = next(e for e in events if e.get("type") == "done")
    assert "排队 42 秒" in done["answer"]          # OMB「busy bots queue」wait chip


def test_live_at_bot_handoff_failure_still_reports():
    bid = _mk_bot("EGO活体J")
    res = {"success": False, "output": "", "session_id": "", "bot_name": "EGO活体J",
           "bot_id": bid, "provenance": "target_unavailable", "queued_wait_s": 0.0,
           "error": "bot EGO活体J 不可用"}
    events, hcalls, ecalls = _drive_bot("@EGO活体J 做 X", res, auto_approve=True)
    assert len(hcalls) == 1 and not ecalls
    done = next(e for e in events if e.get("type") == "done")
    assert done["success"] is False
    assert "target_unavailable" in done["answer"]


def test_live_no_bot_mention_falls_through_to_engine():
    # 无 @bot（普通任务）→ 回落双引擎, 不碰交接原语（旧行为零变化, 防回归）
    _mk_bot("EGO活体K")
    events, hcalls, ecalls = _drive_bot("直接把 X 写进 Y 吧", {"success": True}, auto_approve=True)
    assert not hcalls, "无 @bot 时不得触发交接原语"
    assert len(ecalls) == 1, "无 @bot 必须回落双引擎（信任模式 run_unified）"
    done = next(e for e in events if e.get("type") == "done")
    assert "引擎自己干了" in done["answer"]


# ---------- 3. 源码结构守卫（live 路径确实接了这段, 不许被回退删掉） ----------


def _src(name: str) -> str:
    import inspect
    return inspect.getsource(getattr(session_adapter, name))


def test_dispatch_calls_parse_bot_mention():
    assert "parse_bot_mention" in _src("_run_agent")
    assert "_run_bot_handoff_session" in _src("_run_agent")


def test_handoff_session_uses_run_bot_handoff_primitive():
    s = _src("_run_bot_handoff_session")
    assert "run_bot_handoff" in s           # 复用单一原语, 不另造一套交接逻辑
    assert "queued_wait_s" in s             # wait chip 数据源


def test_parse_bot_mention_is_single_source_in_bots():
    import inspect
    assert "handoff_bot_candidates" in inspect.getsource(bots_mod.parse_bot_mention)
    assert "mentioned_targets" in inspect.getsource(bots_mod.parse_bot_mention)
