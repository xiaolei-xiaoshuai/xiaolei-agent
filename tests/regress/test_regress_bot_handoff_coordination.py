# tests/regress/test_regress_bot_handoff_coordination.py
"""回归守卫：bot 间交接（coordinate_bots 语义 MVP, 2026-12-11 用户拍板「全套: 交接工具 + 1对1@」
「定向私回发起方」）。

锁死本轮改动：
1. spawn.task/spawn_subagent 接受 bot_context —— 以目标 bot 档案身份(soul/记忆/模型)接活,
   结果带 bot_id/bot_name 溯源。
2. bots.handoff_bot_candidates —— 非内置、非归档 bot 才可被 @ / 派活。
3. bots.run_bot_handoff —— 核心原语: 目标归档/缺失 → target_unavailable 且不派活;
   有效目标 → 派活带 bot_context, 结果抽 <task_result> 正文 + 溯源 provenance。
4. chat._at_mention_members 把 bot 档案并入 @ 候选（kind="bot"）。
5. chat._handle_at_mention @ 到 bot → 走 run_bot_handoff 定向私回本线程（非群共享流）。

纪律: 全程 XIAOLEI_STATE_DIR 沙盒（conftest _hermetic_environment 自动指 tmp）,
LLM/spawn 一律 monkeypatch, 绝不真跑子代理、绝不写生产 ~/.xiaolei/。
"""
from __future__ import annotations

import pytest

from api.routes import bots as bots_mod
from api.routes import chat as chat_mod
from api.routes.bots import run_bot_handoff, handoff_bot_candidates
from core.multi_agent_v2.agents.subagent import spawn as spawn_mod


@pytest.fixture()
def bots():
    # conftest 已把 XIAOLEI_STATE_DIR 指到 tmp; state_dir() 每次调用读 env → 天然 hermetic
    return bots_mod


# ---------- 1. handoff_bot_candidates ----------


def test_candidates_excludes_archived_and_builtin(bots):
    active = bots.create_bot(bots.BotCreateReq(name="杂活", soul="杂活的人设", model="Agnes"))
    archived = bots.create_bot(bots.BotCreateReq(name="退役乙"))
    bots.archive_bot(archived["id"]) if hasattr(bots, "archive_bot") else _archive(bots, archived["id"])
    cands = handoff_bot_candidates()
    ids = {c["id"] for c in cands}
    assert active["id"] in ids
    assert archived["id"] not in ids          # 归档不派活
    assert "xlb" not in ids                  # 内置 = 主代理本体, 非交接目标
    for c in cands:
        assert c["id"] and c["name"]


def _archive(bots_mod_, bid):
    """归档兜底（若模块无 archive_bot 函数名, 走 PATCH 端点口径或直接改档案）。"""
    from api.routes.bots import _path
    import json
    row = json.loads(_path(bid).read_text(encoding="utf-8"))
    row["archived"] = True
    _path(bid).write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")


# ---------- 2. run_bot_handoff: 目标不可用 ----------


@pytest.mark.asyncio
async def test_handoff_target_unavailable_no_spawn(monkeypatch):
    # 不存在的 bot → bot_execution_policy None → target_unavailable, 不派活
    called = {}

    async def fake_task(**kw):
        called["hit"] = True
        return {"success": True, "output": "", "session_id": "x"}

    monkeypatch.setattr(spawn_mod, "task", fake_task)
    res = await run_bot_handoff(brief="做点事", target_bot_id="no_such_bot")
    assert res["success"] is False
    assert res["provenance"] == "target_unavailable"
    assert "no_such_bot" in res["error"]
    assert not called.get("hit"), "目标不可用不得派活"


# ---------- 3. run_bot_handoff: 有效目标, 带档案身份 ----------


@pytest.mark.asyncio
async def test_handoff_valid_bot_passes_bot_context(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="施工", soul="施工的人设", model="Agnes"))
    captured = {}

    async def fake_task(**kw):
        captured.update(kw)
        return {
            "success": True,
            "state": "completed",
            "session_id": "sess_bot_777",
            "output": (
                '<task id="sess_bot_777" state="completed">\n'
                "<summary>done</summary>\n"
                "<task_result>\n施工干完了, 产出 bridge.md\n</task_result>\n"
                "<artifacts>/tmp/bridge.md</artifacts>\n</task>"
            ),
        }

    monkeypatch.setattr(spawn_mod, "task", fake_task)
    res = await run_bot_handoff(brief="把桥建好", target_bot_id=row["id"], kind="work", reply="resume")
    assert res["success"] is True
    assert res["bot_id"] == row["id"]
    assert res["bot_name"] == "施工"
    assert res["provenance"] == "bot_result"
    # 结果抽 <task_result> 正文 + 产物（非裸 XML）
    assert "施工干完了, 产出 bridge.md" in res["output"]
    assert "【产物】/tmp/bridge.md" in res["output"]
    # bot_context 装配对：block 带 soul、policy 带 model、id/name 齐
    bc = captured["bot_context"]
    assert bc["id"] == row["id"] and bc["name"] == "施工"
    assert "施工的人设" in bc["block"]
    assert bc["policy"]["model"] == "Agnes"
    # kind 提示词前缀进 brief
    assert "交接口径" in captured["description"]
    assert captured["parent_id"] == ""  # 未传 initiator 时空


@pytest.mark.asyncio
async def test_handoff_kind_hints(bots):
    row = bots.create_bot(bots.BotCreateReq(name="咨询甲"))
    from api.routes.bots import _kind_hint
    assert "只回答" in _kind_hint("consult")
    assert "单向" in _kind_hint("notify")
    assert "执行" in _kind_hint("work")


# ---------- 4. spawn_subagent 接受 bot_context（结构守卫, 不真跑引擎） ----------


def test_spawn_subagent_accepts_bot_context_kwarg():
    import inspect
    sig = inspect.signature(spawn_mod.spawn_subagent)
    assert "bot_context" in sig.parameters
    tsig = inspect.signature(spawn_mod.task)
    assert "bot_context" in tsig.parameters


# ---------- 5. chat @ 候选并入 bot + 定向私回 ----------


def test_at_mention_members_includes_bots(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="杂活二"))
    members = chat_mod._at_mention_members(1, "agent_1")
    ids = {m["id"] for m in members}
    assert row["id"] in ids
    bot_members = [m for m in members if m.get("kind") == "bot"]
    assert any(m["id"] == row["id"] for m in bot_members)
    # profile 候选仍在（非 bot 的 kind 缺省）
    assert "general" in ids


def _dummy_history(monkeypatch):
    monkeypatch.setattr(chat_mod, "save_chat_history", lambda *a, **k: None)

    class _DummyHistory:
        def add_message(self, *a, **k):
            pass

    monkeypatch.setattr(chat_mod, "get_history_manager", lambda: _DummyHistory())


@pytest.mark.asyncio
async def test_handle_at_mention_bot_branch_direct_private_reply(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="杂活三", soul="s", model="Agnes"))
    # 让 _handle_at_mention 的懒导入拿到假候选 + 假交接（不真跑 spawn）
    async def fake_handoff(**kw):
        return {
            "success": True, "state": "completed", "output": "杂活三干完了",
            "session_id": "sess_bb", "bot_id": row["id"], "bot_name": "杂活三",
            "kind": "work", "reply": "resume", "provenance": "bot_result", "error": "",
        }

    monkeypatch.setattr(bots_mod, "handoff_bot_candidates", lambda: [{"id": row["id"], "name": "杂活三"}])
    monkeypatch.setattr(bots_mod, "run_bot_handoff", fake_handoff)
    _dummy_history(monkeypatch)
    resp = await chat_mod._handle_at_mention(
        "@杂活三 把活干了", [row["id"]], "把活干了", 1, "agent_1"
    )
    assert resp is not None
    assert "杂活三干完了" in resp.reply
    assert "bot 本人接活" in resp.reply
    assert resp.skill == "at_mention_subagent"


@pytest.mark.asyncio
async def test_handle_at_mention_no_bot_falls_back_to_profile(bots, monkeypatch):
    # 无 bot 候选（沙盒默认空）时 @explore 仍走 profile 派子代理, 不触发 bot 分支
    called = {}

    async def fake_spawn_task(description, agent, parent_id, user_id, **kw):
        called["agent"] = agent
        return {"success": True, "state": "completed", "output": "子代理完成", "session_id": "s1"}

    async def fake_handoff_never(**kw):
        raise AssertionError("无 bot 候选时不得走 bot 交接分支")

    monkeypatch.setattr(chat_mod, "spawn_task", fake_spawn_task)
    monkeypatch.setattr(bots_mod, "run_bot_handoff", fake_handoff_never)
    _dummy_history(monkeypatch)
    resp = await chat_mod._handle_at_mention("@explore 读文件", ["explore"], "读文件", 1, "agent_1")
    assert resp is not None
    assert "子代理完成" in resp.reply
    assert called.get("agent") == "explore"


# ---------- 6. P2: coordinate_bots 交接工具（agent 可调, 定向私回发起方 = resume） ----------
#
# 对齐 OMB coordinate_bots: bot A 调 coordinate_bots(target=B, brief) → 以 B 档案身份派子代理
# 干 brief → B 的产出作为本工具输出回到 A 的循环（定向私回, 非群共享流）→ A 拿到接着干。
# core 侧只做 target 解析 + 懒桥接 web 档案家（红线: core 不 import-time api/routes）。


def _th():
    from core.multi_agent_v2.agents.subagent import tool_handler
    return tool_handler


def test_coordinate_bots_tool_def_and_registration():
    th = _th()
    td = th.get_coordinate_bots_tool_def()
    assert td.name == "coordinate_bots"
    assert td.handler is th._handle_coordinate_bots
    assert set(td.parameters["required"]) == {"target", "brief"}
    props = td.parameters["properties"]
    assert set(props) == {"target", "brief", "kind", "timeout"}
    assert props["kind"]["enum"] == ["work", "consult", "notify"]


def test_register_subagent_tools_includes_coordinate_bots():
    import inspect
    src = inspect.getsource(_th().register_subagent_tools)
    assert "coordinate_bots" in src and "get_coordinate_bots_tool_def" in src


def test_resolve_bot_target_id_and_name(bots):
    from api.routes.bots import resolve_bot_target
    row = bots.create_bot(bots.BotCreateReq(name="协调乙", soul="s"))
    by_id = resolve_bot_target(row["id"])
    assert by_id["ok"] is True and by_id["bot_id"] == row["id"] and by_id["name"] == "协调乙"
    by_name = resolve_bot_target("协调乙")
    assert by_name["ok"] is True and by_name["bot_id"] == row["id"]
    miss = resolve_bot_target("幽灵丙")
    assert miss["ok"] is False and row["id"] in miss["candidates"]
    empty = resolve_bot_target("   ")
    assert empty["ok"] is False


@pytest.mark.asyncio
async def test_coordinate_bots_handler_delegates_to_handoff(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="协调丙", soul="s", model="Agnes"))
    captured = {}

    async def fake_handoff(brief, target_bot_id, kind="work", reply="resume",
                           initiator_sid="", user_id="", model="", timeout=None):
        captured.update(brief=brief, target_bot_id=target_bot_id, kind=kind,
                        reply=reply, initiator_sid=initiator_sid, user_id=user_id)
        return {
            "success": True, "state": "completed", "output": "协调丙干完了, 出 report.md",
            "session_id": "sess_coord", "bot_id": target_bot_id, "bot_name": "协调丙",
            "kind": kind, "reply": reply, "provenance": "bot_result", "error": "",
        }

    monkeypatch.setattr(bots_mod, "run_bot_handoff", fake_handoff)
    th = _th()
    res = await th._handle_coordinate_bots(
        {"target": "协调丙", "brief": "把报告写完", "kind": "work",
         "_session_id": "sid_A", "_user_id": "u1"}
    )
    assert res["success"] is True
    assert res["provenance"] == "bot_result"
    assert "协调丙干完了" in res["output"]
    assert res["bot_name"] == "协调丙"
    # target 名字解析成 id; reply 固定 resume; 发起方会话/用户透传
    assert captured["target_bot_id"] == row["id"]
    assert captured["reply"] == "resume"
    assert captured["initiator_sid"] == "sid_A"
    assert captured["user_id"] == "u1"


@pytest.mark.asyncio
async def test_coordinate_bots_handler_missing_params():
    th = _th()
    r1 = await th._handle_coordinate_bots({"brief": "x"})
    assert r1["success"] is False and r1["provenance"] == "missing_target"
    r2 = await th._handle_coordinate_bots({"target": "B"})
    assert r2["success"] is False and r2["provenance"] == "missing_brief"


@pytest.mark.asyncio
async def test_coordinate_bots_handler_target_unresolved_lists_candidates(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="协调丁"))

    async def fake_handoff_never(**kw):
        raise AssertionError("解析不到 target 不得派活")

    monkeypatch.setattr(bots_mod, "run_bot_handoff", fake_handoff_never)
    th = _th()
    res = await th._handle_coordinate_bots({"target": "不存在", "brief": "x"})
    assert res["success"] is False
    assert res["provenance"] == "target_unresolved"
    assert row["id"] in res["candidates"]


@pytest.mark.asyncio
async def test_coordinate_bots_handler_bridge_unavailable(monkeypatch):
    # 模拟纯 CLI 无 web 档案家: api.routes.bots 不可导入 → bridge_unavailable, 不抛
    import sys
    monkeypatch.setitem(sys.modules, "api.routes.bots", None)
    th = _th()
    res = await th._handle_coordinate_bots({"target": "B", "brief": "x"})
    assert res["success"] is False
    assert res["provenance"] == "bridge_unavailable"

