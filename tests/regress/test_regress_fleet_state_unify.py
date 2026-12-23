"""fleet 双入口状态机统一 (抽 cli/fleet_state.py) — 回归守卫 (2026-10-18)。

根因 (2026-10-13/17 两轮积累): 覆盖层 fleet_live._dispatch_key 自带注释
"状态机 (镜像 pt_app._fleet_step_area/_fleet_jump_area/_fleet_move/_fleet_enter
的语义, 本地复制 — pt_app 侧与面板高度同步纠缠, 不抽公共件, 两侧各自测试钉死)"。
两份手抄状态机改一处必须记得改另一处 (1/2/3 跳区语义曾在两口径间漂移)。

统一: 新公共件 `cli/fleet_state.py` (area/cursor/expanded + move/enter/jump/cycle
纯函数), pt_app 与 fleet_live 双侧改为消费该件, 本地只剩入口特有逻辑
(view/scroll/expand_all 归 fleet_live 覆盖层; 面板高度同步归 pt_app)。

守卫: 修前红 / 修后绿。
"""
import inspect
import types

import cli.fleet_live as fl
from cli.fleet_live import _dispatch_key


class TestModuleIsSharedSource:

    def test_pts_app_and_fleet_live_import_fleet_state(self):
        import cli.pt_app as pt
        s1 = inspect.getsource(pt)
        s2 = inspect.getsource(fl)
        assert "fleet_state" in s1, "pt_app 必须消费 cli/fleet_state 公共状态机"
        assert "fleet_state" in s2, "fleet_live 必须消费 cli/fleet_state 公共状态机"

    def test_no_more_local_copy_comment(self):
        s2 = inspect.getsource(fl)
        assert "镜像 pt_app._fleet_step_area" not in s2, \
            "状态机镜像复制注释应随统一删除 (单一来源在 fleet_state)"


class TestSharedSemantics:
    """公共件的语义钉死 — 与历史两侧行为一致 (test_fleet_live/test_pt_app 继续守兼容)。"""

    def _st(self, area="sub", cursor=0, expanded=""):
        return types.SimpleNamespace(area=area, cursor=cursor, expanded=expanded)

    def test_move_wraps_within_sub_cards(self):
        from cli import fleet_state as fs
        s = self._st(cursor=1)
        assert fs.move_cursor(s, +1, 2) and s.cursor == 0, "2 卡取模回绕"
        s2 = self._st(cursor=0)
        fs.move_cursor(s2, -1, 3)
        assert s2.cursor == 2

    def test_move_noop_for_main_area(self):
        from cli import fleet_state as fs
        s = self._st(area="main", cursor=5)
        assert fs.move_cursor(s, +1, 3) is False and s.cursor == 5

    def test_enter_jumps_to_sub_then_toggles(self):
        from cli import fleet_state as fs
        s = self._st(area="main")
        assert fs.expand_toggle(s, ["a", "b"]) is True and s.area == "sub"
        assert fs.expand_toggle(s, ["a", "b"]) is True and s.expanded == "a"
        assert fs.expand_toggle(s, ["a", "b"]) is True and s.expanded == ""

    def test_jump_area_clears_expanded(self):
        from cli import fleet_state as fs
        s = self._st(expanded="xyz")
        fs.jump_area(s, "orch")
        assert s.area == "orch" and s.expanded == ""

    def test_cycle_area_main_sub_orch(self):
        from cli import fleet_state as fs
        s = self._st(area="main")
        fs.cycle_area(s, 1)
        assert s.area == "sub" and s.expanded == ""
        fs.cycle_area(s, -1)
        assert s.area == "main"

    def test_expire_scroll_reset_tolerant(self):
        """公共件对无 scroll 属性的对象 (pt_app 侧) 必须容错。"""
        from cli import fleet_state as fs
        s = self._st()
        fs.reset_details(s)   # 无 expand_all/scroll 属性对象 — 不抛
        assert s.expanded == ""


class TestPtAppDelegates:
    """pt_app 面板键行为不回退 (历史用例语义原样)。"""

    def _sess(self):
        from cli.pt_app import PTInputSession
        from cli.command_parser import CommandParser

        class FakeCli:
            command_parser = CommandParser()
            session_provider = None

        return PTInputSession(FakeCli(), persistent=True)

    def _bus_two_subs(self):
        from core.multi_agent_v2.agents.subagent.events import (
            AgentEvent, AgentEventBus, EventKind)
        bus = AgentEventBus()
        for sid in ("saaa111", "bbbb222"):
            bus.publish(AgentEvent(0.0, sid, sid[:6], "任务", EventKind.STATE.value,
                                   {"state": "running"}))
        return bus

    def test_enter_switches_session_in_sub_area(self):
        """2026-10-30 二次修: ⏎ = 永远"看"（本地聚焦, 不切会话, 不排队）。

        旧语义: 非 sub 区先切 sub, sub 区自动提交 /agent enter <sid>。
        新语义: 非 sub 区按 ⏎ = 本地切 sub 区 (jump_area, 不排队);
               sub 区按 ⏎ = 本地聚焦 (换日志区数据源, 不切会话, 不入队)。
        "切会话"走底栏 ⛨ sub 的 /agent enter 通道, 是另一条路, 各管各的。
        """
        s = self._sess()
        s._fleet_bus = self._bus_two_subs()
        s._fleet_area, s._fleet_cursor, s._fleet_expanded = "main", 0, ""
        s._show_fleet_view = True
        s._fleet_enter()
        assert s._fleet_area == "sub", "非 sub 区 enter 先本地切 sub (jump_area)"
        # sub 区按 ⏎ = 本地聚焦 (不是切会话, 不是入队)
        s._fleet_enter()
        assert s._view_focus_sid == "saaa111", "sub 区 enter = 本地聚焦光标卡"
        assert s._show_fleet_view is False, "聚焦后 fleet 面板收起"
        assert s._line_queue is None or s._line_queue.empty(), "⏎ 本地聚焦不得提交命令"
        assert s._fleet_expanded == "", "聚焦不改展开态"

    def test_space_expands_card(self):
        """空格承接原 ENTER 展开语义 (fleet_state.expand_toggle 公共件不变)。"""
        s = self._sess()
        s._fleet_bus = self._bus_two_subs()
        s._fleet_area, s._fleet_cursor, s._fleet_expanded = "sub", 0, ""
        s._show_fleet_view = True
        s._fleet_expand()
        assert s._fleet_expanded == "saaa111", "空格展开光标卡 (bus.agents 倒序首张)"
        s._fleet_expand()
        assert s._fleet_expanded == "", "再按收起"

    def test_move_wraps(self):
        s = self._sess()
        s._fleet_bus = self._bus_two_subs()
        s._fleet_area, s._fleet_cursor, s._fleet_expanded = "sub", 0, ""
        s._show_fleet_view = True
        s._fleet_move(-1)
        assert s._fleet_cursor == 1

    def test_dispatch_key_pins_unchanged(self):
        """fleet_live 语义由 test_fleet_live.py 全量钉死 — 这里快照一条防偷换。"""
        from core.multi_agent_v2.agents.subagent.events import AgentEventBus
        g = types.SimpleNamespace(open=True, area="sub", view="split", cursor=0,
                                  expanded="", expand_all=False,
                                  bus=self._bus_two_subs())
        assert _dispatch_key(g, "3") and g.area == "orch" and g.view == "main"
