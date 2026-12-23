# tests/regress/test_regress_bot_handoff_status_machine.py
"""回归守卫：bot 间交接 8 态状态机 + per-bot 忙排队（2026-12-12 用户拍板「第二个可以做」,
对标 OMB coordinator.ts L24: source → queued → running → waiting → resume → completed/failed/cancelled
+ "busy bots queue" + "Results resume you automatically; do not poll or wait"）。

锁死本轮改动:
1. 八态转移表（合法推进 / 非法转移拒绝 / 终态封口）。
2. 交接记录落盘 state_dir()/bot_handoffs/<id>.json（hermetic）+ get/list 读回。
3. per-bot FIFO 忙排队: 同一 bot 并发交接串行（max 并发=1, 先到先跑）, 第二条 queued 等位、
   拿结果带 queued_wait_s（wait chip 数据源）; 不同 bot 互不排队。
4. 排队超上限 → queue_timeout（不派活、终态 failed）; 等位中 cancel → cancelled（弃位不卡队列）。
5. run_bot_handoff 生命周期: 各结局的 handoff_state/provenance + 返回新字段
   handoff_id / handoff_state / queued_wait_s。
6. chat @bot 回复带排队 wait chip; coordinate_bots 工具透传排队字段。
7. 红线结构守卫: 忙排队不用模块级 asyncio 原语（provider_health 节纪律）。

纪律: 全程 XIAOLEI_STATE_DIR 沙盒（conftest _hermetic_environment 自动指 tmp）,
LLM/spawn 一律 monkeypatch, 绝不真跑子代理、绝不写生产 ~/.xiaolei/。
"""
from __future__ import annotations

import asyncio
import time

import pytest

from api.routes import bot_handoff as bh
from api.routes import bots as bots_mod
from api.routes.bots import run_bot_handoff
from core.multi_agent_v2.agents.subagent import spawn as spawn_mod


@pytest.fixture()
def bots():
    return bots_mod


# ---------- 1. 八态转移表 ----------


def test_state_transition_table_legal_and_illegal():
    assert set(bh.HANDOFF_STATES) == {
        "source", "queued", "running", "waiting", "resume",
        "completed", "failed", "cancelled",
    }
    h = bh.new_handoff("sid_a", "botB", "B", "work", "任务书", reply="resume")
    assert h["state"] == "source"
    # 全链路合法
    assert bh.transition(h, "queued") is True
    assert bh.transition(h, "running", queued_wait_s=3.5) is True
    assert bh.transition(h, "waiting", session_id="s1") is True
    assert bh.transition(h, "resume", result_ref="done") is True
    assert bh.transition(h, "completed", provenance="bot_result") is True
    # 终态封口: 任何后续转移全拒
    for st in bh.HANDOFF_STATES:
        assert bh.transition(h, st) is False
    assert h["state"] == "completed"
    # 非法跳步: 排队不能直接 resume
    h2 = bh.new_handoff("sid_a", "botB", "B", "work", "任务书2")
    assert bh.transition(h2, "queued") is True
    assert bh.transition(h2, "resume") is False, "queued → resume 非法（须先 running → waiting）"
    assert h2["state"] == "queued", "被拒的转移不得改记录"
    # source 可直达 running（B 空闲快路径）
    h3 = bh.new_handoff("sid_a", "botB", "B", "work", "任务书3")
    assert bh.transition(h3, "running") is True
    # 未知状态拒绝
    assert bh.transition(h3, "no_such_state") is False


# ---------- 2. 记录落盘 + 读回 ----------


def test_handoff_record_persisted_and_listed(bots):
    row = bots.create_bot(bots.BotCreateReq(name="落盘甲", soul="s"))
    h = bh.new_handoff("sid_a", row["id"], "落盘甲", "work", "写盘任务书")
    assert h["state"] == "source"
    # 盘上真有（state_dir() 已被 conftest 指 tmp）
    from core.paths import state_dir
    p = type(state_dir())(state_dir()) / "bot_handoffs" / f"{h['id']}.json"
    assert p.exists(), "交接记录必须落盘 state_dir()/bot_handoffs/"
    # 读回（清空内存后仍能从盘拿到）
    import api.routes.bot_handoff as _m
    _m._MEMORY.pop(h["id"], None)
    got = bh.get_handoff(h["id"])
    assert got is not None and got["target_bot_id"] == row["id"] and got["state"] == "source"
    # 列表: 含本条、bot_id 过滤生效、未知 id 过滤为空
    rows = bh.list_handoffs()
    assert any(r["id"] == h["id"] for r in rows)
    assert all(r["target_bot_id"] == row["id"] for r in bh.list_handoffs(bot_id=row["id"]))
    assert bh.list_handoffs(bot_id="no_such_bot") == []
    assert bh.get_handoff("no_such_hid") is None


# ---------- 3. per-bot FIFO 忙排队（串行 + 等位 + 拿结果） ----------


@pytest.mark.asyncio
async def test_per_bot_fifo_serialization_and_waited_field(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="排队甲", soul="s", model="Agnes"))
    bid = row["id"]
    gate = asyncio.Event()
    calls = []          # 起跑顺序
    running = 0
    max_running = 0

    async def fake_task(description, **kw):
        nonlocal running, max_running
        calls.append("第一份活" if "第一份活" in description else "第二份活")
        running += 1
        max_running = max(max_running, running)
        try:
            await gate.wait()
        finally:
            running -= 1
        return {"success": True, "state": "completed", "session_id": f"s{len(calls)}",
                "output": f"<task_result>干完第 {len(calls)} 份</task_result>"}

    monkeypatch.setattr(spawn_mod, "task", fake_task)
    t1 = asyncio.create_task(run_bot_handoff(brief="第一份活", target_bot_id=bid))
    await asyncio.sleep(0.05)   # 让 t1 拿到槽跑起来
    assert len(calls) == 1, "t1 应已起跑"
    t2 = asyncio.create_task(run_bot_handoff(brief="第二份活", target_bot_id=bid))
    await asyncio.sleep(0.05)   # t2 应卡在排队
    assert len(calls) == 1, "B 忙时 t2 不得并跑（per-bot 串行）"
    gate.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert calls == ["第一份活", "第二份活"], "FIFO: 先到先跑"
    assert max_running == 1, "同一 bot 并发度必须 = 1"
    assert r1["success"] and r1["queued_wait_s"] == 0.0
    assert r2["success"] and r2["queued_wait_s"] > 0, "第二条排过队, 结果带等位时长"
    # 不同 bot 互不排队
    row2 = bots.create_bot(bots.BotCreateReq(name="排队乙", soul="s"))
    r3 = await run_bot_handoff(brief="乙的第一份", target_bot_id=row2["id"])
    assert r3["queued_wait_s"] == 0.0, "别的 bot 的空槽不受甲的队列影响"


@pytest.mark.asyncio
async def test_queue_timeout_fails_without_spawn(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="超时甲", soul="s"))
    bid = row["id"]
    # 时间窗: 上限 0.1s < 第一份占槽 0.4s → 第二条等位必然超时（若窗口反向, 第二条会等到位真跑成, 测试失效）
    monkeypatch.setenv("XIAOLEI_HANDOFF_QUEUE_WAIT", "0.1")
    calls = []

    async def fake_task_hold(description, **kw):
        calls.append(description)
        await asyncio.sleep(0.4)
        return {"success": True, "state": "completed", "session_id": "s1",
                "output": "<task_result>ok</task_result>"}

    monkeypatch.setattr(spawn_mod, "task", fake_task_hold)
    t1 = asyncio.create_task(run_bot_handoff(brief="占住槽", target_bot_id=bid))
    await asyncio.sleep(0.02)
    t2 = run_bot_handoff(brief="等位超时限", target_bot_id=bid)
    r2 = await t2
    assert r2["success"] is False
    assert r2["provenance"] == "queue_timeout"
    assert r2["handoff_state"] == "failed"
    await t1
    assert len(calls) == 1 and "占住槽" in calls[0], "超时限的那条不得派活"
    # 记录终态对
    rec = bh.get_handoff(r2["handoff_id"])
    assert rec["state"] == "failed" and rec["provenance"] == "queue_timeout"


@pytest.mark.asyncio
async def test_cancel_queued_skips_slot_no_orphan(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="取消甲", soul="s"))
    bid = row["id"]
    gate = asyncio.Event()
    calls = []

    async def fake_task(description, **kw):
        calls.append(description)
        await gate.wait()
        return {"success": True, "state": "completed", "session_id": "s1",
                "output": "<task_result>ok</task_result>"}

    monkeypatch.setattr(spawn_mod, "task", fake_task)
    t1 = asyncio.create_task(run_bot_handoff(brief="第一份", target_bot_id=bid))
    await asyncio.sleep(0.05)
    t2 = asyncio.create_task(run_bot_handoff(brief="第二份", target_bot_id=bid))
    await asyncio.sleep(0.05)
    hid2 = [r for r in bh.list_handoffs(bot_id=bid) if r["state"] == "queued"]
    assert len(hid2) == 1, "第二条此刻应 observable 为 queued"
    c = bh.cancel_handoff(hid2[0]["id"])
    assert c["ok"] is True and c["state"] == "cancelled"
    r2 = await t2
    assert r2["success"] is False and r2["provenance"] == "cancelled"
    # 放走第一份 → 弃位不卡队列: 新交接直接拿槽（不排队）
    gate.set()
    await t1
    calls.clear()
    r3 = await run_bot_handoff(brief="第三份", target_bot_id=bid)
    assert r3["success"] is True and r3["queued_wait_s"] == 0.0, "被取消的等位器不得卡住队头"
    # 终态幂等 + 未知 id
    assert bh.cancel_handoff(hid2[0]["id"])["ok"] is True
    assert bh.cancel_handoff("no_such")["ok"] is False


# ---------- 4/5. run_bot_handoff 生命周期各结局 ----------


@pytest.mark.asyncio
async def test_run_handoff_happy_path_states_and_new_fields(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="生命周期甲", soul="s", model="Agnes"))

    async def fake_task(**kw):
        return {"success": True, "state": "completed", "session_id": "sess_life",
                "output": "<task_result>干完了, 出 out.md</task_result>\n<artifacts>/tmp/out.md</artifacts>"}

    monkeypatch.setattr(spawn_mod, "task", fake_task)
    res = await run_bot_handoff(brief="把活干完", target_bot_id=row["id"])
    assert res["success"] is True
    assert res["handoff_id"] and res["handoff_state"] == "completed"
    assert res["queued_wait_s"] == 0.0
    rec = bh.get_handoff(res["handoff_id"])
    assert rec["state"] == "completed" and rec["provenance"] == "bot_result"
    assert rec["session_id"] == "sess_life"
    assert "干完了" in rec["result_ref"] and "【产物】" in rec["result_ref"]


@pytest.mark.asyncio
async def test_run_handoff_spawn_failure_is_terminal_failed(bots, monkeypatch):
    row = bots.create_bot(bots.BotCreateReq(name="失败甲", soul="s"))

    async def fake_task_fail(**kw):
        return {"success": False, "state": "error", "session_id": "",
                "output": "", "error": "子代理跑了但没干成"}

    monkeypatch.setattr(spawn_mod, "task", fake_task_fail)
    res = await run_bot_handoff(brief="干不成", target_bot_id=row["id"])
    assert res["success"] is False and res["provenance"] == "bot_failed"
    assert res["handoff_state"] == "failed"
    rec = bh.get_handoff(res["handoff_id"])
    assert rec["state"] == "failed" and "没干成" in rec["error"]


@pytest.mark.asyncio
async def test_run_handoff_target_unavailable_records_failed(bots, monkeypatch):
    called = {}

    async def fake_task(**kw):
        called["hit"] = True

    monkeypatch.setattr(spawn_mod, "task", fake_task)
    res = await run_bot_handoff(brief="x", target_bot_id="ghost_bot")
    assert res["success"] is False and res["provenance"] == "target_unavailable"
    assert "handoff_id" in res, "即便目标不可用也留交接记录（可查为何没派成）"
    assert not called.get("hit")
    rec = bh.get_handoff(res["handoff_id"])
    assert rec["state"] == "failed" and rec["provenance"] == "target_unavailable"


# ---------- 6. wait chip + 工具透传 ----------


@pytest.mark.asyncio
async def test_chat_at_bot_shows_wait_chip_when_queued(bots, monkeypatch):
    from api.routes import chat as chat_mod_

    row = bots.create_bot(bots.BotCreateReq(name="芯片甲", soul="s", model="Agnes"))

    def _resp(queued_wait_s: float):
        return {"success": True, "state": "completed", "output": "干完了",
                "session_id": "sess_chip", "bot_id": row["id"], "bot_name": "芯片甲",
                "kind": "work", "reply": "resume", "provenance": "bot_result",
                "error": "", "handoff_id": "h1", "handoff_state": "completed",
                "queued_wait_s": queued_wait_s}

    async def fake_handoff_queued(**kw):
        return _resp(42.0)

    async def fake_handoff_idle(**kw):
        return _resp(0.0)

    monkeypatch.setattr(chat_mod_, "save_chat_history", lambda *a, **k: None)

    class _DummyHistory:
        def add_message(self, *a, **k):
            pass

    monkeypatch.setattr(chat_mod_, "get_history_manager", lambda: _DummyHistory())
    monkeypatch.setattr(bots_mod, "handoff_bot_candidates",
                        lambda: [{"id": row["id"], "name": "芯片甲"}])

    monkeypatch.setattr(bots_mod, "run_bot_handoff", fake_handoff_queued)
    resp = await chat_mod_._handle_at_mention("@芯片甲 把活干了", [row["id"]], "把活干了", 1, "agent_1")
    assert "⏳" in resp.reply and "排队" in resp.reply and "42" in resp.reply, \
        "排过队 → 回复带 wait chip（⏳ 排队 42 秒）"

    monkeypatch.setattr(bots_mod, "run_bot_handoff", fake_handoff_idle)
    resp2 = await chat_mod_._handle_at_mention("@芯片甲 把活干了", [row["id"]], "把活干了", 1, "agent_1")
    assert "⏳" not in resp2.reply, "没排队 → 不出现 chip"
    assert "干完了" in resp2.reply


def test_coordinate_bots_passthrough_queue_fields_sync_check():
    """(同步结构检查) 工具透传排队字段的源码守卫, 行为用例在下方 async 例。"""
    import inspect
    from core.multi_agent_v2.agents.subagent import tool_handler as th
    src = inspect.getsource(th._handle_coordinate_bots)
    assert "handoff_id" in src and "queued_wait_s" in src, \
        "coordinate_bots 结果必须透传 handoff_id / queued_wait_s（wait chip 数据源）"


@pytest.mark.asyncio
async def test_coordinate_bots_passthrough_queue_fields(bots, monkeypatch):
    from core.multi_agent_v2.agents.subagent import tool_handler as th

    row = bots.create_bot(bots.BotCreateReq(name="透传甲", soul="s", model="Agnes"))

    async def fake_handoff(**kw):
        return {"success": True, "state": "completed", "output": "排过队干完了",
                "session_id": "s_x", "bot_id": row["id"], "bot_name": "透传甲",
                "kind": "work", "reply": "resume", "provenance": "bot_result", "error": "",
                "handoff_id": "hid_9", "handoff_state": "completed", "queued_wait_s": 7.5}

    monkeypatch.setattr(bots_mod, "run_bot_handoff", fake_handoff)
    res = await th._handle_coordinate_bots(
        {"target": "透传甲", "brief": "x", "kind": "work", "_session_id": "sid", "_user_id": "u"})
    assert res["handoff_id"] == "hid_9"
    assert res["queued_wait_s"] == 7.5
    assert "排队 7s" in res["output"], "排过队 → 输出头部如实告知（发起方 LLM 看得见）"


# ---------- 7. 红线结构守卫: 忙排队不用模块级 asyncio 原语 ----------


def test_no_module_level_asyncio_primitives():
    """provider_health 节纪律: 模块级 asyncio.Queue/Semaphore/Event 绑 loop,
    二次 asyncio.run 直接 RuntimeError。等位 Event 必须只在函数/方法体内创建
    （_Waiter.__init__ 由 async 路径实例化, 合法）。"""
    import ast
    import inspect
    src = inspect.getsource(bh)
    tree = ast.parse(src)
    bad = []
    for stmt in tree.body:  # 只看模块顶层语句（函数体/类体里的一律不算）
        inits = []
        if isinstance(stmt, ast.Assign):
            inits.append(stmt.value)
        elif isinstance(stmt, ast.AnnAssign):
            inits.append(stmt.value)
        elif isinstance(stmt, ast.Expr):
            inits.append(stmt.value)
        for n in inits:
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr in ("Event", "Queue", "Semaphore")
                    and isinstance(n.func.value, ast.Name) and n.func.value.id == "asyncio"):
                bad.append(ast.unparse(n))
    assert not bad, f"发现模块顶层 asyncio 原语: {bad}"
    # 导入模块后, 模块命名空间里不得已有 asyncio 原语实例
    assert not any(isinstance(v, (asyncio.Event, asyncio.Queue, asyncio.Semaphore))
                   for v in vars(bh).values()), "模块命名空间不得持有 asyncio 原语实例"
