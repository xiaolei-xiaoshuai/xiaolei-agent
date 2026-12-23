"""回归: 方案③ followup_task / list_agents — 持续操控工具。

守卫目标 (hermetic, 不碰真 router / 不 spawn 真子代理):
  1) mailbox: enqueue(TRIGGER) 置位唤醒事件; wait_trigger 命中返回 True; 二次 wait 返回 False (消费即清)
  2) mailbox: enqueue(QUEUE_ONLY) 不置位; wait_trigger 立即返回 False; 但 drain 仍能取到消息 (排队语义)
  3) followup_task: 未知 session → 拒绝 (success=False, "未知 session")
  4) followup_task: 已知子代理 session (挂 mailbox) + trigger=True → 成功 + mailbox depth=1 + delivery=trigger
  5) followup_task: trigger=False → delivery=queue
  6) followup_task: 主代理/无 mailbox 的 session → 拒绝 (红线: 禁 target root)
  7) list_agents: 无在跑子代理 → live=0
  8) list_agents: 有 running 后台子代理 → 含 phase + mailbox_depth 活字段
  9) list_agents: prefix 过滤生效; include_completed 控制是否含非 running
  10) release_mailbox 后该 session 从 live_mailboxes 消失 (防泄漏)
"""
import asyncio
import pytest


# ── mailbox 投递语义 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_mailbox_trigger_wakes():
    from core.multi_agent_v2.agents.subagent.mailbox import (
        Mailbox, InterAgentMessage, DeliveryMode,
    )
    mb = Mailbox()
    mb.enqueue(InterAgentMessage("root", "hello"), mode=DeliveryMode.TRIGGER)
    # TRIGGER 置位 → wait_trigger 命中
    assert await mb.wait_trigger(timeout=0.0) is True
    # 消费即清 → 二次 wait 不命中 (防重复唤醒)
    assert await mb.wait_trigger(timeout=0.0) is False


@pytest.mark.asyncio
async def test_mailbox_queue_only_no_wake():
    """QUEUE_ONLY 入队不唤醒: wait_trigger 立即 False, 但 drain 仍取到 (排队语义)。"""
    from core.multi_agent_v2.agents.subagent.mailbox import (
        Mailbox, InterAgentMessage, DeliveryMode,
    )
    mb = Mailbox()
    mb.enqueue(InterAgentMessage("root", "queued"), mode=DeliveryMode.QUEUE_ONLY)
    # 未置位 → 非阻塞查一次 False
    assert await mb.wait_trigger(timeout=0.0) is False
    # 但消息在队列里, drain 能取到
    drained = mb.drain()
    assert len(drained) == 1 and drained[0].content == "queued"


@pytest.mark.asyncio
async def test_mailbox_drain_clears_queue():
    from core.multi_agent_v2.agents.subagent.mailbox import Mailbox, InterAgentMessage
    mb = Mailbox()
    mb.enqueue(InterAgentMessage("a", "1"))
    mb.enqueue(InterAgentMessage("b", "2"))
    assert mb.depth == 2
    assert [m.content for m in mb.drain()] == ["1", "2"]
    assert mb.depth == 0, "drain 后队列须清空"


# ── followup_task 红线与成功路径 ───────────────────────


@pytest.mark.asyncio
async def test_followup_unknown_session_rejected():
    """未知 session → 拒绝 (不静默吞, 防手滑打错 id)。"""
    from core.multi_agent_v2.agents.subagent.spawn import followup_task
    r = await followup_task(session_id="no_such_session_xyz", message="hi", trigger=True)
    assert r["success"] is False
    assert "未知 session" in r["output"] or "不存在" in r["output"]


def _make_bg_session():
    """造一个'挂了 mailbox 的子代理 session' (模拟后台子代理, 不 spawn 真子代理)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.types import (
        AgentProfile, SubagentSession, get_session_manager,
    )
    s = SubagentSession.create("parent-1", AgentProfile.GENERAL, "bg task")
    s.state = "running"
    # 挂 mailbox (后台子代理 spawn_background 会 get_mailbox; 这里模拟注册)
    _mb.get_mailbox(s.session_id)
    # 存入全局 session manager (list_agents 靠它查 state/phase)
    mgr = get_session_manager()
    mgr._sessions[s.session_id] = s
    mgr._parent_index.setdefault("parent-1", []).append(s.session_id)
    return s


def _cleanup_session(s):
    """从全局 session manager + mailbox 注册表删掉测试造的 session (防跨用例残留)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.types import get_session_manager
    mgr = get_session_manager()
    mgr._sessions.pop(s.session_id, None)
    if "parent-1" in mgr._parent_index:
        mgr._parent_index["parent-1"] = [
            cid for cid in mgr._parent_index["parent-1"] if cid != s.session_id
        ]
    _mb.release_mailbox(s.session_id)


@pytest.mark.asyncio
async def test_followup_trigger_success():
    """已知后台子代理 + trigger=True → 成功, mailbox depth=1, delivery=trigger。"""
    from core.multi_agent_v2.agents.subagent.spawn import followup_task
    s = _make_bg_session()
    r = await followup_task(
        session_id=s.session_id, message="再擦下厨房", trigger=True,
    )
    assert r["success"] is True
    assert r["delivery"] == "trigger"
    assert r["depth"] == 1
    _cleanup_session(s)


@pytest.mark.asyncio
async def test_followup_queue_success():
    """trigger=False → delivery=queue (排队不唤醒)。"""
    from core.multi_agent_v2.agents.subagent.spawn import followup_task
    s = _make_bg_session()
    r = await followup_task(session_id=s.session_id, message="排一条", trigger=False)
    assert r["success"] is True
    assert r["delivery"] == "queue_only", "trigger=False 须走 QUEUE_ONLY (排队不唤醒)"
    _cleanup_session(s)


@pytest.mark.asyncio
async def test_followup_rejects_root_or_non_mailbox():
    """红线: 主代理/无 mailbox 的 session → 拒绝 (禁 target root)。

    造一个'存在但没挂 mailbox'的 session (模拟同步 task 子代理 / 主代理),
    followup 须拒绝而非静默入队。
    """
    from core.multi_agent_v2.agents.subagent.types import (
        AgentProfile, SubagentSession, get_session_manager,
    )
    s = SubagentSession.create("parent-x", AgentProfile.EXPLORE, "sync task")
    s.state = "running"
    mgr = get_session_manager()
    mgr._sessions[s.session_id] = s
    # 注意: 不挂 mailbox → 模拟"非后台子代理"

    from core.multi_agent_v2.agents.subagent.spawn import followup_task
    r = await followup_task(session_id=s.session_id, message="hi", trigger=True)
    assert r["success"] is False
    assert "拒绝" in r["output"] or "不是可追加" in r["output"]


# ── list_agents 活字段与过滤 ────────────────────────────


def test_list_agents_empty_when_none():
    """无在跑后台子代理 → live=0 (不串到其它用例: 先清 mailbox 注册表)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    _saved = dict(_mb._mailboxes)
    _mb._mailboxes.clear()
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        r = asyncio.run(list_agents())
        assert r["success"] is True
        assert r["live"] == 0
    finally:
        _mb._mailboxes = _saved


def test_list_agents_includes_phase_and_mailbox():
    """list_agents 须带 phase (方案②) + mailbox_depth (方案③) 两个活字段。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    s = _make_bg_session()
    s.phase = "acting"  # 方案②: 模拟子代理正在执行
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        r = asyncio.run(list_agents())
        assert r["success"] is True
        assert r["live"] == 1, f"应有 1 个在跑子代理, 实际 {r['live']}"
        entry = r["agents"][0]
        assert entry["session_id"] == s.session_id
        assert entry["state"] == "running"
        assert "phase" in entry, "须含 phase 活字段 (方案②)"
        assert entry["phase"] == "acting"
        assert "mailbox_depth" in entry, "须含 mailbox_depth 活字段 (方案③)"
    finally:
        _cleanup_session(s)


def test_list_agents_prefix_filter():
    """prefix 过滤: 前缀不匹配的子代理不列出。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    s = _make_bg_session()
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        # 用不匹配的前缀 → 过滤掉
        r = asyncio.run(list_agents(prefix="zzz_no_match"))
        assert r["live"] == 0, "前缀不匹配须过滤掉"
        # 用匹配前缀 → 命中
        r2 = asyncio.run(list_agents(prefix=s.session_id[:4]))
        assert r2["live"] == 1, "前缀匹配须命中"
    finally:
        _cleanup_session(s)


def test_release_mailbox_removes_from_live():
    """release_mailbox 后该 session 从 live_mailboxes 消失 (防泄漏)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    s = _make_bg_session()
    assert s.session_id in _mb.live_mailboxes()
    _mb.release_mailbox(s.session_id)
    assert s.session_id not in _mb.live_mailboxes(), "release 后须从 live 表消失"
    # 清理 _sessions (防串到其它用例)
    from core.multi_agent_v2.agents.subagent.types import get_session_manager
    get_session_manager()._sessions.pop(s.session_id, None)
