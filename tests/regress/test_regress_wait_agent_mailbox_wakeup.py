"""方案① 回归守卫: wait_agent "等任意后台子代理 mailbox 有更新" 语义

对齐 codex multi_agents_v2 wait_agent (wait.rs): 不带 targets, 监听"任意 live agent 的
mailbox 更新", 到点只回摘要 (哪几个有动静 + 各自 phase), 不拖全文。

红线 (AGENTS.md 单一来源 + 不破坏现有守卫):
  1. 无后台子代理时 → 返回提示 (先用 task(background=True) 派再等), 不阻塞。
  2. 命中时 → 返回 hit 列表 + 摘要含 session_id[:8]/state/phase/mailbox_depth, 不拖全文。
  3. 到 timeout_max 仍无更新 → 回 timed_out 列表 (谁一直没动)。
  4. 底层 wait_mailbox_update: 轮询命中即提前返回, 超时回 (hit, timed_out) 元组。

守卫目标 (TDD 先红后绿):
  - test_wait_returns_hint_when_no_background_agents
  - test_wait_hits_when_mailbox_enqueued
  - test_wait_times_out_when_no_update
  - test_wait_mailbox_update_underlying_primitive
"""
import asyncio
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))


def _reset_mailboxes():
    """清 mailbox 全局注册表, 防跨测试泄漏 (对齐 followup/list 守卫同款)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    _mb._mailboxes.clear()


def test_wait_returns_hint_when_no_background_agents():
    """无后台子代理 → 返回提示, 不阻塞 (timeout_min/max 不影响: 候选空直接返回)"""
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent.spawn import wait_agent

    out = asyncio.run(wait_agent(timeout_min=0, timeout_max=0))
    assert out["success"] is True, f"无后台子代理时应 success: {out}"
    assert out["hit"] == [], "无后台子代理时 hit 应为空"
    assert "task(background=True)" in out["output"], (
        f"无后台子代理时输出应提示先派 task(background=True): {out['output']!r}"
    )


def test_wait_hits_when_mailbox_enqueued():
    """挂一个后台子代理 mailbox, enqueue 一条 followup → wait_agent 命中 (非全文拖回)"""
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.mailbox import InterAgentMessage, DeliveryMode
    from core.multi_agent_v2.agents.subagent.spawn import wait_agent

    sid = "ab" + "c" * 24  # 32 位 session_id
    mb = _mb.get_mailbox(sid)
    mb.enqueue(InterAgentMessage(author_session="root", content="追加指令 X", kind="new_task"),
               mode=DeliveryMode.TRIGGER)

    out = asyncio.run(wait_agent(timeout_min=0, timeout_max=1))
    assert out["success"] is True
    assert sid in out["hit"], f"enqueue 后 wait 应命中该 sid: {out}"
    assert "state=" in out["output"] and "phase=" in out["output"], (
        f"摘要应含 state/phase 字段: {out['output']!r}"
    )
    _reset_mailboxes()


def test_wait_times_out_when_no_update():
    """挂了 mailbox 但一直无更新 → 到 timeout_max 回 timed_out (谁一直没动)"""
    _reset_mailboxes()
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.spawn import wait_agent

    sid = "de" + "f" * 24
    _mb.get_mailbox(sid)  # 建 mailbox 但入队为空

    out = asyncio.run(wait_agent(timeout_min=0, timeout_max=1))
    assert out["success"] is True
    assert sid in out["timed_out"], f"无更新时 sid 应进 timed_out: {out}"
    assert out["hit"] == []
    assert "一直没动" in out["output"], f"超时摘要应报'一直没动': {out['output']!r}"
    _reset_mailboxes()


def test_wait_mailbox_update_underlying_primitive():
    """底层 wait_mailbox_update: 命中提前返回 + 超时回 (hit, timed_out) 元组"""
    _reset_mailboxes()
    import time as _t
    from core.multi_agent_v2.agents.subagent import mailbox as _mb
    from core.multi_agent_v2.agents.subagent.mailbox import InterAgentMessage, DeliveryMode

    sid_a = "aa" + "a" * 24  # 会命中
    sid_b = "bb" + "b" * 24  # 一直不动
    _mb.get_mailbox(sid_a).enqueue(
        InterAgentMessage(author_session="root", content="x", kind="message"),
        mode=DeliveryMode.TRIGGER,
    )
    _mb.get_mailbox(sid_b)  # 建但空

    # 命中: sid_a 立即返回
    t0 = _t.monotonic()
    hit, timed_out = asyncio.run(_mb.wait_mailbox_update([sid_a, sid_b], timeout=30))
    elapsed = _t.monotonic() - t0
    assert sid_a in hit, f"sid_a 应命中: hit={hit}"
    assert sid_b in timed_out, f"sid_b 无更新应进 timed_out: timed_out={timed_out}"
    assert elapsed < 5, f"命中应提前返回 (不等到 30s), 实际 {elapsed:.1f}s"
    _reset_mailboxes()

    # 纯超时: 两个都空 → 到点回 (空 hit, 全 timed_out)
    sid_c = "cc" + "c" * 24
    _mb.get_mailbox(sid_c)
    t0 = _t.monotonic()
    hit2, timed_out2 = asyncio.run(_mb.wait_mailbox_update([sid_c], timeout=0.5))
    elapsed2 = _t.monotonic() - t0
    assert hit2 == [] and sid_c in timed_out2, f"纯超时应回空 hit + 全 timed_out: {hit2},{timed_out2}"
    assert 0.4 <= elapsed2 <= 2.0, f"超时应等待到 ~0.5s, 实际 {elapsed2:.1f}s"
    _reset_mailboxes()


def test_wait_agent_tool_registered_in_v2():
    """wait_agent 已注册进 _SANDBOX_TOOL_DEFS (主代理命名空间, discover_all 时并入 V2 ToolRegistry)"""
    from core.multi_agent_v2.tools.tool_registry import _SANDBOX_TOOL_DEFS
    names = [t.name for t in _SANDBOX_TOOL_DEFS]
    assert "wait_agent" in names, (
        f"wait_agent 应在 _SANDBOX_TOOL_DEFS, 现有含: {names[:30]}"
    )
    td = next(t for t in _SANDBOX_TOOL_DEFS if t.name == "wait_agent")
    assert td.tags and "wait" in td.tags, "wait_agent tags 应含 'wait'"
    assert td.handler is not None, "wait_agent handler 应非空"
    # handler 可 import 且签名匹配 (对齐 spawn.wait_agent)
    import inspect
    from core.multi_agent_v2.tools.tool_registry import _handle_wait_agent
    assert inspect.iscoroutinefunction(_handle_wait_agent), "wait_agent handler 应为 async"


def test_peek_mailbox_no_rebuild_after_release():
    """peek_mailbox 只读不重建 — 防 spawn.wait_agent 拼摘要时对已 release 的 sid
    走 get_mailbox 凭空重建空 mailbox (泄漏 + 被 live_mailboxes 误判为在跑)。

    根因 (2026-10-14): spawn.py:1995 调 _mb.peek_mailbox(sid) 但 mailbox.py 从未定义
    该函数 (c3361e1 方案① 漏加), 触发 AttributeError 崩掉整个 wait_agent 路径。
    修: mailbox.py 补 peek_mailbox (return _mailboxes.get, 不建)。"""
    from core.multi_agent_v2.agents.subagent import mailbox as _mb

    sid = "pp" + "p" * 24
    _mb._mailboxes.clear()

    # 1) 存在的 sid → peek 返回同一实例
    mb = _mb.get_mailbox(sid)
    assert _mb.peek_mailbox(sid) is mb, "peek 应返回已存在的 mailbox 实例"

    # 2) 释放后 peek → None (不重建)
    _mb.release_mailbox(sid)
    assert sid not in _mb._mailboxes, "release 后应不在注册表"
    assert _mb.peek_mailbox(sid) is None, (
        "peek 已 release 的 sid 应返回 None, 不得重建 (否则泄漏 + live 误判)"
    )

    # 3) peek 纯只读: 调它不会把 sid 塞回注册表
    _mb.peek_mailbox(sid)
    assert sid not in _mb._mailboxes, "peek 是只读, 不得写注册表"
    _mb._mailboxes.clear()
