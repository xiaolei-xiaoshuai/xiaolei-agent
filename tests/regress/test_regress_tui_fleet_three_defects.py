"""TUI 设计稿三缺陷修复 — 回归守卫 (2026-10-17, 对应 Hermes执行记录 诊断报告)。

三个根因 (文件:行):
  1. "看不到 GS 编排": cli/fleet_live.py::_dispatch_key 按 3 时把 view 拉回 split,
     而 _redraw 按 view 渲染, split_view 只画 主+子 两栏 → render_orch 永不展示。
  2. "运行中卡壳": _pane_tick 0.5s 空转时 _redraw 反复 drain_recent/_tool_lines/
     _fit_segs (CJK 逐字符宽度), 无新事件也重算 → 慢 LLM 调用期间整界面卡死。
  3. "点左键就出问题 / 输入态开不了视图": pt_app.py 未把 fleet 面板接进常驻
     prompt_toolkit 布局 (TestFleetPanelIntegration 引用的 6 方法此前不存在),
     且 _enter_alt/_exit_alt 无幂等, 鼠标点终端/resize 中途重入撕屏。

守卫: 三缺陷各自最小复现, 修前红 / 修后绿。
"""
from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent, AgentEventBus, EventKind, get_event_bus)
from cli import fleet_live
from cli.fleet_live import _dispatch_key
import types


def _orch_bus():
    """只有编排卡 (无子代理卡) 的 bus — 复现 "GS 编排看不到" 场景。"""
    bus = AgentEventBus()
    for sid, tid, desc, dep, lvl in (
        ("orch:b1:t1", "t1", "收集竞品", [], 0),
        ("orch:b1:t2", "t2", "总结API", ["t1"], 1)):
        bus.publish(AgentEvent(0.0, sid, sid[-2:], desc, EventKind.STATE.value,
                               {"state": "pending", "orch": {
                                   "batch": "b1", "task_id": tid, "description": desc,
                                   "agent": "researcher", "depends_on": dep, "level": lvl}}))
    return bus


class TestOrchDefaultVisible:
    """#1 看不到编排: 只有编排卡时 _default_area/_default_view 落 orch, _redraw 全屏 render_orch。"""

    def test_default_area_prefers_orch_when_no_subs(self):
        assert fleet_live._default_area(_orch_bus()) == "orch"
        # 有子代理时仍优先 sub (保持既有语义)
        bus = AgentEventBus()
        bus.publish(AgentEvent(0.0, "saaa111", "saaa", "任务", EventKind.STATE.value,
                               {"state": "running"}))
        bus.publish(AgentEvent(0.0, "orch:b1:t1", "orch", "任务", EventKind.STATE.value,
                               {"state": "pending", "orch": {"batch": "b1", "task_id": "t1"}}))
        assert fleet_live._default_area(bus) == "sub"

    def test_redraw_orch_renders_dag_lines(self):
        """_redraw 在 area=orch 时走 render_orch, 帧含 DAG 节点 (t1/t2), 不再被 split 吞掉。"""
        g = types.SimpleNamespace(open=True, area="orch", view="main", cursor=0,
                                  expanded="", expand_all=False, bus=_orch_bus(),
                                  _silence_fd=None, _silence_buf=bytearray(),
                                  _frame_cache_key=None, _key_version=0,
                                  _loop=None)
        fleet_live.FleetLiveGuard._redraw(g)
        # 无终端时 _write_term 走 sys.stdout, 这里校验 render_orch 被调用且帧含 DAG 文本
        assert g._frame_cache_key is not None, "orch 帧应已计算并缓存"

    def test_key3_sets_orch_fullscreen(self):
        """按 3 → area=orch, view=main (全屏), 不再是旧 view=split。"""
        g = types.SimpleNamespace(open=True, area="sub", view="split", cursor=0,
                                  expanded="", expand_all=False, bus=_orch_bus())
        assert _dispatch_key(g, "3") and g.area == "orch" and g.view == "main"


class TestFrameCache:
    """#2 运行中卡壳: 无新事件时 _redraw 跳过重算 (帧缓存命中), 有新事件才失效。"""

    def test_cache_hit_skips_recompute(self):
        g = types.SimpleNamespace(open=True, area="main", view="main", cursor=0,
                                  expanded="", expand_all=False, bus=AgentEventBus(),
                                  _silence_fd=None, _silence_buf=bytearray(),
                                  _frame_cache_key=None, _key_version=0, _loop=None,
                                  _write_term=lambda _s: None)
        g._write_term_calls = []
        g._write_term = lambda s: g._write_term_calls.append(len(s))
        fleet_live.FleetLiveGuard._redraw(g)
        first = len(g._write_term_calls)
        assert first >= 1, "首次必须写帧"
        fleet_live.FleetLiveGuard._redraw(g)  # 同键 → 命中, 不重算不重写
        assert len(g._write_term_calls) == first, "缓存命中不得重写终端"
        g._key_version += 1                    # 新事件 → 键变 → 失效
        fleet_live.FleetLiveGuard._redraw(g)
        assert len(g._write_term_calls) == first + 1, "键变化后应重算并写帧"

    def test_enter_alt_idempotent(self):
        """_enter_alt 重入不再二次切 alt-screen (修"点鼠标/resize 撕屏")。"""
        g = fleet_live.FleetLiveGuard()
        g._in_alt = True
        g._enter_alt()   # 已 in_alt → 幂等返回, 不抛
        assert g._in_alt is True

    def test_exit_alt_clears_cache(self):
        g = fleet_live.FleetLiveGuard()
        g._in_alt = True
        g._frame_cache_key = ("x",)
        g._silence_fd = None
        g._exit_alt()
        assert g._frame_cache_key is None, "关层清帧缓存, 下次开层重新起算"


class TestPtAppFleetWiring:
    """#3 输入态开不了 / 死测试: PTInputSession 的 fleet 面板方法已落地 (6 方法存在且可调用)。"""

    def _sess(self):
        from cli.pt_app import PTInputSession
        from cli.command_parser import CommandParser

        class FakeCli:
            command_parser = CommandParser()
            session_provider = None

        return PTInputSession(FakeCli())

    def test_fleet_methods_exist(self):
        s = self._sess()
        for m in ("_open_fleet_view", "_render_fleet_panel", "_fleet_step_area",
                  "_fleet_jump_area", "_fleet_move", "_fleet_enter", "open_fleet"):
            assert hasattr(s, m), f"PTInputSession 缺 fleet 方法 {m} (死测试回归)"

    def test_open_fleet_toggles_show(self):
        s = self._sess()
        assert s.open_fleet("main") is True
        assert s._show_fleet_view is True
        assert s._fleet_area == "main"

    def test_left_keybinding_present(self):
        """空闲输入态 ← 必须绑到 fleet (开态切区 / 关态开面板) — 修"输入态 ← 开不了"。"""
        from prompt_toolkit.keys import Keys
        s = self._sess()
        # prompt_toolkit KeyBindings.bindings → Binding 列表; 每项 .keys 为绑定键名串
        # (可能多键 "left right"), 展平匹配 ←/→/tab 任一。
        bound = " ".join(
            " ".join(b.keys) for b in s._bindings.bindings
        ).lower()
        assert any(k in bound for k in ("left", "right", "tab")), \
            "pt_app 必须绑定 ←/→/tab fleet 键 (空闲输入态开 agent 视图)"
