"""回归守卫: 会话切换 UX Phase 2/3 接线 (2026-11-19, 接 4830b416 Phase 1 骨架)。

本轮接线三件 (三个新模块全由并发 agent 建, 本文件钉死**接线语义**):
  ① 侧栏 3s live 刷新 (cli/session_sidebar_refresh.SessionSidebarCollector):
     /switch panel 开栏成功 → 起收集器; close → 停收集器; 线程一次性,
     重开栏 new 一个不复用; on_update 绑 PTApp 线程安全口
     update_session_sidebar_live (只刷内存快照 + invalidate, 不 _rebuild_layout —
     布局树变更只许在命令行; DB 读全发生在收集器线程, 渲染红线不变)。
  ② CC 式 6-tab 会话面板 (/switch cc, cli/session_panel_view.CCStyleSessionPanel):
     TUI 走 custom_panel_blocking 通道 (与 /plugin 同一套壳), 数据命令时灌
     (session_overview + _join_exit_reasons + compute_stats), 详情 ENTER 的
     close 值 = sid → 落 handle_switch 下方直接切换 (不新造切换逻辑);
     非 TUI / ESC → 回落文本列表 / 什么都不做。
  ③ C11 切换渲染路由 pin: /switch 全量历史渲染在 TUI 下必须走
     _tui_log_buffer().append_line (全屏日志区), 不走裸 print — agent C 报的
     "gap #1 (渲染绕开 log_buffer)" 经核验**不成立** (代码本就分流), 本 pin
     防止将来有人改回裸 stdout。
"""
from pathlib import Path
from types import SimpleNamespace

_REPO = Path(__file__).resolve().parents[2]
_PTAPP = _REPO / "cli" / "pt_app.py"
_HANDLER = _REPO / "cli" / "handlers" / "session_handler.py"

import sys  # noqa: E402

sys.path.insert(0, str(_REPO))

import pytest  # noqa: E402

from cli.pt_app import PTInputSession  # noqa: E402
from cli.handlers import session_handler as sh  # noqa: E402
from cli.handlers.session_handler import (  # noqa: E402
    SessionHandler, _join_exit_reasons, _SWITCH_PANEL_DONE)


class _FakeCli:
    session_id = "aaaa00"
    user_id = "default_user"

    def __init__(self):
        from cli.command_parser import CommandParser
        self.command_parser = CommandParser()


def _sess():
    return PTInputSession(_FakeCli(), persistent=True)


def _items(n=2):
    return [{"id": f"aaaa{10 + i}", "status": "complete", "label": "完成",
             "stale": False, "title": f"任务 {i}", "task": f"做任务 {i}",
             "turns": 1 + i, "rows": 3 * (1 + i),
             "last_activity": "2026-11-19 10:20", "is_child": False}
            for i in range(n)]


def _fake_mgr(items=None):
    return SimpleNamespace(session_overview=lambda **kw: {
        "items": items if items is not None else _items(),
        "total_sessions": 2, "total_running": 0, "total_with_content": 2,
        "matched": 2, "status_counts": {"complete": 2}})


class _FakeSidebarApp:
    """handler 侧的最小 PTApp 桩: open/close/live 三个口都记下来。"""

    def __init__(self, open_ok=True):
        self.open_ok = open_ok
        self.live_calls = []
        self.toggle_calls = 0
        self.rows = None

    def open_session_sidebar(self, rows, active_sid="", term_w=None):
        self.rows = [dict(r) for r in (rows or [])]
        return self.open_ok

    def toggle_session_sidebar(self, term_w=None):
        self.toggle_calls += 1
        return False

    def update_session_sidebar_live(self, rows, active_sid=""):
        self.live_calls.append((list(rows or []), active_sid))


# ── ①-A PTApp.update_session_sidebar_live: 线程安全 live 口 ─────────────────

class TestLiveUpdateApi:
    def test_live_update_refreshes_snapshot_and_invalidates_when_open(self):
        s = _sess()
        s.open_session_sidebar(_items(), "aaaa00", term_w=180)
        calls = []
        s._invalidate = lambda: calls.append(1)
        new_rows = [{"sid": "bbbb01", "line": "bbb", "active": True}]
        s.update_session_sidebar_live(new_rows, "bbbb01")
        assert calls, "侧栏开着时 live 刷新必须 invalidate (否则新行不显形)"
        assert [r["sid"] for r in s._session_rows] == ["bbbb01"]
        assert s._session_active_sid == "bbbb01"

    def test_live_update_hidden_no_invalidate(self):
        s = _sess()
        calls = []
        s._invalidate = lambda: calls.append(1)
        s.update_session_sidebar_live([{"sid": "x", "line": "L"}], "x")
        assert calls == [], "侧栏关着时 live 刷新只更新快照, 不 invalidate"
        assert [r["sid"] for r in s._session_rows] == ["x"]

    def test_live_update_does_not_rebuild_layout(self):
        """线程红线: live 口**不许** _rebuild_layout — 布局树变更只许在命令行
        (后台线程改布局会撕裂 alt screen 渲染)。"""
        src = _PTAPP.read_text(encoding="utf-8")
        m = src[src.index("def update_session_sidebar_live"):]
        m = m[:m.index("\n    def ", 10)]
        assert "_rebuild_layout()" not in m, "live 口不许重建布局树 (后台线程红线)"
        assert "_invalidate" in m

    def test_live_update_closes_render_loop(self):
        """开栏(旧数据) → live 刷新(新行) → 渲染出新行 + 点击快照重新对齐。"""
        s = _sess()
        s.open_session_sidebar(_items(2), "aaaa00", term_w=180)
        s.session_sidebar_lines(48, 10)
        # line 字段是 handler 层格式化好的整行文本 (sid 已嵌在行里, 与开栏同口径)
        s.update_session_sidebar_live([
            {"sid": "cccc01", "line": "  ● cccc01 [完成] 1 轮/3 行", "active": True}],
            "cccc01")
        from prompt_toolkit.formatted_text import fragment_list_to_text
        texts = [fragment_list_to_text(r) for r in s.session_sidebar_lines(48, 10)[1:-1]]
        assert any("cccc01" in t for t in texts), "live 刷新后渲染必须见新会话"
        assert s._session_click_sids == ["cccc01"], "点击快照必须随 live 数据重对齐"


# ── ①-B 收集器生命周期 (handler 侧) ────────────────────────────────────────

class _FakeCollector:
    instances = []

    def __init__(self, poll_fn, on_update, interval=3.0, **kw):
        self.poll_fn = poll_fn
        self.on_update = on_update
        self.interval = interval
        self.alive = True
        type(self).instances.append(self)

    def is_alive(self):
        return self.alive

    def start(self):
        self.alive = True

    def stop(self):
        self.alive = False
        return True


def _handler_with_fake_collector(monkeypatch):
    monkeypatch.setattr(
        "cli.session_sidebar_refresh.SessionSidebarCollector", _FakeCollector)
    _FakeCollector.instances.clear()
    cli = SimpleNamespace(session_id="aaaa00", user_id="test_user")
    return SessionHandler(cli), _FakeCollector.instances


class TestCollectorLifecycle:
    def test_open_starts_collector(self, monkeypatch):
        h, insts = _handler_with_fake_collector(monkeypatch)
        app = _FakeSidebarApp(open_ok=True)
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)
        assert h._switch_panel_enter(_fake_mgr(), "") is _SWITCH_PANEL_DONE
        assert len(insts) == 1, "开栏成功必须起收集器"
        assert h._sidebar_collector is insts[0]

    def test_collector_poll_produces_sidebar_rows(self, monkeypatch):
        h, insts = _handler_with_fake_collector(monkeypatch)
        app = _FakeSidebarApp(open_ok=True)
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)
        h._switch_panel_enter(_fake_mgr(), "")
        rows = insts[0].poll_fn()
        assert [r["sid"] for r in rows] == ["aaaa10", "aaaa11"]
        assert all(k in r for r in rows for k in ("sid", "line", "active"))
        assert rows[0]["active"] is False, \
            "aaaa00 是 cli.session_id 但不在 overview → active 必须按 item 比对"

    def test_on_update_routes_to_thread_safe_api(self, monkeypatch):
        h, insts = _handler_with_fake_collector(monkeypatch)
        app = _FakeSidebarApp(open_ok=True)
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)
        h._switch_panel_enter(_fake_mgr(), "")
        insts[0].on_update([{"sid": "dddd01", "line": "L", "active": True}], "dddd01")
        assert app.live_calls == [
            ([{"sid": "dddd01", "line": "L", "active": True}], "dddd01"),
        ], "on_update 必须走 update_session_sidebar_live (线程安全口)"

    def test_close_stops_collector(self, monkeypatch):
        h, insts = _handler_with_fake_collector(monkeypatch)
        app = _FakeSidebarApp(open_ok=True)
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)
        h._switch_panel_enter(_fake_mgr(), "")
        h._switch_panel_enter(_fake_mgr(), "close")
        assert not insts[0].alive and h._sidebar_collector is None

    def test_narrow_terminal_no_collector(self, monkeypatch):
        h, insts = _handler_with_fake_collector(monkeypatch)
        app = _FakeSidebarApp(open_ok=False)     # 窄终端开栏被拒 → 回落 picker
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)
        monkeypatch.setattr(sh, "_pick_session",
                            lambda *a, **kw: (True, "aaaa10"))
        picked = h._switch_panel_enter(_fake_mgr(), "")
        assert picked == "aaaa10" and not insts, "开不了栏不许起收集器"

    def test_reopen_creates_fresh_collector(self, monkeypatch):
        """Thread 一次性: 停掉后重开栏必须 new 实例, 不复用旧对象。"""
        h, insts = _handler_with_fake_collector(monkeypatch)
        app = _FakeSidebarApp(open_ok=True)
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)
        h._switch_panel_enter(_fake_mgr(), "")
        h._stop_sidebar_collector()
        h._start_sidebar_collector(app, _fake_mgr())
        assert len(insts) == 2 and h._sidebar_collector is insts[1]


# ── ② CC 式 6-tab 面板 (/switch cc) ────────────────────────────────────────

class _FakePanelApp:
    def __init__(self, close_value=None):
        self.close_value = close_value
        self.panels = []

    def custom_panel_blocking(self, panel, default=None):
        self.panels.append(panel)
        return self.close_value


class TestCcPanelRouting:
    def test_non_tui_falls_back_to_text_list(self, monkeypatch):
        h = SessionHandler(SimpleNamespace(session_id="aaaa00"))
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: None)
        rendered = []
        monkeypatch.setattr(sh, "_render_session_overview",
                            lambda *a, **kw: rendered.append(1))
        assert h._switch_cc_panel_enter(_fake_mgr(), "") is _SWITCH_PANEL_DONE
        assert rendered == [1], "非 TUI 必须回落文本总览 (与 panel 动词同口径)"

    def test_tui_enter_detail_returns_sid(self, monkeypatch):
        h = SessionHandler(SimpleNamespace(session_id="aaaa00"))
        app = _FakePanelApp(close_value="aaaa11")
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)

        def _fake_join(items):
            for it in items:
                it["exit_reason"] = "plan_completed"

        monkeypatch.setattr(sh, "_join_exit_reasons", _fake_join)
        got = h._switch_cc_panel_enter(_fake_mgr(), "排序")
        assert got == "aaaa11", "详情 ENTER 的 close 值 = sid → 落直接切换"
        from cli.session_panel_view import CCStyleSessionPanel
        p = app.panels[0]
        assert isinstance(p, CCStyleSessionPanel)
        assert p._state["search"] == "排序", "rest 作初始搜索词灌进 state"
        assert p._state["current_sid"] == "aaaa00"
        assert p._state["items"][0]["exit_reason"] == "plan_completed"
        st = p._state["stats"]
        assert st["total"] == 2 and st["completed"] == 2, "统计由 compute_stats 灌好"

    def test_tui_esc_cancels_no_switch(self, monkeypatch):
        h = SessionHandler(SimpleNamespace(session_id="aaaa00"))
        app = _FakePanelApp(close_value=None)
        monkeypatch.setattr("cli.tui_bridge.active_session", lambda: app)
        monkeypatch.setattr(sh, "_join_exit_reasons", lambda items: None)
        assert h._switch_cc_panel_enter(_fake_mgr(), "") is _SWITCH_PANEL_DONE

    def test_verb_dispatch_covers_cc(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert 'verb in ("panel", "sidebar", "cc")' in src
        assert "def _switch_cc_panel_enter" in src
        m = src[src.index("def _switch_cc_panel_enter"):]
        m = m[:m.index("\n    def ", 10)]
        assert "custom_panel_blocking" in m, "必须走既有 CC 面板通道 (与 /plugin 同壳)"
        assert "CCStyleSessionPanel" in m
        assert "_join_exit_reasons" in m, "exit_reason 注入必须在灌 state 之前"

    def test_switch_cc_docstring_documented(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert "/switch cc" in src


# ── ②-B _join_exit_reasons: exit_reason 注入 (runs/ 痕迹双源) ──────────────

class TestJoinExitReasons:
    def _patch_run_state(self, monkeypatch, tmp_path, unfinished, done_sids):
        monkeypatch.setattr("core.memory.run_state.list_unfinished",
                            lambda **kw: unfinished)
        monkeypatch.setattr("core.memory.run_state.is_done",
                            lambda sid: sid in done_sids)
        monkeypatch.setattr("core.memory.run_state.run_dir",
                            lambda sid: tmp_path / sid)

    def test_unfinished_reason_merged(self, monkeypatch, tmp_path):
        self._patch_run_state(monkeypatch, tmp_path,
                              [{"session_id": "aaaa10", "exit_reason": "verification_failed"}],
                              set())
        items = _items(1)
        _join_exit_reasons(items)
        assert items[0]["exit_reason"] == "verification_failed"

    def test_done_file_reason_read(self, monkeypatch, tmp_path):
        (tmp_path / "aaaa10").mkdir()
        (tmp_path / "aaaa10" / "done").write_text(
            "exit_reason: plan_completed\nat: 2026-11-19\n", encoding="utf-8")
        self._patch_run_state(monkeypatch, tmp_path, [], {"aaaa10"})
        items = _items(1)
        _join_exit_reasons(items)
        assert items[0]["exit_reason"] == "plan_completed"

    def test_existing_reason_not_overwritten(self, monkeypatch, tmp_path):
        self._patch_run_state(monkeypatch, tmp_path,
                              [{"session_id": "aaaa10", "exit_reason": "x"}], set())
        items = [{"id": "aaaa10", "exit_reason": "ledger_value"}]
        _join_exit_reasons(items)
        assert items[0]["exit_reason"] == "ledger_value"

    def test_no_trace_leaves_item_untouched(self, monkeypatch, tmp_path):
        self._patch_run_state(monkeypatch, tmp_path, [], set())
        items = _items(1)
        _join_exit_reasons(items)
        assert "exit_reason" not in items[0], "无痕迹不注 — provider 按 status 降级"

    def test_run_state_broken_survives(self, monkeypatch, tmp_path):
        def _boom(**kw):
            raise RuntimeError("runs 目录炸了")
        monkeypatch.setattr("core.memory.run_state.list_unfinished", _boom)
        monkeypatch.setattr("core.memory.run_state.is_done",
                            lambda sid: False)
        monkeypatch.setattr("core.memory.run_state.run_dir", lambda sid: tmp_path / sid)
        items = _items(1)
        _join_exit_reasons(items)          # 不许抛
        assert "exit_reason" not in items[0]


# ── ③ C11 切换渲染路由 pin (gap #1 不成立的固化) ────────────────────────────

class TestC11RoutingPin:
    def test_tui_history_routes_to_log_buffer(self):
        """/switch 全量历史: TUI 下必须 _tui_log_buffer().append_line (全屏日志区
        立即可见), 不许改回裸 print (绕开 alt screen → 用户看见「没反应」)。"""
        src = _HANDLER.read_text(encoding="utf-8")
        assert "from cli.tui_bridge import _tui_log_buffer" in src
        assert "_lb.append_line" in src
        assert "if _lb is not None:" in src, "TUI/非 TUI 双分支的判据不许丢"


# ── ③-B C11 替换语义 (agent C gap 1+2: 全量历史追加而非替换 / 上翻不跳底) ────

class TestC11ReplaceNotAppend:
    def test_reset_log_view_clears_and_jumps_bottom(self):
        """reset_log_view = 清日志缓冲 + 归零上翻 (follow)。全量历史铺屏是
        **替换**不是追加, 且必须跳底 (正上翻时 scroll_back 会被 _on_log_changed
        锚定, 不归零新历史滚不回来)。"""
        s = _sess()
        buf = s.log_buffer
        assert buf is not None, "persistent=True 必须有日志缓冲"
        buf.append_line("旧会话日志 A")
        buf.append_line("旧会话日志 B")
        s._log_control.scroll_back = 42        # 模拟用户正上翻
        s.reset_log_view()
        assert "旧会话日志 A" not in buf.text(), "旧日志必须被整体清掉"
        assert s._log_control.scroll_back == 0, "归零上翻 = 跳底 (follow)"
        buf.append_line("新会话历史 1")
        buf.append_line("新会话历史 2")
        assert buf.text().count("新会话历史") == 2 and "旧" not in buf.text()

    def test_reset_log_view_noop_when_no_control(self):
        """非全屏 (无日志控件) → no-op 不抛, 命令层调用方 fire-and-forget。"""
        s = _sess()
        s._log_control = None
        s.reset_log_view()          # 不许抛
        assert s._log_control is None

    def test_c11_branch_resets_before_append(self):
        """handler 源码 pin: C11 TUI 分支里 reset_log_view 必须发生在
        「取 _lb」与「第一次 _lb.append_line」之间 (先清后铺, 顺序不许反)。"""
        src = _HANDLER.read_text(encoding="utf-8")
        m = src[src.index("_lb = _tui_log_buffer()"):]
        m = m[:m.index("_lb.append_line")]
        assert "reset_log_view()" in m, "C11 铺全量历史前必须清日志区 (替换语义)"
