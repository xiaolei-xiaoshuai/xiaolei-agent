"""TUI 覆盖层三类升级回归守卫 — 2026-10-18 (设计稿差距 P0/P1 落地)。

钉死四件事:
  1. 帧缓存键 = "尾行指纹" 而非 len(_silence_buf): spinner 8帧/秒写 fd1 → 全落静音
     pipe → 旧键每帧必变 → 缓存永远 miss (运行中照旧卡壳)。指纹只认真实流水行,
     spinner 刷帧行被 _stream_tail 过滤 → buf 涨但指纹稳 → 缓存真正生效。
  2. 内容滚动: PgUp/PgDn (5~/6~/Ctrl+U/Ctrl+D) + 视口尾部窗口 — 旧 lines[:max_rows]
     截头部 = 长内容最新行永远看不见; 新窗贴底看最新, 上翻看历史, 带 ▲ 指示。
  3. SGR 鼠标: 滚轮 → mup/mdn (归并滚动), 左键按下 → mclk:x:y → 命中表选卡/切区
     (设计稿§2 "可点卡片切换选中项" 终端侧落地); 开层开 1000h/1006h, 关层关。
  4. KeyDecoder 新键位不破旧映射 (数字/jkq/tab/enter/方向键/CSI-u 原样)。

红线同 fleet_live: 数据面异常一律安全降级, 绝不掀翻渲染; 测试零真 TTY。
"""
import types

import pytest

import cli.fleet_live as fleet_live
import cli.fleet_view as fleet_view
from cli.fleet_live import (
    KeyDecoder,
    _content_hits,
    _dispatch_key,
    _stream_tail,
)
from core.multi_agent_v2.agents.subagent.events import AgentEvent, AgentEventBus, EventKind


# ── 测试脚手架 ────────────────────────────────────────────────────

def _guard(**over):
    """SimpleNamespace 假 guard (真 _redraw 可跑; _write_term 收集帧 для断言)。

    2026-10-30 批 17b (flaky 重归因): 2026-10-29「对话视图接管三区」把 _redraw 默认
    mode 定为 chat, 但本脚手架 SimpleNamespace 无 mode 属性 → getattr 回退 chat →
    误走 render_conversation (未 mock), 卡片/DAG 断言全落空。补 mode="cards"
    (测试断言的全是卡片/DAG 行, 对应 cards 渲染通道)。
    """
    writes = []
    g = types.SimpleNamespace(
        open=True, area="main", view="main", cursor=0, expanded="",
        expand_all=False, scroll=0, bus=AgentEventBus(), mode="cards",
        _silence_fd=None, _silence_buf=bytearray(),
        _frame_cache_key=None, _key_version=0, _loop=None,
        _split_left_w=None, _last_hits=None)
    for k, v in over.items():
        setattr(g, k, v)
    g.writes = writes
    g._write_term = lambda s, _w=writes: _w.append(s)
    return g


def _stub_dispatch(bus=None, **over):
    g = types.SimpleNamespace(
        open=True, area="main", view="main", cursor=0, expanded="",
        expand_all=False, bus=bus if bus is not None else AgentEventBus(),
        mode="cards")  # 2026-10-30 批 17b: 同 _guard, 防 getattr 回退 chat 误路由
    for k, v in over.items():
        setattr(g, k, v)
    return g


def _bus_with_subs(*states):
    bus = AgentEventBus()
    for i, state in enumerate(states):
        bus.publish(AgentEvent(0.0, f"aabb{i}111222", "researcher", "收集任务",
                               EventKind.STATE.value, {"state": state}))
    return bus


def _feed_all(decoder, raw: bytes) -> list:
    keys = []
    for b in raw:
        k = decoder.feed(b)
        if k:
            keys.append(k)
    return keys


# ── 1. 帧缓存键 = 尾行指纹 (spinner 期真生效) ─────────────────────

class TestFrameCacheFingerprint:
    def test_cache_survives_spinner_growth(self, monkeypatch):
        """spinner 只涨 buf 不动指纹 → 缓存命中; 真新行 → 失效重算。"""
        spinner_frame = "\r\x1b[2m\u2819 Thinking\u2026  1.1s".encode("utf-8")
        g = _guard()
        g._silence_buf.extend(b"row0\nrow1\n")
        rows = [[("", f"row-{i}")] for i in range(8)]
        monkeypatch.setattr(fleet_view, "render", lambda *a, **k: [list(r) for r in rows])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 50)
        fleet_live.FleetLiveGuard._redraw(g)
        n0 = len(g.writes)
        assert n0 == 1
        # spinner 刷帧 (buf 增长; 真实 spinner 每帧转轮字符不同也不影响 —
        # 刷帧行一律被 _stream_tail 过滤, 指纹只看过滤后的真实行)
        g._silence_buf.extend(spinner_frame)
        fleet_live.FleetLiveGuard._redraw(g)
        assert len(g.writes) == n0, "buf 涨但尾行指纹不变 → 缓存命中不得重写帧"
        # 真实新行 → 指纹变 → 失效
        g._silence_buf.extend(b"\nreal-line\n")
        fleet_live.FleetLiveGuard._redraw(g)
        assert len(g.writes) == n0 + 1, "真新行必须重算重写"
        # 同指纹再来一遍 → 又命中
        fleet_live.FleetLiveGuard._redraw(g)
        assert len(g.writes) == n0 + 1

    def test_stream_tail_drops_spinner_rows(self):
        raw = "◆ skill · name=analyze  · \u2713\n\r\x1b[2m\u2819 Thinking\u2026  1.1s".encode()
        assert _stream_tail(raw) == ["◆ skill · name=analyze  · \u2713"], \
            "braille spinner 刷帧行不得进面板/指纹"

    def test_stream_tail_keeps_real_rows(self):
        rows = _stream_tail("权限请求 — 代码执行\nAGENT-TICK-3\n".encode())
        assert rows == ["权限请求 — 代码执行", "AGENT-TICK-3"], "普通流水原样保留"


# ── 2. 内容滚动 (PgUp/PgDn + 尾部窗口) ────────────────────────────

class TestScroll:
    def test_pgup_pgdn_and_wheel_scroll(self):
        g = _stub_dispatch()
        assert _dispatch_key(g, "pgup") is True and g.scroll == 12
        assert _dispatch_key(g, "mup") is True and g.scroll == 24    # 滚轮上归并 pgup
        assert _dispatch_key(g, "pgdn") is True and g.scroll == 12
        assert _dispatch_key(g, "mdn") is True and g.scroll == 0     # 滚轮下归并 pgdn
        assert _dispatch_key(g, "mdn") is False and g.scroll == 0    # 0 下限不越界

    def test_esc_and_open_reset_scroll(self):
        g = _stub_dispatch(view="split")
        g.scroll = 30
        assert _dispatch_key(g, "esc") is True and g.scroll == 0
        g2 = types.SimpleNamespace(open=False, area="main", bus=_bus_with_subs("running"))
        assert _dispatch_key(g2, "left") is True
        assert g2.open is True and g2.scroll == 0
        # 视图循环 (←→) 同样重置
        g3 = _stub_dispatch(view="split", bus=_bus_with_subs("running"))
        g3.scroll = 30
        _dispatch_key(g3, "tab")
        assert g3.scroll == 0

    def test_pinned_window_shows_newest_rows(self, monkeypatch):
        """旧 lines[:max_rows] 截头部 = 最新行看不见; 新窗贴底 = 最新行必在帧。"""
        g = _guard()
        rows = [[("", f"row-{i}")] for i in range(60)]
        monkeypatch.setattr(fleet_view, "render", lambda *a, **k: [list(r) for r in rows])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 20)
        fleet_live.FleetLiveGuard._redraw(g)
        frame = "".join(g.writes)
        assert "row-59" in frame, "最新行 (尾部) 必须可见"
        assert "row-0" not in frame, "超出视口的旧行被窗口裁掉 (可见历史交 PgUp)"
        assert "▲" not in frame, "贴底态无翻页指示"

    def test_scroll_up_window_marks_indicator(self, monkeypatch):
        g = _guard()
        g.scroll = 40
        rows = [[("", f"row-{i}")] for i in range(60)]
        monkeypatch.setattr(fleet_view, "render", lambda *a, **k: [list(r) for r in rows])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 20)
        fleet_live.FleetLiveGuard._redraw(g)
        frame = "".join(g.writes)
        assert "row-19" in frame and "row-59" not in frame, "上翻后窗口前移"
        assert "▲ 上翻 40 行" in frame, "翻页态提示行可见"


# ── 3. KeyDecoder 新键位 (不破旧映射) ─────────────────────────────

class TestKeyDecoderNewKeys:
    @pytest.mark.parametrize("raw,keys", [
        (b"\x1b[5~", ["pgup"]),            # PageUp
        (b"\x1b[6~", ["pgdn"]),            # PageDown
        (b"\x15", ["pgup"]),               # Ctrl+U
        (b"\x04", ["pgdn"]),               # Ctrl+D
        (b"\x1b[<64;10;5M", ["mup"]),      # 滚轮上
        (b"\x1b[<65;10;5M", ["mdn"]),      # 滚轮下
        (b"\x1b[<0;36;9M", ["mclk:36:9"]),  # 左键按下 (x=36 列, y=9 行)
        (b"\x1b[<0;36;9m", []),            # 释放 — 忽略 (防双发)
        (b"\x1b[<32;36;9M", []),           # drag/motion — 忽略
        (b"\x1b[3~", []),                  # Delete 依旧不映射
        (b"\x1b[D", ["left"]),             # 旧键位: 方向键
        (b"\x1b[8656;1u", ["left"]),       # 旧键位: Kitty CSI-u
        (b"q\x1b[13;1u", ["q", "enter"]),  # 旧键位: q/enter
    ])
    def test_decode(self, raw, keys):
        assert _feed_all(KeyDecoder(), raw) == keys


# ── 4. 鼠标点击 (命中表选卡/切区) ─────────────────────────────────

class TestMouseClick:
    def test_click_card_selects_cursor(self, monkeypatch):
        bus = _bus_with_subs("running", "completed")
        g = _guard(bus=bus)   # area=view=main → 路由落 fleet_view.render (mock 钉点)
        rows = [
            [("class:fleet_title", "■ 子代理区")],
            [("class:fleet_sel", "▏▏ ▶ ● [researcher] 收集任务 (aabb01)")],
            [("", "      running · 轮次 1/10")],
            [("", " ")],
            [("class:fleet_run", "   ● [researcher] 收集任务 (aabb11)")],
            [("", "      completed")],
        ]
        monkeypatch.setattr(fleet_view, "render", lambda *a, **k: [list(r) for r in rows])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 60)
        fleet_live.FleetLiveGuard._redraw(g)
        # 卡2头行在内容 idx4 → 帧 row 5 (1-based) — 点击任意列整行命中
        assert _dispatch_key(g, "mclk:10:5") is True
        assert g.cursor == 1, "点第二张卡 → 光标移到该卡"
        # 点卡2状态行 (idx5 → y6) 同卡命中
        assert _dispatch_key(g, "mclk:3:6") is False, "光标已在该卡 — 幂等"

    def test_click_state_row_selects_card(self, monkeypatch):
        """块面状态行 (头行下一行) 同挂该卡。"""
        bus = _bus_with_subs("running", "completed")
        g = _guard(bus=bus)
        rows = [[("", "▶ ● [researcher] 收集任务 (aabb11)")], [("", "  completed")]]
        monkeypatch.setattr(fleet_view, "render", lambda *a, **k: [list(r) for r in rows])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 60)
        fleet_live.FleetLiveGuard._redraw(g)
        assert _dispatch_key(g, "mclk:8:2") is True   # y2 = 状态行
        assert g.cursor == 1

    def test_click_title_switches_area(self, monkeypatch):
        bus = _bus_with_subs()   # 空 bus → sids 空, view 保持 main
        g = _guard(bus=bus)
        g.area = "sub"
        rows = [[("", "■ 主代理 · 主对话区")], [("", "（本会话主代理尚无工具活动）")]]
        monkeypatch.setattr(fleet_view, "render", lambda *a, **k: [list(r) for r in rows])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 60)
        fleet_live.FleetLiveGuard._redraw(g)
        assert _dispatch_key(g, "mclk:5:1") is True   # y1 = 标题行
        assert g.area == "main" and g.view == "main", "点标题 → 切区"
        assert g.scroll == 0

    def test_split_title_x_routing(self):
        """split 头行左右两个标题同一行: x 决定命中左 (main) 还是右 (sub)。"""
        bus = _bus_with_subs("running")
        g = _stub_dispatch(bus=bus, view="split", area="sub", _split_left_w=20)
        rows = [[("", "■ 主代理 · 主对话区   │   ■ 子代理区")]]
        g._last_hits = _content_hits(bus, rows)
        assert _dispatch_key(g, "mclk:5:1") is True
        assert g.area == "main", "x=5 落左栏 → 切 main"
        g2 = _stub_dispatch(bus=bus, view="split", area="sub", _split_left_w=20)
        g2._last_hits = _content_hits(bus, rows)
        assert _dispatch_key(g2, "mclk:40:1") is False, "右侧 sub 标题 — 已在 sub, 幂等 False"
        assert g2.area == "sub"

    def test_click_node_jumps_real_card(self, monkeypatch):
        """orch 节点行 (tid) → 映射真卡 → 跳 sub 视图选卡。"""
        bus = AgentEventBus()
        bus.publish(AgentEvent(0.0, "aabb0111222", "researcher", "收集任务",
                               EventKind.STATE.value,
                               {"state": "running", "orch": {"task_id": "t1",
                                                              "batch": "b1"}}))
        bus.publish(AgentEvent(0.0, "aabb1111222", "explorer", "读源码",
                               EventKind.STATE.value,
                               {"state": "completed", "orch": {"task_id": "t2",
                                                                "batch": "b1"}}))
        g = _guard(bus=bus)
        g.area = "orch"
        rows = [
            [("class:fleet_title", "■ 编排协作区 (DAG)")],
            [("class:fleet_run", "   ● t2 [explorer] 读源码")],
            [("class:fleet_dim", "      running · 依赖: t1")],
        ]
        monkeypatch.setattr(fleet_view, "render_orch", lambda *a, **k: [list(r) for r in rows])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 60)
        fleet_live.FleetLiveGuard._redraw(g)
        assert _dispatch_key(g, "mclk:10:2") is True
        assert g.area == "sub" and g.cursor == 1, "点 orch 节点 t2 → 跳真卡光标 1"

    def test_click_detail_head_returns_split(self, monkeypatch):
        g = _guard(bus=_bus_with_subs("running"))
        g.view, g.area = "detail", "sub"
        monkeypatch.setattr(fleet_view, "render", lambda *a, **k: None)
        monkeypatch.setattr(fleet_view, "render_sub_detail",
                            lambda *a, **k: [[("", "◄ 子代理详情 · 全屏接管")],
                                             [("", "（无活动）")]])
        monkeypatch.setattr(fleet_live, "_frame_budget", lambda: 60)
        fleet_live.FleetLiveGuard._redraw(g)
        assert _dispatch_key(g, "mclk:3:1") is True
        assert g.view == "split", "点详情头 → 返回 split"

    def test_click_outside_hits_is_noop(self):
        g = _stub_dispatch()
        g._last_hits = [[], []]
        assert _dispatch_key(g, "mclk:5:1") is False
        assert _dispatch_key(g, "mclk:5:99") is False, "越界行不炸"
        assert _dispatch_key(g, "mclk:bad:input") is False, "坏参数安全降级"


# ── 5. 鼠标追踪开关 (开层启用 / 关层还原) ──────────────────────────

class TestMouseTrackingToggle:
    def test_enter_alt_enables_mouse(self, monkeypatch, capsys):
        g = fleet_live.FleetLiveGuard()
        monkeypatch.setattr(g, "_enter_silence", lambda: None)
        monkeypatch.setattr(g, "_schedule_pane_refresh", lambda: None)
        g._enter_alt()
        assert g._in_alt is True
        out = capsys.readouterr().out
        assert "\x1b[?1049h" in out
        assert "\x1b[?1000h" in out, "开层必须启用鼠标按钮追踪"
        assert "\x1b[?1006h" in out, "开层必须启用 SGR 鼠标编码"
        # 关层还原
        monkeypatch.setattr(g, "_exit_silence", lambda: b"")
        g._exit_alt()
        out = capsys.readouterr().out
        assert "\x1b[?1049l" in out
        assert "\x1b[?1000l" in out and "\x1b[?1006l" in out, "关层必须关鼠标追踪"


# ── 6. 命中表纯函数红线 ────────────────────────────────────────────

class TestContentHitsRobust:
    def test_bus_exception_yields_empty_rows(self, monkeypatch):
        def _boom(_b):
            raise RuntimeError("bus 坏了")
        monkeypatch.setattr(fleet_view, "sub_cards", _boom)
        hits = _content_hits(AgentEventBus(), [[("", "▶ ● [x] t (aabbcc)")], [("", ""), ]])
        assert len(hits) == 2 and hits[0] == [], "数据面异常 → 同长空表, 不抛"

    def test_no_false_positive_from_plain_text(self):
        hits = _content_hits(AgentEventBus(), [[("", "结果数 (aabbcc) 条 · 工具 3")]])
        assert hits[0] == [], "行无状态图标 (▶●✓…) 时 (aabbcc) 不误挂候选"
