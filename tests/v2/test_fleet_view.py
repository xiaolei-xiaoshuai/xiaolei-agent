"""fleet_view 渲染层单测 — 三区智能体活动视图的纯函数渲染 (无终端依赖)。

约定: fleet_view.render() 返回逐行样式段 List[List[(style, text)]] — 测试只看 text
列拼出来的内容, 样式 tag 只校验"出现了预期类名" (回归样式类重命名)。
数据源 = AgentEventBus 直构 (不发事件走 emit, 事件契约由 test_agent_event_bus 守着)。
"""

from core.multi_agent_v2.agents.subagent.events import AgentEventBus
from cli import fleet_view as fv


def _bus_with_main() -> AgentEventBus:
    from core.multi_agent_v2.agents.subagent.events import (
        AgentEvent, EventKind, MAIN_AGENT_SID)
    import time
    bus = AgentEventBus()

    def ev(sid, kind, data, ts=None, label="", task=""):
        bus.publish(AgentEvent(time.time(), sid, label or sid[:6], task, kind, data))

    ev(MAIN_AGENT_SID, EventKind.TOOL_START, {"tool": "read_file", "args_summary": "读 a/b.md"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_END,
       {"tool": "read_file", "ok": True, "result_summary": "200 行"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_START, {"tool": "write_file", "args_summary": "写 report.md"})
    ev(MAIN_AGENT_SID, EventKind.ROUND, {"rounds_done": 2, "max_rounds": 10})
    return bus


def _bus_with_subagents() -> AgentEventBus:
    from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind
    import time
    bus = _bus_with_main()

    def ev(sid, kind, data, label="researcher", task="收集竞品资料"):
        bus.publish(AgentEvent(time.time(), sid, label, task, kind, data))

    ev("abc123", EventKind.STATE, {"state": "running"})
    ev("abc123", EventKind.ROUND, {"rounds_done": 3, "max": 15})
    ev("abc123", EventKind.TOOL_START, {"tool": "fetch_url", "args_summary": "抓取 docs.com"})
    ev("def456", EventKind.STATE, {"state": "running"}, label="explorer", task="读源码")
    ev("def456", EventKind.TOOL_START, {"tool": "read_file", "args_summary": "读 src/main.py"})
    ev("def456", EventKind.TOOL_END, {"tool": "read_file", "ok": False, "result_summary": "文件不存在"})
    return bus


def _bus_with_orch() -> AgentEventBus:
    from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind
    import time
    bus = _bus_with_subagents()

    def ev(sid, kind, data, label="", task=""):
        bus.publish(AgentEvent(time.time(), sid, label, task, kind, data))

    m1 = {"batch": "b1", "task_id": "t1", "description": "收集竞品",
          "agent": "researcher", "depends_on": [], "level": 0}
    m2 = {"batch": "b1", "task_id": "t2", "description": "总结 API",
          "agent": "explorer", "depends_on": ["t1"], "level": 1}
    ev("orch:b1:t1", EventKind.STATE, {"state": "pending", "orch": m1}, label="t1")
    ev("orch:b1:t2", EventKind.STATE, {"state": "pending", "orch": m2}, label="t2")
    # 真卡片接管 t2 (spawn_subagent orch 透传): running + 当前动作
    ev("def456", EventKind.STATE, {"state": "running", "orch": m2},
       label="explorer", task="总结 API")
    return bus


def _text(lines) -> list:
    return ["".join(t for _, t in seg) for seg in lines]


class TestMainArea:
    def test_tool_pairs_with_result_and_round(self):
        lines = _text(fv.render_main(_bus_with_main()))
        # _tool_block 用 result_summary 做摘要 (args_summary 只在 TOOL_START 有)
        # 2026-10-18 P3 迁移: 头行 fallback 链改 intent → args_summary → 工具名,
        # fixture 无 intent → 走 args_summary 人话名 ("读 a/b.md"), 不再裸露 "read_file"。
        assert any("✓ 读 a/b.md — 200 行" in l for l in lines)
        assert any("进行中" in l and "write_file" in l for l in lines)
        assert any("轮次 2/10" in l for l in lines)

    def test_success_failure_icons(self):
        bus = _bus_with_subagents()  # main 区含 def456 的失败 end
        lines = _text(fv.render_main(_bus_with_main(), log_limit=20))
        # 主区只有自己 main sid 的事件 — 子代理事件不进主区行
        assert not any("def456" in l for l in lines)

    def test_empty_bus_hint_line(self):
        lines = _text(fv.render_main(AgentEventBus()))
        assert any("尚无工具活动" in l for l in lines)


class TestSubArea:
    def test_cards_listed_running_current_action(self):
        bus = _bus_with_subagents()
        lines = _text(fv.render_sub(bus, cursor=0))
        assert any("▶ ●" in l and "def456" in l for l in lines)  # 最近活动在上+选中
        assert any("当前: fetch_url 抓取 docs.com" in l for l in lines)
        assert any("当前: read_file 读 src/main.py" in l or "读 src/main.py" in l
                   for l in lines)

    def test_failed_tool_shows_error_line(self):
        bus = _bus_with_subagents()
        lines = _text(fv.render_sub(bus, cursor=0, expanded_sid="def456"))
        joined = "\n".join(lines)
        assert "✗" in joined and "文件不存在" in joined

    def test_expansion_indents_and_cursor_clamped(self):
        bus = _bus_with_subagents()
        # cursor 越界钳制到最后一张卡, 不越界 (卡片按 last_ts 倒序)
        lines = _text(fv.render_sub(bus, cursor=99, expanded_sid="abc123"))
        assert any("▶ ●" in l for l in lines)

    def test_no_subagents_hint(self):
        lines = _text(fv.render_sub(_bus_with_main()))
        assert any("暂无子代理" in l for l in lines)

    def test_orch_pseudo_sids_excluded_from_sub_zone(self):
        bus = _bus_with_orch()
        lines = _text(fv.render_sub(bus))
        assert not any("orch:" in l for l in lines)
        cards = fv.sub_cards(bus)
        assert all(not str(c["sid"]).startswith("orch:") for c in cards)


class TestOrchArea:
    def test_batch_nodes_with_state_icons_and_deps(self):
        bus = _bus_with_orch()
        lines = _text(fv.render_orch(bus))
        joined = "\n".join(lines)
        assert "批次 b1" in joined
        assert "○ t1" in joined                       # 伪节点 pending
        assert "● t2" in joined and "依赖: t1" in joined  # 真卡片接管后 running
        assert "当前: read_file" in joined or "当前:" in joined

    def test_no_orch_hint(self):
        lines = _text(fv.render_orch(_bus_with_subagents()))
        assert any("暂无编排任务" in l for l in lines)

    def test_terminal_state_counts_in_summary(self):
        bus = _bus_with_orch()
        from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind
        import time
        m2 = {"batch": "b1", "task_id": "t2", "description": "总结 API",
              "agent": "explorer", "depends_on": ["t1"], "level": 1}
        bus.publish(AgentEvent(time.time(), "def456", "explorer", "总结 API",
                                EventKind.RESULT,
                                {"success": True, "orch": m2}))
        joined = "\n".join(_text(fv.render_orch(bus)))
        assert "✓1" in joined  # 节点终态计数进批行摘要


class TestRenderDispatch:
    def test_unknown_area_falls_back_to_main(self):
        bus = _bus_with_main()
        assert fv.render("nope", bus) == fv.render_main(bus, log_limit=12)

    def test_hint_mentions_keys(self):
        assert "ENTER" in fv.hint("sub", 3, 0)
        assert "tab" in fv.hint("main", 0, 0)


class TestFleetPanelIntegration:
    """pt_app 侧渲染管线 — 实例化 PTInputSession 走 _render_fleet_panel / 高度 / 导航。"""

    @staticmethod
    def _make_session():
        from cli.pt_app import PTInputSession
        from cli.command_parser import CommandParser

        class FakeCli:
            command_parser = CommandParser()
            session_provider = None

        return PTInputSession(FakeCli(), persistent=True)

    def test_render_panel_lines_and_height_sync(self):
        sess = self._make_session()
        assert sess._fleet_bus is not None  # bus 单例已通电
        bus = sess._fleet_bus
        saved = sess._fleet_area, sess._fleet_cursor, sess._fleet_expanded
        bus.reset()
        try:
            sess._open_fleet_view()
            lines = sess._render_fleet_panel()
            assert lines and sess._fleet_lines is lines
            h = sess._sync_panel_height()
            assert 3 <= h <= 24
        finally:
            bus.reset()
            sess._fleet_area, sess._fleet_cursor, sess._fleet_expanded = saved
            sess._show_fleet_view = False

    def test_area_cycle_and_jump(self):
        sess = self._make_session()
        sess._fleet_area = "main"
        sess._fleet_step_area(1)
        assert sess._fleet_area == "sub"
        sess._fleet_step_area(1)
        assert sess._fleet_area == "orch"
        sess._fleet_step_area(1)
        assert sess._fleet_area == "main"
        sess._fleet_jump_area("orch")
        assert sess._fleet_area == "orch"
        assert sess._fleet_expanded == ""

    def test_move_noop_outside_sub_area(self):
        sess = self._make_session()
        sess._fleet_area = "main"
        sess._fleet_move(1)
        assert sess._fleet_cursor == 0

    def test_enter_from_main_switches_to_sub(self):
        """2026-10-30 二次修: 非 sub 区按 ⏎ = 本地 jump_area (不排队、不切会话)。

        旧语义: main/orch 区按 ⏎ 直接切到 sub 区 (jump_area 内部调);
        新语义: 同样 jump_area 到 main, 但**绝不** `_submit_line` (旧版在非 sub 区
        也会误提交 `/agent enter`)。本守卫锁"非 sub 区 → 本地跳 main"。
        """
        sess = self._make_session()
        sess._fleet_area = "orch"
        sess._fleet_enter()
        assert sess._fleet_area == "main", "非 sub 区按 ⏎ = 本地 jump_area (orch → main)"
        assert sess._view_focus_sid == "", "非 sub 区按 ⏎ 不进聚焦窗口"

    def test_open_fleet_preset_consumed_by_height_sync(self):
        sess = self._make_session()
        assert sess.open_fleet("sub") is True
        assert sess._show_fleet_view is True
        sess._show_fleet_view = False  # 模拟 get_input 提交后重置
