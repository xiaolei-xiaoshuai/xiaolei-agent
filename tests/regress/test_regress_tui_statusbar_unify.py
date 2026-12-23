"""TUI P2 状态栏口径统一 — 回归守卫 (2026-10-18, 追 10-14 报告遗留项 2)。
三个根因:
  1. split/主区状态行重复: fleet_view.render_main 内置 status_line(MAIN) 行,
     覆盖层 _redraw fixed 行又追加同一行 → 分屏里同一串数字出现两次 (其中一次
     还被左栏 fit_segs 剪半), 设计稿§3 原则④ 要求"底部一行"。
  2. fleet_view.sub_status_line 靠正则反解析主段文本拿 "子代理x/y" 数字段 —
     字符串契约一旦变 (如插段/换序) 就静默退成 "子代理0/0"。改为
     events.main_spawn_segment() 共享口径 (单一来源, 无正则)。
  3. pt_app 空闲面板吃 render_main 的内置状态行; render_main 收掉后须由
     _render_fleet_panel 补回同一行, 否则面板少一行状态 (回归彩色面丢失)。

守卫: 修前红 / 修后绿。
"""
import inspect
import time
import types

from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent, AgentEventBus, EventKind, MAIN_AGENT_SID, status_line)

import cli.fleet_live as fl
from cli.fleet_live import _dispatch_key


def _bus_with_subs_and_main() -> AgentEventBus:
    """主代理 2 步工具 + orchestrate 派单 + 2 子代理卡 — split 视图数据面。"""
    bus = AgentEventBus()
    bus.publish(AgentEvent(0.0, MAIN_AGENT_SID, "main", "分析任务",
                           EventKind.STATE.value, {"state": "running"}))
    bus.publish(AgentEvent(0.1, MAIN_AGENT_SID, "main", "分析任务",
                           EventKind.TOOL_END.value,
                           {"tool": "orchestrate", "ok": False,
                            "result_summary": "派 2"}))
    bus.publish(AgentEvent(0.2, "aabb11223344", "explore", "概览",
                           EventKind.STATE.value,
                           {"state": "completed",
                            "orch": {"batch": "b1", "task_id": "d1"}}))
    bus.publish(AgentEvent(0.3, "ccdd55667788", "explore", "架构",
                           EventKind.STATE.value,
                           {"state": "error", "error": "轮次超限 硬杀",
                            "orch": {"batch": "b1", "task_id": "d2"}}))
    return bus


class TestSplitStatusRowExactlyOnce:
    """1. split 帧里主段状态行恰好出现 1 次 (旧实现 content+fixed 各一次 = 2)。"""

    def test_split_frame_status_row_once(self):
        bus = _bus_with_subs_and_main()
        frame_text, _ = self._redraw_capture(view="split", area="sub", bus=bus)
        sb = status_line(bus, MAIN_AGENT_SID)
        assert sb, "主段状态行非空"
        assert frame_text.count(sb) == 1, \
            f"主段状态行应恰好 1 次, 实际 {frame_text.count(sb)}: {frame_text[:400]!r}"

    def test_main_frame_status_row_once(self):
        bus = _bus_with_subs_and_main()
        frame_text, _ = self._redraw_capture(view="main", area="main", bus=bus)
        sb = status_line(bus, MAIN_AGENT_SID)
        assert frame_text.count(sb) == 1

    @staticmethod
    def _redraw_capture(**st):
        g = fl.FleetLiveGuard()
        g.bus = st["bus"]
        g.open = True
        for k in ("view", "area", "cursor"):
            setattr(g, k, st.get(k, "main" if k != "cursor" else 0))
        g.expanded, g.expand_all = "", False
        g.scroll = 0
        g._silence_buf, g._silence_fd = bytearray(), None
        captured = []
        g._write_term = lambda s: captured.append(s)
        fl.FleetLiveGuard._redraw(g)
        return (captured[-1] if captured else ""), g


class TestSubStatusLineNoRegexReparse:
    """2. sub_status_line 直接取共享口径 helper, 不再正则反解析主段串。"""

    def test_source_uses_shared_helper_not_regex(self):
        import cli.fleet_view as fv
        src = inspect.getsource(fv.sub_status_line)
        assert "main_spawn_segment" in src, "应改用 events.main_spawn_segment 共享口径"
        assert "re.search" not in src, "不得再正则反解析主段文本"

    def test_numbers_equal_to_main_segment(self):
        """子段 x/y 与主段口径恒等 (直接同源, 不经字符串解析)。"""
        from cli.fleet_view import sub_status_line
        from core.multi_agent_v2.agents.subagent.events import main_spawn_segment
        bus = _bus_with_subs_and_main()
        m = main_spawn_segment(bus)
        assert m in sub_status_line(bus)

    def test_empty_bus_parity(self):
        """空 bus: 主/子段都显示"子代理无" (C4 口径保持)。"""
        from cli.fleet_view import sub_status_line
        from core.multi_agent_v2.agents.subagent.events import main_spawn_segment
        assert main_spawn_segment(AgentEventBus()) == "子代理无"
        assert "子代理无" in sub_status_line(AgentEventBus())


class TestPtAppPanelKeepsStatusRow:
    """3. render_main 收掉内置状态行后, pt_app 面板由 _render_fleet_panel 补同一行。"""

    def test_panel_still_shows_status(self):
        from cli.pt_app import PTInputSession
        from cli.command_parser import CommandParser

        class FakeCli:
            command_parser = CommandParser()
            session_provider = None

        s = PTInputSession(FakeCli())
        s._fleet_bus = _bus_with_subs_and_main()
        s._fleet_area, s._fleet_cursor, s._fleet_expanded = "main", 0, ""
        s._show_fleet_view = True
        lines = s._render_fleet_panel()
        texts = ["".join(t for _, t in row) for row in lines]
        sb = status_line(s._fleet_bus, MAIN_AGENT_SID)
        assert any(sb in t for t in texts), "面板必须仍有主段状态行"

    def test_panel_sub_area_shows_status(self):
        from cli.pt_app import PTInputSession
        from cli.command_parser import CommandParser

        class FakeCli:
            command_parser = CommandParser()
            session_provider = None

        s = PTInputSession(FakeCli())
        s._fleet_bus = _bus_with_subs_and_main()
        s._fleet_area, s._fleet_cursor, s._fleet_expanded = "sub", 0, ""
        s._show_fleet_view = True
        lines = s._render_fleet_panel()
        texts = ["".join(t for _, t in row) for row in lines]
        sb = status_line(s._fleet_bus, MAIN_AGENT_SID)
        assert any(sb in t for t in texts)
