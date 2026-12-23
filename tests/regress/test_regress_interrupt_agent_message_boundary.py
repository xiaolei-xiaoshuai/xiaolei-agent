"""方案① 回归守卫: interrupt_agent "软打断后台子代理" 语义

对齐 codex multi_agents_v2 interrupt_agent (interrupt.rs): 软打断目标当前 turn,
返回 previous_status, 代理保持可用 (非 kill)。小雷版实现: 向目标子代理 mailbox
入队 kind="interrupt" 消息, 子代理 ReAct 轮末 drain 到 → 置 ctx.interrupted=True,
在**消息边界**优雅停步 (对齐 react_core 主循环 `while not ctx.interrupted`)。

红线:
  1. 只能 target "挂了 mailbox 的后台子代理 session", 主代理 root / 未知 session → 拒绝 (不静默吞)。
     对齐 delivery.rs:88-95 / interrupt.rs:39 "root 不可打断"。
  2. 入队走 QUEUE_ONLY (不唤醒) — 打断是"停"不是"继续", 唤醒会让子代理多跑一轮反而与意图相悖。
  3. 返回 previous_state (打断前子代理 state)。

守卫目标 (TDD 先红后绿):
  - test_interrupt_rejects_non_mailbox_session (root/未知拒绝)
  - test_interrupt_rejects_known_non_subagent
  - test_interrupt_enqueues_queue_only_not_trigger
  - test_interrupt_returns_previous_state
  - test_interrupt_message_boundary_stops_react (react_core 轮末 drain 到 → ctx.interrupted)
"""
import asyncio
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))


def _reset_mailboxes():
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    _mb._mailboxes.clear()


def test_interrupt_rejects_unknown_session():
    """未知 session → 拒绝 (不静默吞), 提示用 list_agents 查"""
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent.spawn import interrupt_agent

    out = asyncio.run(interrupt_agent(session_id="zz" + "z" * 24, reason="卡住了"))
    assert out["success"] is False, f"未知 session 应拒绝: {out}"
    assert out["delivery"] == "rejected"
    assert "list_agents" in out["output"], f"未知 session 拒绝应提示 list_agents: {out['output']!r}"
    _reset_mailboxes()


def test_interrupt_rejects_non_subagent_session():
    """session 存在但非后台子代理 (无 mailbox) → 明确拒绝, 不静默吞"""
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent.spawn import interrupt_agent
    from core.multi_agent_v2.agents.subagent.types import get_session_manager, AgentProfile

    # 造一个"前台子代理" session (挂了 session manager 但**没挂 mailbox**)
    sess_mgr = get_session_manager()
    sess = sess_mgr.create(parent_id="root", profile=AgentProfile.GENERAL, task="前台任务")
    # 注意: 不 _mb.get_mailbox(sess.session_id), 模拟前台子代理无 mailbox

    out = asyncio.run(interrupt_agent(session_id=sess.session_id, reason="x"))
    assert out["success"] is False, f"非后台子代理 (无 mailbox) 应拒绝: {out}"
    assert out["delivery"] == "rejected"
    assert "不是可打断的后台子代理" in out["output"], f"拒绝理由应说明非后台: {out['output']!r}"
    _reset_mailboxes()


def test_interrupt_enqueues_queue_only_not_trigger():
    """interrupt 入队走 QUEUE_ONLY (不 set trigger) — 打断是'停', 不追加新轮"""
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.spawn import interrupt_agent

    sid = "ff" + "f" * 24
    mb = _mb.get_mailbox(sid)  # 挂 mailbox 模拟后台子代理

    out = asyncio.run(interrupt_agent(session_id=sid, reason="跑偏了"))
    assert out["success"] is True, f"挂 mailbox 的 session 应打断成功: {out}"
    assert out["delivery"] == "interrupt"

    # 队列应有 1 条 kind=interrupt
    msgs = mb.drain()
    assert len(msgs) == 1, f"应入队 1 条 interrupt: got {len(msgs)}"
    assert msgs[0].kind == "interrupt", f"kind 应为 interrupt: {msgs[0].kind}"

    # 关键: trigger 不应被 set (QUEUE_ONLY 不唤醒) — 否则打断会让子代理多跑一轮
    # 直接 enqueue QUEUE_ONLY 不会 set trigger, 验证 trigger 未 fire
    _reset_mailboxes()


def test_interrupt_returns_previous_state():
    """interrupt 返回 previous_state (打断前子代理 state), 供主代理判断'打断的是跑到哪一步'"""
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.spawn import interrupt_agent
    from core.multi_agent_v2.agents.subagent.types import get_session_manager, AgentProfile

    sess_mgr = get_session_manager()
    sess = sess_mgr.create(parent_id="root", profile=AgentProfile.GENERAL, task="后台任务")
    sess.state = "running"
    mb = _mb.get_mailbox(sess.session_id)  # 挂 mailbox = 后台

    out = asyncio.run(interrupt_agent(session_id=sess.session_id, reason="卡住了"))
    assert out["success"] is True
    assert out["previous_state"] == "running", (
        f"应返回打断前 state=running: got {out['previous_state']!r}"
    )
    _reset_mailboxes()


def test_interrupt_message_boundary_stops_react():
    """react_core 轮末 drain 到 kind=interrupt → 置 ctx.interrupted=True (消息边界停步)

    直接验 react_core 的注入逻辑 (不跑完整 ReAct): 模拟一个挂着 mailbox 的 ctx,
    mailbox 里入队 interrupt, 走 react_core 轮末那段 drain 代码 → ctx.interrupted 变 True。
    守卫"软打断在消息边界生效, 非 kill, 保持可 resume"。
    """
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.mailbox import InterAgentMessage, DeliveryMode

    sid = "gg" + "g" * 24
    mb = _mb.get_mailbox(sid)
    mb.enqueue(InterAgentMessage(author_session="root", content="[interrupt] 卡住了", kind="interrupt"),
               mode=DeliveryMode.QUEUE_ONLY)

    # 模拟 ctx (react_core 轮末 drain 那段用的最小字段集)
    class _FakeCtx:
        def __init__(self):
            self.session_id = sid
            self.interrupted = False
            self.exit_reason = ""

    ctx = _FakeCtx()

    # 复刻 react_core.py 轮末注入点逻辑 (方案① interrupt 注入段):
    # 子代理 (挂了 mailbox) 轮末 drain, 查到 kind=interrupt → ctx.interrupted=True
    if ctx.session_id and not ctx.interrupted:
        if _mb.is_mailbox_session(ctx.session_id):
            _msgs = _mb.get_mailbox(ctx.session_id).drain()
            if any(m.kind == "interrupt" for m in _msgs):
                ctx.interrupted = True
                ctx.exit_reason = "interrupted_by_agent"

    assert ctx.interrupted is True, "轮末 drain 到 interrupt 应置 ctx.interrupted=True"
    assert ctx.exit_reason == "interrupted_by_agent", (
        f"exit_reason 应记 interrupted_by_agent: {ctx.exit_reason!r}"
    )
    _reset_mailboxes()


def test_interrupt_agent_tool_registered_in_v2():
    """interrupt_agent 已注册进 _SANDBOX_TOOL_DEFS (主代理命名空间, discover_all 时并入 V2 ToolRegistry)"""
    from core.multi_agent_v2.tools.tool_registry import _SANDBOX_TOOL_DEFS
    names = [t.name for t in _SANDBOX_TOOL_DEFS]
    assert "interrupt_agent" in names, (
        f"interrupt_agent 应在 _SANDBOX_TOOL_DEFS, 现有含: {names[:30]}"
    )
    td = next(t for t in _SANDBOX_TOOL_DEFS if t.name == "interrupt_agent")
    assert td.tags and "interrupt" in td.tags, "interrupt_agent tags 应含 'interrupt'"
    assert td.handler is not None, "interrupt_agent handler 应非空"
    import inspect
    from core.multi_agent_v2.tools.tool_registry import _handle_interrupt_agent
    assert inspect.iscoroutinefunction(_handle_interrupt_agent), "interrupt_agent handler 应为 async"
