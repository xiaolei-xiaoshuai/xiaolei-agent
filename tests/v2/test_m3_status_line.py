"""M3 状态栏回归守卫 — "一眼看全状态" 一行指标 (思考/工具/成功失败/子代理)。

钉死三件事:
  1. 数字全部来自 bus.stats() 事件累加 (TOOL_END 累计 tool_total/ok/fail,
     ROUND 累计 think_s + rounds) — 渲染层无第二数据源;
  2. events.status_line 一行含全部 4 类指标段 (主段), fleet_view.sub_status_line
     子段同四段口径 (全体子代理累加);
  3. 两渲染点挂接: 覆盖层 fleet_live._redraw 底部 (主段 + 子/编排区子段) 与
     主打印流 chat_handler._print_status_line (调用点钉死在 execute 收尾段)。

红线同 events.py: 纯快照读, 缺字段一律 0/"-" 安全降级。数据源 = AgentEventBus
直构 (事件契约由 test_agent_event_bus 守着)。
"""
import re
import time

import pytest

from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent,
    AgentEventBus,
    EventKind,
    MAIN_AGENT_SID,
    status_line,
)


def _bus() -> AgentEventBus:
    """主代理 4 工具 (2 成 2 败, 3 轮次 think 共 6s) + 子代理 2 个
    (1 完成 1 失败; 各 2 工具 1 成 1 败, 各 2s 思考)。"""
    bus = AgentEventBus()

    def ev(sid, kind, data, label="", task=""):
        bus.publish(AgentEvent(time.time(), sid, label, task, kind, data))

    # ── 主代理: 工具 4 次 (成功 2 / 失败 2), 轮次 think 3000+3000ms = 6s ──
    ev(MAIN_AGENT_SID, EventKind.TOOL_START,
       {"tool": "read_file", "args_summary": "读 a.md"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_END,
       {"tool": "read_file", "ok": True, "result_summary": "200 行"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_START, {"tool": "shell", "args_summary": "ls"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_END,
       {"tool": "shell", "ok": False, "result_summary": "exit 1"})
    ev(MAIN_AGENT_SID, EventKind.ROUND,
       {"rounds_done": 2, "max": 10, "think_ms": 3000})
    ev(MAIN_AGENT_SID, EventKind.TOOL_START,
       {"tool": "task", "args_summary": "派 researcher"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_END,
       {"tool": "task", "ok": True, "result_summary": "完成"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_START,
       {"tool": "write_file", "args_summary": "写 out.md"})
    ev(MAIN_AGENT_SID, EventKind.TOOL_END,
       {"tool": "write_file", "ok": False, "result_summary": "权限不足"})
    ev(MAIN_AGENT_SID, EventKind.ROUND,
       {"rounds_done": 3, "max": 10, "think_ms": 3000})

    # ── 子代理 sub_a: 2 工具 (1 成 1 败), 完成, think 共 2s ──
    ev("sub_a", EventKind.STATE, {"state": "running"}, label="researcher", task="收集资料")
    ev("sub_a", EventKind.ROUND, {"rounds_done": 1, "max": 5, "think_ms": 2000})
    ev("sub_a", EventKind.TOOL_START, {"tool": "fetch_url", "args_summary": "抓 docs"})
    ev("sub_a", EventKind.TOOL_END,
       {"tool": "fetch_url", "ok": True, "result_summary": "OK"})
    ev("sub_a", EventKind.TOOL_START, {"tool": "fetch_url", "args_summary": "抓 404"})
    ev("sub_a", EventKind.TOOL_END,
       {"tool": "fetch_url", "ok": False, "result_summary": "404"})
    ev("sub_a", EventKind.RESULT, {"success": True, "state": "completed"})

    # ── 子代理 sub_b: 2 工具 (1 成 1 败), 失败, think 共 2s ──
    ev("sub_b", EventKind.STATE, {"state": "running"}, label="explorer", task="读源码")
    ev("sub_b", EventKind.ROUND, {"rounds_done": 2, "max": 5, "think_ms": 2000})
    ev("sub_b", EventKind.TOOL_START, {"tool": "read_file", "args_summary": "读 main.py"})
    ev("sub_b", EventKind.TOOL_END,
       {"tool": "read_file", "ok": False, "result_summary": "不存在"})
    ev("sub_b", EventKind.TOOL_START, {"tool": "grep", "args_summary": "找 entry"})
    ev("sub_b", EventKind.TOOL_END,
       {"tool": "grep", "ok": True, "result_summary": "3 处"})
    ev("sub_b", EventKind.RESULT, {"success": False, "state": "error", "error": "未找到"})
    return bus


class TestStatsAccumulation:
    """累加口径: 数字只可能来自 TOOL_END/ROUND 事件, 渲染层无第二数据源。"""

    def test_main_stats_accumulated(self):
        s = _bus().stats().get(MAIN_AGENT_SID, {})
        assert s["tool_total"] == 4
        assert s["tool_ok"] == 2
        assert s["tool_fail"] == 2
        assert s["rounds_done"] == 3
        assert s["max_rounds"] == 10
        assert s["think_s"] == 6.0

    def test_sub_stats_accumulated(self):
        bus = _bus()
        sa, sb = bus.stats()["sub_a"], bus.stats()["sub_b"]
        assert (sa["tool_total"], sa["tool_ok"], sa["tool_fail"]) == (2, 1, 1)
        assert (sb["tool_total"], sb["tool_ok"], sb["tool_fail"]) == (2, 1, 1)
        assert sa["think_s"] == 2.0 and sb["think_s"] == 2.0

    def test_stats_is_snapshot_copy(self):
        bus = _bus()
        snap = bus.stats()
        bus.publish(AgentEvent(time.time(), "sub_c", "c", "",
                                EventKind.TOOL_END,
                                {"tool": "x", "ok": True}))
        assert "sub_c" not in snap  # 快照后新事件不回写旧引用

    def test_empty_bus_safe_degradation(self):
        f = status_line(AgentEventBus())
        assert "思考0s" in f and "工具0次" in f and "成功0/失败0" in f
        assert "子代理无" in f  # 无卡片且无 task/orchestrate 计数 (C4: 未派子代理显示"无")


class TestStatusLineSegments:
    """一行含全部 4 类指标段: 思考 / 工具 / 成功·失败 / 子代理。"""

    def test_main_segment_contains_all_4_metrics(self):
        f = status_line(_bus(), MAIN_AGENT_SID)
        assert re.search(r"思考6s", f)            # ROUND think_ms 累加
        assert re.search(r"工具4次", f)           # TOOL_END 累加
        assert re.search(r"成功2/失败2", f)       # TOOL_END ok/fail 累加
        assert re.search(r"子代理\d+/\d+", f)     # 主段: 派子代理/卡片口径
        assert "轮次3/10" in f                    # 附加段保留

    def test_main_segment_spawn_counter(self):
        # 主段 子代理 x = main 自己 task/orchestrate TOOL_END 数 (本 bus 1 次),
        # y = max(卡片 2, x) = 2
        assert "子代理1/2" in status_line(_bus(), MAIN_AGENT_SID)

    def test_sub_segment_all_metrics(self):
        from cli.fleet_view import sub_status_line
        f = sub_status_line(_bus())
        assert re.search(r"思考4s", f)            # 全体子代理 2s+2s
        assert re.search(r"工具4次", f)           # 2+2
        assert re.search(r"成功2/失败2", f)       # 各 1+1
        # 子段: 全体子代理 done/total (本 bus: 1 done / 2 total = 子代理1/2)
        assert f.endswith("子代理1/2"), f"子段末段应为 子代理1/2: {f!r}"

    def test_sub_segment_empty_bus(self):
        from cli.fleet_view import sub_status_line
        f = sub_status_line(AgentEventBus())
        assert "思考0s" in f and "工具0次" in f
        assert "成功0/失败0" in f and "子代理无" in f  # C4: 空 bus 未派子代理显示"无"


class TestOverlayWiring:
    """渲染点 2: 覆盖层 fleet_live._redraw 底部必挂状态栏行 (读源码守接线)。"""

    def test_redraw_source_emits_status_rows(self):
        import inspect
        import cli.fleet_live as fl
        src = inspect.getsource(fl.FleetLiveGuard._redraw)
        assert "status_line" in src          # 主段行 (events.status_line)
        assert "sub_status_line" in src     # 子/编排区全体子代理段行
        # 仅子/编排区出第二行 — 主区不重复
        assert '("sub", "orch")' in src

    def test_redraw_writes_status_lines_to_frame(self, monkeypatch):
        """构造 guard, 假 bus + 假 _write_term 真跑 _redraw — 帧里必须同时含主/子段。"""
        import cli.fleet_live as fl
        import cli.fleet_view as fv

        bus = _bus()
        frame_lines: list = []
        monkeypatch.setattr(fv, "render", lambda *a, **k: [[("", "frame-marker")]])
        monkeypatch.setattr(fv, "sub_cards", lambda b: [
            {"sid": s, "state": "completed", "label": "researcher",
             "task": "收集资料"} for s in ("sub_a", "sub_b")])
        monkeypatch.setattr(fv, "hint", lambda *a, **k: "hint-marker")
        monkeypatch.setattr(fv, "sub_status_line",
                            lambda b: f"sub-status:{b.stats()['sub_a']['tool_total']}")

        g = fl.FleetLiveGuard.__new__(fl.FleetLiveGuard)
        for attr in ("_in_alt", "_atexit_registered", "_pane_task"):
            setattr(g, attr, False if attr != "_pane_task" else None)
        g.bus, g.open = bus, False
        g._silence_fd, g._silence_buf = None, b""
        # 2026-10-17 帧缓存字段 (FleetLiveGuard.__init__ 新增, 测试侧补全防 AttributeError)
        g._frame_cache_key, g._key_version = None, 0
        g._alt_lock = None
        captured: list = []
        monkeypatch.setattr(g, "_write_term", lambda s: captured.append(s))
        monkeypatch.setattr(fl, "_frame_budget", lambda: 10_000)

        # 主区 → 仅主段
        g.area, g.cursor, g.expanded, g.expand_all = "main", 0, "", False
        g._redraw()
        frame = captured[-1]
        assert status_line(bus, MAIN_AGENT_SID) in frame
        assert "sub-status:" not in frame  # 主区不出子段

        # 子区 → 主段 + 子段 (数字来自 bus.stats() 累加 = 2)
        # 切区必须同时 bump _key_version, 否则帧缓存 key 不变 → 同帧命中被跳过
        g.area = "sub"
        g._key_version += 1
        g._redraw()
        frame = captured[-1]
        assert status_line(bus, MAIN_AGENT_SID) in frame
        assert "sub-status:2" in frame


class TestMainStreamWiring:
    """渲染点 1: 主打印流末尾 chat_handler._print_step_lines。

    2026-10-26: 状态栏改由 `_print_step_lines()` 末尾统一打（无工具事件也打），
    调用方不再单独调 `_print_status_line()` —— 旧写法会连打两行同样的状态栏。
    """

    def test_step_lines_is_the_single_call_site(self):
        import inspect
        import cli.handlers.chat_handler as ch
        steps_src = inspect.getsource(ch._print_step_lines)
        assert "_print_status_line()" in steps_src, "步骤列表必须自带状态栏（含无工具事件）"
        # 无工具事件分支也要打状态栏
        assert "if not tool_ev" in steps_src
        assert steps_src.index("if not tool_ev") < steps_src.index("_print_status_line()")

    def test_call_site_after_execute_in_with_history(self):
        import inspect
        import cli.handlers.chat_handler as ch
        src = inspect.getsource(ch.ChatHandler.handle_smart_request_with_history)
        # 调用点钉死在 agent.execute 收尾 (guard 出栈后), 非显示答案段内
        exec_end = src.index("async with guard")
        call = src.index("_print_step_lines()")
        assert exec_end < call
        assert src[call:].index("print_chat_bubble") > 0  # 也出现在答案打印之前/之外 — 只钉存在

    def test_call_site_after_execute_in_smart_request(self):
        import inspect
        import cli.handlers.chat_handler as ch
        src = inspect.getsource(ch.ChatHandler.handle_smart_request)
        assert "async with guard" in src and "_print_step_lines()" in src
        assert src.index("async with guard") < src.index("_print_step_lines()")

    def test_no_duplicate_status_line_call_sites(self):
        """两个调用方都不许再单独打状态栏（会与步骤列表末尾那一行重复）。"""
        import inspect
        import cli.handlers.chat_handler as ch
        for fn in (ch.ChatHandler.handle_smart_request,
                   ch.ChatHandler.handle_smart_request_with_history):
            src = inspect.getsource(fn)
            assert "_print_status_line()" not in src

    def test_prints_one_line_from_bus(self, monkeypatch):
        """_print_status_line 打出的文本段 = bus 主段 status_line (数字全来自累加)。"""
        import builtins
        import cli.handlers.chat_handler as ch

        captured = {}
        bus = _bus()

        # _print_status_line 内部 `from ... import events as _ev` — 该模块对象是全局
        # 共享的, monkeypatch 其 status_line/get_event_bus 即钉死数据源。
        import core.multi_agent_v2.agents.subagent.events as ev_mod
        monkeypatch.setattr(ev_mod, "get_event_bus", lambda: bus)

        # print_color 走 Rich Console (终端 fd), capsys 拿不到 — 改为拦截 print_color
        import cli.colors as colors
        monkeypatch.setattr(colors, "print_color",
                            lambda text, *a, **k: captured.setdefault("line", text))
        ch._print_status_line()
        line = captured["line"]
        # 四类指标段 + 轮次段全在, 且与 bus 累加值一致
        assert "思考6s" in line
        assert "工具4次" in line
        assert "成功2/失败2" in line
        assert "子代理1/2" in line
        assert "轮次3/10" in line

    def test_import_failure_is_silent(self, monkeypatch):
        """import 失败静默 — 主流程零影响 (与 _fleet_live_guard 同红线)。"""
        import builtins
        import cli.colors as colors

        real = colors.print_color

        def _boom(*a, **k):
            raise ImportError("模拟 colors 损坏")

        monkeypatch.setattr(colors, "print_color", _boom)
        try:
            import cli.handlers.chat_handler as ch
            ch._print_status_line()  # 不抛即 pass
        except Exception as e:  # noqa: BLE001
            pytest.fail(f"异常路径泄漏了主流程: {e!r}")
