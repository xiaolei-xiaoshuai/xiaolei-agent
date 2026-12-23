"""AgentEventBus 单测 — 阶段 A 事件契约 (publish/drain/订阅/快照/摘要规则)。

覆盖红线: publish best-effort (订阅者异常吞掉不外抛)、agents() 快照合并语义、
args_summary 零 LLM 确定性摘要。全内存, 不触网 / 不写盘 (conftest 封闭宇宙)。
"""

import time

from core.multi_agent_v2.agents.subagent.events import (
    MAIN_AGENT_SID,
    AgentEvent,
    AgentEventBus,
    EventKind,
    agent_from_ctx,
    args_summary,
    emit,
    get_event_bus,
    result_summary,
)


def _ev(
    sid: str = "a1b2",
    label: str = "explore",
    task: str = "分析登录页",
    kind: EventKind = EventKind.STATE,
    data: dict | None = None,
    ts: float | None = None,
) -> AgentEvent:
    # 注意: 必须用 `is None` 判断 — ts=0.0 是合法值, `or` 会把它换成 time.time()
    return AgentEvent(time.time() if ts is None else ts, sid, label, task, kind, data or {})


class TestPublishDrain:
    def test_publish_then_drain_returns_in_order(self):
        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.PHASE, data={"phase": "react"}))
        bus.publish(_ev(kind=EventKind.ROUND, data={"rounds_done": 1, "max": 10}))
        got = bus.drain_recent(50)
        assert [e.kind for e in got] == [EventKind.PHASE, EventKind.ROUND]

    def test_drain_filter_by_sid(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="a1"))
        bus.publish(_ev(sid="b2"))
        assert [e.agent_sid for e in bus.drain_recent(50, agent_sid="b2")] == ["b2"]

    def test_drain_limit_caps(self):
        bus = AgentEventBus()
        for _ in range(5):
            bus.publish(_ev())
        assert len(bus.drain_recent(2)) == 2
        assert bus.drain_recent(0) == []

    def test_drain_main_agent_sid_convention(self):
        assert MAIN_AGENT_SID == "main"
        bus = AgentEventBus()
        bus.publish(_ev(sid=MAIN_AGENT_SID))
        assert len(bus.drain_recent(10, agent_sid=MAIN_AGENT_SID)) == 1


class TestSubscribe:
    def test_subscriber_receives_events(self):
        bus = AgentEventBus()
        seen: list = []
        bus.subscribe(seen.append)
        bus.publish(_ev())
        assert len(seen) == 1

    def test_publish_survives_broken_subscriber(self):
        """红线: 订阅者(渲染层)异常不得外抛, 其他订阅者仍收到。"""
        bus = AgentEventBus()

        def boom(_event: AgentEvent) -> None:
            raise RuntimeError("渲染层炸了")

        bus.subscribe(boom)
        seen: list = []
        bus.subscribe(seen.append)
        bus.publish(_ev())  # 不应抛
        assert len(seen) == 1

    def test_unsubscribe_stops_delivery(self):
        bus = AgentEventBus()
        seen: list = []
        cb = seen.append
        bus.subscribe(cb)
        bus.publish(_ev())
        bus.unsubscribe(cb)
        bus.unsubscribe(cb)  # 重复注销静默
        bus.publish(_ev())
        assert len(seen) == 1

    def test_subscribe_dedup(self):
        bus = AgentEventBus()
        seen: list = []
        cb = seen.append
        bus.subscribe(cb)
        bus.subscribe(cb)
        bus.publish(_ev())
        assert len(seen) == 1


class TestAgentsSnapshot:
    def test_state_phase_round_result_merge(self):
        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.STATE, data={"state": "running"}))
        bus.publish(_ev(kind=EventKind.PHASE, data={"phase": "reflect"}))
        bus.publish(_ev(kind=EventKind.ROUND, data={"rounds_done": 3, "max": 10}))
        bus.publish(_ev(kind=EventKind.RESULT, data={"success": True, "files": ["a.md"]}))
        [card] = bus.agents()
        assert card["state"] == "completed"
        assert card["phase"] == "reflect"
        assert card["rounds"] == 3 and card["max_rounds"] == 10
        assert card["success"] is True
        assert card["error"] == ""
        assert card["files"] == ["a.md"]

    def test_failed_result_marks_error(self):
        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.RESULT, data={"success": False, "error": "超时"}))
        [card] = bus.agents()
        assert card["state"] == "error"
        assert card["success"] is False
        assert card["error"] == "超时"

    def test_running_only_filter(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="run1", kind=EventKind.STATE, data={"state": "running"}))
        bus.publish(_ev(sid="done1", kind=EventKind.STATE, data={"state": "completed"}))
        assert [a["sid"] for a in bus.agents(running_only=True)] == ["run1"]

    def test_sorted_by_last_activity_desc(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="old", ts=1.0))
        bus.publish(_ev(sid="new", ts=9.0))
        assert [a["sid"] for a in bus.agents()] == ["new", "old"]

    def test_empty_label_does_not_overwrite(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="a1", label="explore"))
        bus.publish(_ev(sid="a1", label=""))
        [card] = bus.agents()
        assert card["label"] == "explore"

    def test_evict_caps_agent_count(self):
        bus = AgentEventBus()
        for i in range(70):
            bus.publish(_ev(sid=f"s{i}", ts=float(i)))
        assert len(bus.agents()) == 64
        # 最旧的被淘汰, 最新的保留
        assert all(a["sid"] != "s0" for a in bus.agents())
        assert any(a["sid"] == "s69" for a in bus.agents())

    def test_reset_clears_everything(self):
        bus = AgentEventBus()
        bus.subscribe(lambda _e: None)
        bus.publish(_ev())
        bus.reset()
        assert bus.drain_recent(10) == []
        assert bus.agents() == []


class TestSummaries:
    def test_read_file_shows_tail_path(self):
        assert args_summary("read_file", {"path": "/a/b/c/login.py"}) == "读 c/login.py"

    def test_write_and_edit_file_prefix(self):
        assert args_summary("write_file", {"path": "x/y.md"}) == "写 x/y.md"
        assert args_summary("edit_file", {"path": "x/y.md"}) == "写 x/y.md"

    def test_shell_command_clipped_to_80(self):
        out = args_summary("execute_shell", {"command": "ls " + "x" * 200})
        assert len(out) <= 80
        assert out.startswith("ls ")

    def test_execute_python_reports_size(self):
        assert args_summary("execute_python", {"code": "print(1)"}) == "执行代码 8 字"

    def test_web_search_query(self):
        assert args_summary("web_search", {"query": "TUI 分屏"}) == "搜索 TUI 分屏"

    def test_fetch_url_host(self):
        assert args_summary("fetch_url", {"url": "https://example.com/p/1"}) == "抓取 example.com"

    def test_unknown_tool_falls_back(self):
        assert args_summary("search_files", {"pattern": "foo"}) == "search_files"
        assert args_summary("git", {"path": "/repo"}) == "git /repo"
        assert args_summary("git", {"path": "/a/b/repo"}) == "git b/repo"

    def test_non_dict_arguments_returns_tool(self):
        assert args_summary("read_file", "oops") == "read_file"
        assert args_summary("read_file", None) == "read_file"

    def test_result_summary_truncates(self):
        # C1: _RESULT_CAP=300, "y"*300 恰好 300 不截断; 301 才截断 (orig_len > cap)
        out = result_summary(True, "y" * 300)
        assert "[…已截]" not in out, f"300 字恰好 cap 不应截断: {out!r}"
        out2 = result_summary(True, "y" * 301)
        assert "[…已截]" in out2, f"301 字符应截断: {out2!r}"

    def test_result_summary_empty_cases(self):
        assert result_summary(True, None) == "完成"
        assert result_summary(False, "") == "失败(无详情)"

    def test_result_summary_collapses_whitespace(self):
        assert result_summary(True, "a\n\n  b\t c") == "a b c"


class TestOrchMetadata:
    """编排协作区 (DAG) 数据通路: orch dict 快照保留 + task/orchestrate 人话摘要。"""

    def test_state_event_preserves_orch_dict(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="orch:b1:t1", label="t1",
                       kind=EventKind.STATE,
                       data={"state": "pending",
                             "orch": {"batch": "b1", "task_id": "t1",
                                       "agent": "researcher",
                                       "depends_on": [], "level": 0}}))
        [card] = bus.agents()
        assert card["orch"]["batch"] == "b1"
        assert card["state"] == "pending"

    def test_result_event_updates_orch_on_same_card(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="s9", kind=EventKind.STATE,
                        data={"state": "running",
                              "orch": {"batch": "b1", "task_id": "t2"}}))
        bus.publish(_ev(sid="s9", kind=EventKind.RESULT,
                        data={"success": True, "orch": {"batch": "b1", "task_id": "t2"}}))
        [card] = bus.agents()
        assert card["state"] == "completed"
        assert card["orch"]["task_id"] == "t2"

    def test_orch_none_does_not_clobber(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="s9", kind=EventKind.STATE,
                        data={"state": "running",
                              "orch": {"batch": "b1", "task_id": "t2"}}))
        bus.publish(_ev(sid="s9", kind=EventKind.STATE,
                        data={"state": "completed"}))  # 无 orch 键 — 快照保留旧值
        [card] = bus.agents()
        assert card["state"] == "completed"
        assert card["orch"]["batch"] == "b1"

    def test_orch_non_dict_value_cleared(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="s9", kind=EventKind.STATE,
                        data={"state": "running", "orch": "weird"}))
        [card] = bus.agents()
        assert card["orch"] is None  # 非 dict 一律 None, 渲染层零 TypeError

    def test_task_tool_summary(self):
        assert (args_summary("task", {"agent": "researcher",
                                      "description": "收集竞品资料"})
                == "派子代理 [researcher] 收集竞品资料")

    def test_orchestrate_tool_summary_counts_tasks(self):
        assert args_summary("orchestrate",
                            {"tasks": [{"id": "a"}, {"id": "b"}]}) == "编排 2 任务"
        assert args_summary("orchestrate", {}) == "编排任务"

    def test_followup_and_interrupt_summaries(self):
        assert args_summary("followup_task",
                            {"session_id": "abcdef123456"}) == "followup_task #abcdef12"
        assert args_summary("interrupt_agent",
                            {"session_id": "abcdef12"}) == "interrupt_agent #abcdef12"


class TestSingleton:
    def test_get_event_bus_is_singleton(self):
        assert get_event_bus() is get_event_bus()
        assert isinstance(get_event_bus(), AgentEventBus)


class TestAgentFromCtx:
    def test_main_ctx_maps_to_main_sid(self):
        class Ctx:
            _is_subagent = False
            task_description = "分析项目结构"

        sid, label, task = agent_from_ctx(Ctx())
        assert (sid, label) == (MAIN_AGENT_SID, "main")
        assert task == "分析项目结构"

    def test_subagent_ctx_maps_to_session_id(self):
        class Ctx:
            _is_subagent = True
            session_id = "abc123"

        sid, label, task = agent_from_ctx(Ctx())
        assert sid == "abc123"
        assert label == ""
        assert task == ""

    def test_none_ctx_falls_back_to_main(self):
        assert agent_from_ctx(None) == (MAIN_AGENT_SID, "main", "")


class TestAgentsExcludesMain:
    def test_main_card_excluded_but_still_drainable(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid=MAIN_AGENT_SID, kind=EventKind.ROUND))
        bus.publish(_ev(sid="sub1"))
        assert [a["sid"] for a in bus.agents()] == ["sub1"]
        assert len(bus.drain_recent(10, agent_sid=MAIN_AGENT_SID)) == 1

    def test_running_only_still_applies(self):
        bus = AgentEventBus()
        bus.publish(_ev(sid="s1"))
        bus.publish(_ev(sid="s1", kind=EventKind.RESULT, data={"success": True}))
        bus.publish(_ev(sid="s2"))
        assert [a["sid"] for a in bus.agents(running_only=True)] == ["s2"]


class TestResultExplicitState:
    def test_explicit_state_wins(self):
        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.RESULT,
                        data={"success": False, "state": "idle_timeout"}))
        [card] = bus.agents()
        assert card["state"] == "idle_timeout"

    def test_missing_state_falls_back_to_success_binary(self):
        bus = AgentEventBus()
        bus.publish(_ev(kind=EventKind.RESULT, data={"success": True}))
        [card] = bus.agents()
        assert card["state"] == "completed"


class TestEmitGlobalBus:
    def test_emit_publishes_to_global_bus(self):
        bus = get_event_bus()
        bus.reset()
        emit(EventKind.STATE, "e1", "explore", "任务", state="running")
        got = bus.drain_recent(5)
        assert len(got) == 1
        assert got[0].kind == EventKind.STATE
        assert got[0].data["state"] == "running"
        bus.reset()

    def test_emit_never_raises(self):
        emit("no_such_kind", "x", "y", "z", weird=object())
        get_event_bus().reset()
