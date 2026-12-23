"""守卫: /agent enter 实时化 + fleet 面板 ENTER 切入 + ESC 退子视角 (2026-10-30).

背景 (用户拍板「要 OpenCode 那种」):
  切进子代理会话不该只是「── 上次对话 ──」折叠摘要 —— 9 条工具流水「不进模型」
  也没给人看; 在跑的子代理切入后更要实时跟着刷。OpenCode 形态 = 点进去就是
  它的完整对话流(带思考/等待/工具), 在跑就实时跟随, ESC 回主会话。

本守卫锁四件事:
  1. REPL(默认)切入「在跑」会话 → 自动接 watch_subagent 实时跟随;
  2. 单命令模式(cli.noninteractive=True)切入 → 只铺快照不轮询(防卡死),
     且提示 /agent watch;
  3. fleet 面板 sub 区 ENTER = 切入光标卡会话; ESC 在子视角 = /agent exit;
  4. cli.py 非交互分支打 noninteractive 标志 (source 断言)。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from cli.handlers.task_handler import TaskHandler


class _FakeCli:
    def __init__(self):
        self.session_id = "main0001"
        self.chat_history = []
        self.subagent_focus = None
        self.switched = []
        self.noninteractive = False

    def switch(self, sid):
        self.switched.append(sid)
        self.session_id = sid
        self.chat_history = [{"role": "user", "content": f"历史@{sid}"}]
        self.subagent_focus = None


def _handler(monkeypatch, sess):
    cli = _FakeCli()

    class _Mgr:
        def get(self, sid):
            return sess if sess and getattr(sess, "session_id", "") == sid else None

        def __iter__(self):
            return iter([sess] if sess else [])

    monkeypatch.setattr(
        "core.multi_agent_v2.agents.subagent.types.get_session_manager",
        lambda: _Mgr(),
    )
    monkeypatch.setattr(
        "cli.subagent_view.resolve_inner_session",
        lambda x: "1b31047cec79" if str(x or "").strip() else "",
    )
    monkeypatch.setattr(
        "cli.agent_peek.resolve_recent", lambda idx: "1b31047cec79"
    )
    monkeypatch.setattr(
        "cli.agent_peek.looks_like_index", lambda x: str(x).isdigit()
    )
    monkeypatch.setattr(
        "cli.subagent_view.print_transcript_once", lambda *a, **k: 0
    )

    h = TaskHandler(cli)

    def _switch_to(sid):
        cli.subagent_focus = None
        cli.switch(sid)
        return True

    h._switch_to = _switch_to
    return h, cli


class _RunningSess:
    session_id = "1b31047cec79"
    parent_session_id = "3dc8de08"
    state = "running"
    task_description = "统计回归测试文件"
    metadata = {"partial": {"did_read": ["/a.py"], "did_write": []}}


def test_enter_running_follows_live_in_repl(monkeypatch, capsys):
    """REPL 切入「在跑」会话 → 自动接 watch_subagent 实时跟随 (核心诉求)。"""
    h, cli = _handler(monkeypatch, _RunningSess())
    called = []

    async def _fake_watch(sid, **kw):
        called.append(sid)
        return 3

    monkeypatch.setattr("cli.subagent_view.watch_subagent", _fake_watch)
    asyncio.run(h._enter_subagent("1b31047c"))

    assert called == ["1b31047cec79"], "REPL 切入在跑会话必须接实时跟随"
    out = capsys.readouterr().out
    assert "实时跟随" in out
    assert cli.subagent_focus and cli.subagent_focus["session_id"] == "1b31047cec79"


def test_enter_running_noninteractive_never_polls(monkeypatch, capsys):
    """单命令模式切入在跑会话 → 只铺快照, 绝不轮询 (跑完即退, 轮询会卡到看门狗)。"""
    h, cli = _handler(monkeypatch, _RunningSess())
    cli.noninteractive = True
    called = []

    async def _boom(sid, **kw):
        called.append(sid)
        return 0

    monkeypatch.setattr("cli.subagent_view.watch_subagent", _boom)
    asyncio.run(h._enter_subagent("1b31047c"))

    assert not called, "noninteractive 模式绝不进 watch 轮询"
    out = capsys.readouterr().out
    assert "/agent watch" in out, "必须提示实时看的入口"


def test_cli_noninteractive_flag_wired():
    """cli.py 非交互分支必须打 noninteractive 标志 (enter 分流的依据)。"""
    src = (Path(__file__).resolve().parents[2] / "cli.py").read_text(encoding="utf-8")
    assert "cli.noninteractive = True" in src, (
        "cli.py _run_noninteractive_async 缺 noninteractive 标志 — "
        "单命令模式跑 /agent enter 会卡进轮询"
    )


# ── pt_app: fleet 面板 ENTER 切入 + ESC 退子视角 ─────────────────────────

def _pt_sess():
    from cli.pt_app import PTInputSession
    from cli.command_parser import CommandParser

    class FakeCli:
        command_parser = CommandParser()
        session_provider = None
        subagent_focus = None

    return PTInputSession(FakeCli(), persistent=True)


def _bus_two_subs():
    from core.multi_agent_v2.agents.subagent.events import (
        AgentEvent, AgentEventBus, EventKind)
    bus = AgentEventBus()
    for sid in ("saaa111", "bbbb222"):
        bus.publish(AgentEvent(0.0, sid, sid[:6], "任务", EventKind.STATE.value,
                               {"state": "running"}))
    return bus


def test_fleet_enter_submits_agent_enter():
    """2026-10-30 二次修：⏎ = 永远"看"（本地聚焦, 不切会话, 不排队）。

    旧语义锁 `/agent enter <sid>` 入队（⏎ 切会话）；现在"看"和"切"彻底解耦 ——
    ⏎ 走本地聚焦（`_enter_view_focus`），要"切进会话"走底栏 `⛨ sub` 的
    `/agent enter` 通道（另一条路, 各管各的）。本守卫迁移到新语义:
    断言 ⏎ **不入队** + 进入聚焦窗口（`_view_focus_sid` 非空）+ 面板收。
    """
    s = _pt_sess()
    s._fleet_bus = _bus_two_subs()
    s._fleet_area, s._fleet_cursor = "sub", 0
    s._show_fleet_view = True
    s._fleet_enter()
    assert s._view_focus_sid == "saaa111", "⏎ 必须进本地聚焦窗口, 不切会话"
    assert s._show_fleet_view is False, "进聚焦时面板应收起"
    # 关键: ⏎ 不入队（不排队到本轮结束 = 不"按了没反应"）
    if s._line_queue is not None:
        assert s._line_queue.empty(), f"⏎ 本地聚焦不得提交命令, 队列里还有 {list(s._line_queue._queue)}"


def test_escape_exits_subagent_focus():
    """子视角 + 无面板/模态 → ESC 自动提交 /agent exit 回主会话。"""
    s = _pt_sess()
    s.cli.subagent_focus = {"session_id": "x", "parent": "p"}
    assert s._escape_subagent_exit() is True
    assert s._line_queue.get_nowait() == "/agent exit"


def test_escape_noop_without_focus_or_when_panel_open():
    s = _pt_sess()
    assert s._escape_subagent_exit() is False, "无子视角不触发"
    s.cli.subagent_focus = {"session_id": "x", "parent": "p"}
    s._show_command_panel = True
    assert s._escape_subagent_exit() is False, "面板开着时 ESC 只收面板"
