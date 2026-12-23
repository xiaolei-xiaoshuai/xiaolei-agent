"""三区智能体活动视图 — 编排协作区 (DAG) 数据通路回归守卫。

根因 (2026-10-13): 用户报告 orchestrate 派出的子代理"看不到在干嘛" —
stdout 折叠 + 硬杀后无任何结构化状态可查。前两件 (事件总线+主/子区) 已有
守卫 (tests/v2/test_agent_event_bus.py); 本守卫管第三件: **编排 DAG 的状态
必须随事件流出** — 否则"第三个区域看每一个 agent 在干嘛"没有数据源。

守卫目标 (先红后绿, 最小面):
  1. orchestrate_subagents 每个任务发 伪 sid pending + 终态 STATE, 带 orch 元数据
     (batch/task_id/depends_on/level), 渲染层按 batch 分组成 DAG 节点。
  2. orch 元数据透传给 spawn_subagent (真 sid 卡片 STATE/RESULT 同批成员)。
  3. 循环依赖 → 早退无 orch 事件 (不误发节点)。
  4. spawn_subagent 保留 orch 形参 (API 不回退)。
"""
import asyncio
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))


def _swap_bus(fresh):
    """把全局 bus 换成新实例 (还原旧引用), 隔离其他测试的残留事件。"""
    from core.multi_agent_v2.agents.subagent import events as ev
    old = ev._bus
    ev._bus = fresh
    return old


def _run_orchestrate(tasks, fake_spawn):
    """跑 orchestrate_subagents (fake spawn 记录调用), 返回 (结果, 事件总线)。"""
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    from core.multi_agent_v2.agents.subagent import events as ev
    from core.multi_agent_v2.agents.subagent.events import AgentEventBus

    bus = AgentEventBus()
    old_bus = _swap_bus(bus)
    old_spawn = spawn_mod.spawn_subagent
    calls = []

    async def _fake_spawn(**kwargs):
        calls.append(kwargs)
        tid = kwargs.get("orch", {}).get("task_id", "")
        return {"success": True, "output": f"done-{tid}", "session_id": "real-" + tid,
                "error": ""}

    spawn_mod.spawn_subagent = _fake_spawn
    try:
        out = asyncio.run(spawn_mod.orchestrate_subagents(tasks, task_timeout=1))
    finally:
        spawn_mod.spawn_subagent = old_spawn
        _swap_bus(old_bus)
    return out, bus, calls


def test_orchestrate_emits_pending_and_terminal_orch_states():
    """每任务 pending + 终态伪 sid 事件, orch 元数据齐 (渲染层 DAG 数据源)"""
    tasks = [
        {"id": "t1", "description": "收集资料", "prompt": "p1"},
        {"id": "t2", "description": "写报告", "prompt": "p2", "depends_on": ["t1"]},
    ]
    out, bus, calls = _run_orchestrate(tasks, None)
    assert out["success"] is True and out["completed"] == 2

    states = [e for e in bus.drain_recent(100) if e.kind == "state"]
    pseudo = [e for e in states if e.agent_sid.startswith("orch:")]
    assert len(pseudo) == 4, f"应 2 任务 × (pending+终态) = 4 条伪 sid STATE: {[e.agent_sid for e in pseudo]}"
    batches = {e.data["orch"]["batch"] for e in pseudo}
    assert len(batches) == 1, "同一批编排在同一 batch id 下"
    # t1 pending 先于 t2 (层级: t2 依赖 t1 → level 1 晚于 level 0)
    pending = [e for e in pseudo if e.data["state"] == "pending"]
    assert {e.data["orch"]["task_id"] for e in pending} == {"t1", "t2"}
    t2_pend = next(e for e in pending if e.data["orch"]["task_id"] == "t2")
    assert t2_pend.data["orch"]["depends_on"] == ["t1"]
    assert t2_pend.data["orch"]["level"] == 1


def test_orch_metadata_threads_into_spawn_subagent():
    """orch 元数据透传给 spawn_subagent — 真 sid 卡片与伪节点成同批 DAG 成员"""
    tasks = [{"id": "t9", "description": "任务", "prompt": "p"}]
    _out, _bus, calls = _run_orchestrate(tasks, None)
    assert len(calls) == 1
    orch = calls[0].get("orch")
    assert isinstance(orch, dict) and orch["task_id"] == "t9"
    assert orch["level"] == 0
    assert "batch" in orch


def test_orchestrate_failure_marks_terminal_state_error():
    """失败任务终态 = error (不是停在 pending, DAG 节点不挂假进行中)"""
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    from core.multi_agent_v2.agents.subagent import events as ev
    from core.multi_agent_v2.agents.subagent.events import AgentEventBus

    bus = AgentEventBus()
    old_bus, old_spawn = _swap_bus(bus), spawn_mod.spawn_subagent

    async def _fail_spawn(**kwargs):
        return {"success": False, "output": "", "session_id": "x", "error": "boom"}

    spawn_mod.spawn_subagent = _fail_spawn
    try:
        out = asyncio.run(spawn_mod.orchestrate_subagents(
            [{"id": "t1", "description": "d", "prompt": "p"}], task_timeout=1))
    finally:
        spawn_mod.spawn_subagent = old_spawn
        _swap_bus(old_bus)
    assert out["completed"] == 0
    states = [e for e in bus.drain_recent(50)
              if e.agent_sid.startswith("orch:") and e.data["state"] != "pending"]
    assert states and all(e.data["state"] == "error" for e in states)


def test_dag_cycle_emits_no_orch_events():
    """循环依赖早退 — 不发任何伪 sid 事件 (节点不存在, 不误报编排中)"""
    tasks = [
        {"id": "a", "description": "d", "prompt": "p", "depends_on": ["b"]},
        {"id": "b", "description": "d", "prompt": "p", "depends_on": ["a"]},
    ]
    out, bus, calls = _run_orchestrate(tasks, None)
    assert out["success"] is False
    assert bus.drain_recent(50) == [], "循环依赖早退不应发事件"
    assert calls == []


def test_spawn_subagent_keeps_orch_param():
    """API 守卫: orch 形参不回退 (渲染区数据通路的接口契约)"""
    import inspect
    from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
    sig = inspect.signature(spawn_mod.spawn_subagent)
    assert "orch" in sig.parameters


def test_spawn_background_threads_parameters_and_reaches_terminal():
    """后台派子代理: 记账参数透传 spawn_subagent + 终态回写 session (不跑真 LLM)。"""
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.events import AgentEventBus

    _mb._mailboxes.clear()
    bus = AgentEventBus()
    old_bus = _swap_bus(bus)
    old_spawn, old_mgr = spawn_mod.spawn_subagent, spawn_mod.get_session_manager
    calls = []

    class _FakeSession:
        def __init__(self):
            self.session_id = "bg-test-sid"
            self.state = "pending"
            self.metadata = {}
            self.result = ""
            self.error = ""
            self.start_time = 0.0
            self.end_time = 0.0

    _sess = _FakeSession()

    class _FakeMgr:
        def create(self, **kw):
            return _sess

        def get(self, sid):
            assert sid == _sess.session_id
            return _sess

        def _save_session(self, session):
            pass

    async def _fake_spawn(**kwargs):
        calls.append(kwargs)
        return {"success": True, "output": "bg done",
                "session_id": _sess.session_id, "error": ""}

    async def _drive():
        sid = await spawn_mod.spawn_background(
            "后台任务", user_id="u1", ledger_session="s1")
        assert sid == _sess.session_id
        for _ in range(5):
            if _sess.state == "completed":
                break
            await asyncio.sleep(0.02)
        return sid

    spawn_mod.spawn_subagent = _fake_spawn
    spawn_mod.get_session_manager = _FakeMgr
    try:
        asyncio.run(_drive())
    finally:
        spawn_mod.spawn_subagent = old_spawn
        spawn_mod.get_session_manager = old_mgr
        _swap_bus(old_bus)
        _mb._mailboxes.clear()
    assert len(calls) == 1, "spawn_subagent 应被后台任务调用一次"
    assert calls[0].get("user_id") == "u1" and calls[0].get("ledger_session") == "s1"
    assert _sess.state == "completed", f"后台终态未回写: {_sess.state}"
