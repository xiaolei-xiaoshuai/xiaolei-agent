"""回归: 方案③ list_agents — 动态"谁在跑、跑到哪"视图。

与 get_children (types.py 静态快照) 的差异:
  - list_agents 只列"挂了 mailbox 的后台子代理" (有持续操控语义的)
  - 每项多 phase (方案②) + mailbox_depth (方案③) 两个活字段
  - 默认只列 running, include_completed 控制全量

守卫目标 (hermetic, 不 spawn 真子代理):
  1) 无后台子代理 → live=0, agents=[]
  2) 有 running 后台子代理 → 列出且含 phase + mailbox_depth
  3) state=completed 的子代理: 默认不列; include_completed=True 才列
  4) profile 字段值来自 AgentProfile.value
  5) task 字段截断到 80 字
"""
import asyncio
import pytest


def _bg_session(state="running", phase="acting", task="长任务描述", sid=None):
    """造一个挂 mailbox 的后台子代理 session (模拟 spawn_background)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.types import (
        AgentProfile, SubagentSession, get_session_manager,
    )
    s = SubagentSession.create("p-root", AgentProfile.BUILD, task)
    s.state = state
    s.phase = phase
    if sid:
        s.session_id = sid
    _mb.get_mailbox(s.session_id)
    mgr = get_session_manager()
    mgr._sessions[s.session_id] = s
    mgr._parent_index.setdefault("p-root", []).append(s.session_id)
    return s


def _cleanup(s):
    """从全局 session manager + mailbox 注册表删掉测试造的 session (防跨用例残留)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.types import get_session_manager
    mgr = get_session_manager()
    mgr._sessions.pop(s.session_id, None)
    if "p-root" in mgr._parent_index:
        mgr._parent_index["p-root"] = [
            cid for cid in mgr._parent_index["p-root"] if cid != s.session_id
        ]
    _mb.release_mailbox(s.session_id)


def test_list_agents_no_background_returns_zero():
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    _saved = dict(_mb._mailboxes)
    _mb._mailboxes.clear()
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        r = asyncio.run(list_agents())
        assert r["success"] is True
        assert r["live"] == 0
        assert r["agents"] == []
    finally:
        _mb._mailboxes = _saved


def test_list_agents_running_includes_live_fields():
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    s = _bg_session(state="running", phase="verifying")
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        r = asyncio.run(list_agents())
        assert r["live"] == 1
        a = r["agents"][0]
        assert a["session_id"] == s.session_id
        assert a["state"] == "running"
        assert a["profile"] == "build"          # AgentProfile.BUILD.value
        assert a["phase"] == "verifying"          # 方案② 活字段
        assert "mailbox_depth" in a              # 方案③ 活字段
        assert a["mailbox_depth"] == 0
    finally:
        _cleanup(s)


def test_list_agents_completed_hidden_by_default():
    """state=completed 的子代理默认不列; include_completed=True 才列。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    s = _bg_session(state="completed", phase="wrapping")
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        # 默认: completed 不列
        r = asyncio.run(list_agents())
        assert r["live"] == 0, "completed 子代理默认须隐藏"
        # include_completed=True: 列出
        r2 = asyncio.run(list_agents(include_completed=True))
        assert r2["live"] == 1, "include_completed=True 须列出 completed"
        assert r2["agents"][0]["state"] == "completed"
    finally:
        _cleanup(s)


def test_list_agents_task_truncated_to_80():
    """task 字段截断到 80 字 (防超长 task 撑爆列表)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    long_task = "x" * 200
    s = _bg_session(state="running", task=long_task)
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        r = asyncio.run(list_agents())
        # list_agents 只列 running; 此时只有 s 一个 → agents[0] 是 s
        assert r["agents"][0]["session_id"] == s.session_id, "须命中本用例造的 session"
        assert r["agents"][0]["task"] == "x" * 80, "task 须截断到 80 字"
    finally:
        _cleanup(s)


def test_list_agents_prefix_filter_case():
    """prefix 过滤 (codex path_prefix 语义)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    s = _bg_session(state="running", sid="abcdef123456")
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        # 匹配前缀 → 命中
        assert asyncio.run(list_agents(prefix="abcdef"))["live"] == 1
        # 不匹配前缀 → 过滤
        assert asyncio.run(list_agents(prefix="ffff"))["live"] == 0
    finally:
        _cleanup(s)
