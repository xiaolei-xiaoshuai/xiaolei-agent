"""2026-10-29 | fleet 面板"仪表盘"太抽象 (用户: "它不能像组对话一样吗?")
根因: 事件总线 9 种 kind 里只有 MESSAGE 带文本, 而 MESSAGE 只在
      followup_task / interrupt_agent 两处发布 —— 子代理自己说的话
      **一个字都没进总线**, 面板只能画 label/task/state/轮次/当前工具名。
修复: ① events 加 SAY kind + say_from_ctx (react_core 每轮 LLM 后发);
      ② fleet_view 加 render_conversation (按智能体分段的对话时间线);
      ③ fleet_state 加 mode (chat 默认 / cards 回退), v 键切换。

不变量 (本守卫钉死):
  - SAY 是纯内容事件, 绝不改变 agents() 快照的 state/rounds (只刷 last_ts)
  - SAY 文本有上限 (环形缓冲 1000 条, 单条不能无界)
  - 默认 mode = chat (用户拍板"默认对话")
  - mode=cards 必须仍走旧渲染 (回退通道不能被新视图吃掉)
  - 分段: 每个子代理一个段落, 段内只有它自己的话 (不串场)
"""
from __future__ import annotations

import time
import types

import pytest

from core.multi_agent_v2.agents.subagent.events import (
    MAIN_AGENT_SID,
    AgentEvent,
    AgentEventBus,
    EventKind,
    agent_from_ctx,
)


def _ev(sid="sub1", label="analyze", task="分析 REA", kind=EventKind.STATE,
        data=None, ts=None):
    return AgentEvent(time.time() if ts is None else ts, sid, label, task,
                      kind, data or {})


def _tool_pair(sid, tool, args, ok, summary, ts=0.0):
    return [
        _ev(sid=sid, kind=EventKind.TOOL_START,
            data={"tool": tool, "args_summary": args, "intent": f"要看 {args}"}, ts=ts),
        _ev(sid=sid, kind=EventKind.TOOL_END,
            data={"tool": tool, "ok": ok, "result_summary": summary}, ts=ts + 0.1),
    ]


class TestSayEvent:
    def test_say_kind_exists(self):
        assert EventKind.SAY == "say"

    def test_say_from_ctx_emits_text(self):
        from core.multi_agent_v2.agents.subagent.events import say_from_ctx

        bus = AgentEventBus()
        ctx = types.SimpleNamespace(_is_subagent=True, session_id="sub1",
                                    task_description="分析 REA")
        evs = []

        # 直接对模块单例挂 hook 太脏 — 用 monkeypatch 换 get_event_bus
        import core.multi_agent_v2.agents.subagent.events as _ev_mod
        original = _ev_mod.get_event_bus
        _ev_mod.get_event_bus = lambda: bus
        try:
            say_from_ctx(ctx, "我先看 REA 目录结构")
        finally:
            _ev_mod.get_event_bus = original

        evs = bus.drain_recent(10)
        assert len(evs) == 1
        assert evs[0].kind == EventKind.SAY
        assert evs[0].agent_sid == "sub1"
        assert "REA 目录结构" in evs[0].data["text"]

    def test_say_from_ctx_clips_long_text(self):
        from core.multi_agent_v2.agents.subagent import events as _ev_mod

        bus = AgentEventBus()
        original = _ev_mod.get_event_bus
        _ev_mod.get_event_bus = lambda: bus
        try:
            _ev_mod.say_from_ctx(
                types.SimpleNamespace(_is_subagent=True, session_id="sub1"),
                "字" * 5000)
        finally:
            _ev_mod.get_event_bus = original
        text = bus.drain_recent(10)[0].data["text"]
        assert len(text) <= _ev_mod._SAY_CAP

    def test_say_from_ctx_ignores_blank(self):
        from core.multi_agent_v2.agents.subagent import events as _ev_mod

        bus = AgentEventBus()
        original = _ev_mod.get_event_bus
        _ev_mod.get_event_bus = lambda: bus
        try:
            _ev_mod.say_from_ctx(
                types.SimpleNamespace(_is_subagent=True, session_id="sub1"), "   \n  ")
        finally:
            _ev_mod.get_event_bus = original
        assert bus.drain_recent(10) == []

    def test_say_does_not_mutate_snapshot_state(self):
        """SAY 是纯内容 — 绝不能把 error/completed 状态刷回 running。"""
        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.RESULT,
                        data={"success": False, "state": "error", "error": "LLM 超时"}))
        bus.publish(_ev(kind=EventKind.SAY, data={"text": "我还在想"}, ts=time.time() + 1))
        card = bus.agents()[0]
        assert card["state"] == "error"
        assert card["error"] == "LLM 超时"

    def test_main_agent_sid_resolved_by_agent_from_ctx(self):
        sid, _label, _task = agent_from_ctx(types.SimpleNamespace(_is_subagent=False))
        assert sid == MAIN_AGENT_SID


class TestRenderConversation:
    def _bus_with_one_sub(self):
        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.STATE, data={"state": "running"}))
        bus.publish(_ev(kind=EventKind.SAY, data={"text": "先摸一下 REA 目录结构"}), )
        for e in _tool_pair("sub1", "search_files", "*.json", True, "12 个文件"):
            bus.publish(e)
        return bus

    def test_renders_said_text_and_tool_result(self):
        from cli.fleet_view import render_conversation

        lines = render_conversation(self._bus_with_one_sub(), area="sub")
        text = "\n".join("".join(t for _s, t in ln) for ln in lines)
        assert "先摸一下 REA 目录结构" in text, "子代理说的话必须出现在对话视图"
        assert "search_files" in text
        assert "12 个文件" in text, "工具结果摘要必须显示 (旧卡片只显示工具名)"

    def test_empty_bus_gives_friendly_hint(self):
        from cli.fleet_view import render_conversation

        lines = render_conversation(AgentEventBus(), area="sub")
        text = "\n".join("".join(t for _s, t in ln) for ln in lines)
        assert lines, "空态也必须有内容 (不能返回空列表导致面板塌成 0 行)"
        assert "暂无" in text or "还没有" in text

    def test_sections_grouped_per_agent(self):
        """按子代理分段: 两个子代理 → 两段, 段内不串场。"""
        from cli.fleet_view import render_conversation

        bus = AgentEventBus()
        bus.publish(_ev(sid="suba", label="alpha", kind=EventKind.STATE,
                        data={"state": "running"}, ts=1.0))
        bus.publish(_ev(sid="suba", label="alpha", kind=EventKind.SAY,
                        data={"text": "ALPHA说话"}, ts=1.1))
        bus.publish(_ev(sid="subb", label="beta", kind=EventKind.STATE,
                        data={"state": "running"}, ts=2.0))
        bus.publish(_ev(sid="subb", label="beta", kind=EventKind.SAY,
                        data={"text": "BETA说话"}, ts=2.1))

        lines = render_conversation(bus, area="sub")
        text = "\n".join("".join(t for _s, t in ln) for ln in lines)
        ia, ib = text.find("ALPHA说话"), text.find("BETA说话")
        assert ia != -1 and ib != -1
        # 最近活动在上 → beta 段在前
        assert ib < ia, "段序应是最近活动在上 (beta 先)"
        # alpha 段里不能出现 beta 的话: 切出 beta 段做检查
        beta_seg = text[ib:ia]
        assert "ALPHA说话" not in beta_seg

    def test_result_summary_shown_as_ending(self):
        from cli.fleet_view import render_conversation

        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.STATE, data={"state": "running"}, ts=1.0))
        bus.publish(_ev(kind=EventKind.RESULT,
                        data={"success": False, "state": "error",
                              "error": "LLM 调用超时", "summary": "已确认构建入口 build.js"},
                        ts=2.0))
        text = "\n".join("".join(t for _s, t in ln)
                         for ln in render_conversation(bus, area="sub"))
        assert "已确认构建入口 build.js" in text
        assert "LLM 调用超时" in text


class TestModeSwitch:
    def test_default_mode_is_chat(self):
        from cli.fleet_state import FleetState

        assert FleetState().mode == "chat"

    def test_toggle_mode_flips(self):
        from cli.fleet_state import FleetState, toggle_mode

        s = FleetState()
        assert toggle_mode(s) and s.mode == "cards"
        assert toggle_mode(s) and s.mode == "chat"

    def test_toggle_mode_tolerates_missing_attr(self):
        """覆盖层测试用 SimpleNamespace 构造 guard — 缺 mode 也不能炸。"""
        from cli.fleet_state import toggle_mode

        g = types.SimpleNamespace()
        assert toggle_mode(g) is True
        assert g.mode == "cards"

    def test_render_mode_cards_keeps_old_view(self):
        """mode=cards 必须仍走旧渲染 (回退通道不许被新视图吃掉)。"""
        from cli.fleet_view import render

        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.SAY, data={"text": "只在这句里"}))
        cards = render("sub", bus, mode="cards")
        chat = render("sub", bus, mode="chat")
        cards_text = "\n".join("".join(t for _s, t in ln) for ln in cards)
        chat_text = "\n".join("".join(t for _s, t in ln) for ln in chat)
        assert "子代理区" in cards_text, "卡片视图标题不该变"
        assert "只在这句里" in chat_text
        assert cards != chat

    def test_dispatch_key_v_toggles_mode(self):
        from cli.fleet_live import _dispatch_key

        g = types.SimpleNamespace(open=True, area="sub", view="split", cursor=0,
                                  expanded="", expand_all=False, mode="chat",
                                  bus=AgentEventBus())
        assert _dispatch_key(g, "v") is True
        assert g.mode == "cards"

    def test_hint_mentions_mode_key(self):
        from cli.fleet_view import hint

        assert "v" in hint("sub", 2, 0)


class TestReactCoreWiring:
    def test_react_core_emits_say(self):
        """源码级守卫: on_tool_invoke 拿到 _reply_text 后必须发 SAY。

        行为级测试要起完整 router/ReAct 循环, 代价高且易 flaky — 这里钉接线点
        (与 test_regress_fleet_live_wiring.py 同款源码读断言约定)。
        """
        import inspect, re
        from core.multi_agent_v2.agents import react_core

        src = inspect.getsource(react_core)
        assert "say_from_ctx" in src, "react_core 必须调 say_from_ctx 发本轮发言"
        # 在同一函数内, on_tool_invoke 里, 必须在 _reply_text 赋值之后发 SAY.
        # 两者在文件里可能出现多处, 我们检查至少存在一个说_call 在某个文本赋值之后。
        text_reps = [m.start() for m in re.finditer(r"_reply_text = _extracted_text or _reply", src)]
        say_calls = [m.start() for m in re.finditer(r"say_from_ctx", src)]
        assert text_reps and say_calls, "Missing pattern"
        assert any(sc > tr for sc in say_calls for tr in text_reps), \
            "No say_from_ctx after _reply_text = _extracted_text or _reply"

