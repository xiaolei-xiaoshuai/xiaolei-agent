"""fleet_live 纯函数单测 — 执行期智能体视图覆盖层的无终端可测面。

约定: KeyDecoder/_dispatch_key/lines_to_ansi/_reader_loop 全部纯函数面,
测试不发真键不碰真 TTY (select/read 可注入; 门控与接线守卫归
tests/regress/test_regress_fleet_live_wiring.py)。
"""
import asyncio
import threading

from core.multi_agent_v2.agents.subagent.events import AgentEvent, AgentEventBus, EventKind
from cli.fleet_live import (
    KeyDecoder,
    _dispatch_key,
    _reader_loop,
    _stream_tail,
    lines_to_ansi,
)


# ── KeyDecoder ────────────────────────────────────────────────────

def _feed_all(decoder: KeyDecoder, raw: bytes) -> list:
    """按字节喂解码器, 返回途中解出的键名序列。"""
    keys = []
    for b in raw:
        k = decoder.feed(b)
        if k:
            keys.append(k)
    return keys


def test_key_decoder_csi_arrows():
    d = KeyDecoder()
    assert _feed_all(d, b"\x1b[D") == ["left"]
    assert _feed_all(d, b"\x1b[A") == ["up"]
    assert _feed_all(d, b"\x1b[C") == ["right"]
    assert _feed_all(d, b"\x1b[B") == ["down"]
    # 参数化箭头 (修饰键): 终字节仍解
    assert _feed_all(d, b"\x1b[1;5A") == ["up"]


def test_key_decoder_ss3_legacy_arrows():
    d = KeyDecoder()
    assert _feed_all(d, b"\x1bOA") == ["up"]
    assert _feed_all(d, b"\x1bOB") == ["down"]
    assert _feed_all(d, b"\x1bOD") == ["left"]


def test_key_decoder_csi_u():
    d = KeyDecoder()
    assert _feed_all(d, b"\x1b[8656;1u") == ["left"]
    assert _feed_all(d, b"\x1b[8657:1:1u") == ["up"]
    assert _feed_all(d, b"\x1b[8658;1u") == ["right"]
    assert _feed_all(d, b"\x1b[8659;1u") == ["down"]
    assert _feed_all(d, b"\x1b[9;1u") == ["tab"]
    assert _feed_all(d, b"\x1b[13;1u") == ["enter"]
    assert _feed_all(d, b"\x1b[27;1u") == ["esc"]
    # 键释放 (event=3) 忽略; 未映射码点 (F5=49) 忽略
    assert _feed_all(d, b"\x1b[8656;1:3u") == []
    assert _feed_all(d, b"\x1b[49;1u") == []


def test_key_decoder_xterm_modify_other_keys():
    d = KeyDecoder()
    assert _feed_all(d, b"\x1b[536;224~") == ["up"]
    assert _feed_all(d, b"\x1b[536;225~") == ["down"]
    assert _feed_all(d, b"\x1b[536;226~") == ["right"]
    assert _feed_all(d, b"\x1b[536;227~") == ["left"]
    # 27;mod;N 通用形: N 是 Unicode 码点 (Kitty 语义) — 方向键 8656 带修饰键可达
    assert _feed_all(d, b"\x1b[27;5;8656~") == ["left"]
    # N 未映射 (如 'ä'=224 / F5=59) 忽略; 普通 Delete (3~) 忽略
    assert _feed_all(d, b"\x1b[27;1;224~") == []
    assert _feed_all(d, b"\x1b[27;1;59~") == []
    assert _feed_all(d, b"\x1b[3~") == []


def test_key_decoder_plain_bytes():
    d = KeyDecoder()
    assert _feed_all(d, b"123jkq\t\r\n") == [
        "1", "2", "3", "down", "up", "q", "tab", "enter", "enter"]
    # 未映射可打印字节吞掉, 状态机不坏
    assert _feed_all(d, b"xz\x01") == []


def test_key_decoder_esc_swallow_then_recovers():
    d = KeyDecoder()
    assert _feed_all(d, b"\x1b\x01q") == ["q"], "ESC + 杂字节吞回 PLAIN 后 q 照常解"
    # ESC + 非序列引导字节同上
    assert _feed_all(d, b"\x1bA") == []
    assert _feed_all(d, b"q") == ["q"]


def test_key_decoder_lone_esc_timeout():
    d = KeyDecoder()
    assert d.feed(0x1B) is None
    assert d.pending_esc() is True
    assert d.timeout() == "esc"
    assert d.pending_esc() is False
    assert d.timeout() is None, "窗口结束后 timeout 无副作用"


def test_key_decoder_param_cap_discards_sequence():
    d = KeyDecoder()
    raw = b"\x1b[" + b"9" * 40 + b"D"  # 参数超 32 字节 — 整条作废
    assert _feed_all(d, raw) == []
    assert _feed_all(d, b"q") == ["q"], "废序列后解码器恢复"


# ── _dispatch_key ────────────────────────────────────────────────

def _stub_guard(bus=None, **overrides):
    import types
    g = types.SimpleNamespace(
        open=False, area="main", cursor=0, expanded="",
        bus=bus if bus is not None else AgentEventBus())
    for k, v in overrides.items():
        setattr(g, k, v)
    return g


def _bus_with_two_subs() -> AgentEventBus:
    bus = AgentEventBus()

    def st(sid, state):
        bus.publish(AgentEvent(0.0, sid, sid[:6], "任务", EventKind.STATE.value,
                               {"state": state}))

    st("saaa111", "running")
    st("bbbb222", "completed")
    return bus


def test_dispatch_closed_only_left_opens():
    g = _stub_guard()
    for k in ("2", "up", "esc", "a"):
        assert _dispatch_key(g, k) is False
        assert g.open is False
    assert _dispatch_key(g, "left") is True
    assert g.open is True and g.cursor == 0 and g.expanded == ""
    assert g.area == "main", "无子代理/无编排卡 → 开主区 (主区总有工具流水, 保证不空)"


def test_dispatch_default_area_prefers_sub_then_orch():
    """默认区智能选择: 有子代理卡 → sub; 只有编排伪卡 → orch。"""
    g1 = _stub_guard(bus=_bus_with_two_subs())
    assert _dispatch_key(g1, "left") and g1.area == "sub"
    bus_o = AgentEventBus()
    bus_o.publish(AgentEvent(0.0, "orch:b1:t1", "orchb1", "任务",
                             EventKind.STATE.value, {"state": "pending"}))
    g2 = _stub_guard(bus=bus_o)
    assert _dispatch_key(g2, "left") and g2.area == "orch"


def test_dispatch_jump_and_cycle():
    """area 由 view 派生: view 循环 split→detail→main→split, area 随 view 同步.
    2026-10-17: orch 全屏 — 按 3 设 area=orch, view=main (全屏, 不参与 split 布局),
    其下 ←→/tab 先回基线 sub 再循环 (防 area 被打飞丢失编排全屏).
    注意: 1/2/3 直接设 area (不经过 _sync_area_from_view), 所以 area=view 可能不同步."""
    bus = _bus_with_two_subs()
    g = _stub_guard(bus=bus, open=True, area="main", view="main")
    # 1/2/3 直接设 area: main→sub→orch (view 跟随: main→split→main, orch 全屏)
    assert _dispatch_key(g, "1") and g.area == "main" and g.view == "main"
    assert _dispatch_key(g, "2") and g.area == "sub" and g.view == "split"
    assert _dispatch_key(g, "3") and g.area == "orch" and g.view == "main"
    # right = orch 全屏 → 先回基线 sub/split (不进入 view 循环)
    assert _dispatch_key(g, "right") and g.area == "sub" and g.view == "split"
    # right = split→detail, _sync_area_from_view → area=sub
    assert _dispatch_key(g, "right") and g.area == "sub" and g.view == "detail"
    # tab = right: detail→main, area=main
    assert _dispatch_key(g, "tab") and g.area == "main" and g.view == "main"
    # left: main→detail (backward cycle), area=sub (view≠main)
    assert _dispatch_key(g, "left") and g.area == "sub" and g.view == "detail"
    # left: detail→split, area=sub
    assert _dispatch_key(g, "left") and g.area == "sub" and g.view == "split"
    # 切区清展开
    g2 = _stub_guard(bus=bus, open=True, area="sub", expanded="saaa111")
    assert _dispatch_key(g2, "3") and g2.expanded == ""


def test_dispatch_sub_cursor_wraps_only_in_sub():
    bus = _bus_with_two_subs()
    g = _stub_guard(bus=bus, open=True, area="sub", cursor=1)
    assert _dispatch_key(g, "up") and g.cursor == 0
    assert _dispatch_key(g, "k") and g.cursor == 1
    assert _dispatch_key(g, "down") and g.cursor == 0, "2 卡取模回绕"
    # 主区无光标 — no-op
    g_main = _stub_guard(bus=bus, open=True, area="main", cursor=5)
    assert _dispatch_key(g_main, "down") is False and g_main.cursor == 5
    # 子区无卡 — no-op
    g_empty = _stub_guard(bus=AgentEventBus(), open=True, area="sub")
    assert _dispatch_key(g_empty, "down") is False


def test_dispatch_enter_jumps_then_toggles():
    bus = _bus_with_two_subs()
    cards = bus.agents()
    sid0 = str(cards[0]["sid"])
    g = _stub_guard(bus=bus, open=True, area="main", cursor=0)
    assert _dispatch_key(g, "enter") and g.area == "sub"
    assert _dispatch_key(g, "enter") and g.expanded == sid0, "enter 展开光标卡"
    assert _dispatch_key(g, "enter") and g.expanded == "", "再 enter 收起"


def test_dispatch_close_on_esc_q():
    g = _stub_guard(open=True, area="sub", expanded="x")
    assert _dispatch_key(g, "esc") and g.open is False and g.expanded == ""
    g2 = _stub_guard(open=True)
    assert _dispatch_key(g2, "q") and g2.open is False


def test_dispatch_unknown_key_no_state_change():
    g = _stub_guard(open=True, area="orch")
    for k in ("a", "5", "left-shift", ""):
        assert _dispatch_key(g, k) is False
    assert g.area == "orch"


# ── lines_to_ansi ────────────────────────────────────────────────

def test_lines_to_ansi_style_mapping_exact():
    lines = [
        [("class:fleet_title", "■ 主代理")],
        [("class:fleet_ok", "✓ read_file"), ("class:fleet_dim", " · 200 行")],
        [("class:fleet_sel", "▶ [a] 任务")],
        [("", "提示行")],
    ]
    out = lines_to_ansi(lines)
    expected = (
        "\x1b[1m\x1b[38;5;180m■ 主代理\x1b[0m\x1b[K\n"
        "\x1b[38;5;118m✓ read_file\x1b[38;5;245m · 200 行\x1b[0m\x1b[K\n"
        "\x1b[1m\x1b[48;5;236m\x1b[38;5;231m▶ [a] 任务\x1b[0m\x1b[K\n"
        "提示行\x1b[0m\x1b[K\n"
    )
    assert out == expected
    assert "class:" not in out


def test_lines_to_ansi_truncates_and_ignores_unknown_style():
    lines = [[("class:fleet_run", f"行{i}")] for i in range(10)]
    out = lines_to_ansi(lines, max_rows=3)
    assert "行0" in out and "行2" in out and "行3" not in out
    out2 = lines_to_ansi([[("mystery_style", "x")]])
    assert out2 == "x\x1b[0m\x1b[K\n", "未知样式段忽略 (只留文本, 无 class: 字面量)"


# ── _stream_tail (主屏流水面板: 静音缓存 → 帧内尾部 N 行) ─────────

def test_stream_tail_empty():
    assert _stream_tail(b"") == []


def test_stream_tail_plain_lines():
    raw = b"line1\nline2\nline3\nline4"
    assert _stream_tail(raw) == ["line2", "line3", "line4"]
    assert _stream_tail(raw, max_rows=1) == ["line4"]


def test_stream_tail_cr_overwrite_keeps_last_segment():
    # spinner 帧式: \r 同行覆盖 — 每次覆盖只留最后一段 (ANSI 先剥)
    raw = b"\x1b[?25l\r\x1b[2m  a  1.0s\x1b[0m\r\x1b[2m  b  2.0s\x1b[0m\nnext\n"
    assert _stream_tail(raw) == ["  b  2.0s", "next"]


def test_stream_tail_strips_alt_screen_escapes():
    # 关层回放 ?1049h/l 等控制转义必须被剥掉, 不进面板
    raw = b"\x1b[?1049hAGENT-TICK-1\x1b[?1049l\nline\n"
    assert _stream_tail(raw) == ["AGENT-TICK-1", "line"]


def test_stream_tail_line_cap_and_skip_empty():
    long = "x" * 100
    raw = ("\n" + long).encode()
    out = _stream_tail(raw)
    assert out == ["x" * 72], "单行截断 72 列"
    assert _stream_tail(b"\n\n\n") == [], "全空行 → 空面板"


def test_stream_tail_scans_only_tail_bytes():
    # 只重扫尾部 4KB — 窗口之前的内容永不进面板 (首行 = 被 4KB 切开的残行, 截 72 列)
    raw = b"M" * 5000 + b"\nrecent\n"
    assert _stream_tail(raw) == ["M" * 72, "recent"]


def test_stream_tail_split_escape_head_trimmed():
    # 切片起点落在半个转义中间 (孤立 ESC, 不成完整 CSI) — 剥到首个换行, 面板不留残字
    raw = b"\x1b" + b"TAIL-LINE\nok\n"
    assert _stream_tail(raw) == ["ok"]
    # 头部是完整转义则不剥 (保持原有行, 转义由 sub 清掉)
    raw2 = b"\x1b[2K" + b"TAIL-LINE\nok\n"
    assert _stream_tail(raw2) == ["TAIL-LINE", "ok"]


# ── 重入 passive (澄清弹窗重跑 / 多层入口双包 不双重激活) ──────────

def test_reentry_guard_passive():
    """最外层 guard 已激活 → 内层 __aenter__ 直接 passive (零 cbreak/线程/订阅)。"""
    import cli.fleet_live as fl

    owner = fl.FleetLiveGuard()
    owner._active = True  # 模拟最外层已激活 (真 TTY 下由 __aenter__ 置位)
    fl._ACTIVE_GUARD = owner
    try:
        inner = fl.FleetLiveGuard()

        async def _run():
            async with inner:
                await asyncio.sleep(0)

        asyncio.run(_run())
        assert inner._active is False, "重入层不得激活 (防双重 cbreak/键读线程)"
        assert fl._ACTIVE_GUARD is owner, "重入不夺 owner"
    finally:
        fl._ACTIVE_GUARD = None
        owner._active = False


# ── _reader_loop (注入 select/read, 无真终端) ─────────────────────

def test_reader_loop_forwards_keys_and_stops():
    events = []
    stop = threading.Event()

    def on_key(k):
        events.append(k)
        if k == "q":
            stop.set()

    chunks = [b"\x1b[D", b"2", b"q"]

    class FakeSelect:
        """chunk 有存货就可读, 无存货超时。"""
        def select(self, r, w, x, timeout=None):
            return ([0], [], []) if chunks else ([], [], [])

    def fake_read(fd, n):
        read_calls.append((fd, n))
        return chunks.pop(0) if chunks else b""

    read_calls = []
    _reader_loop(None, stop, on_key, select_mod=FakeSelect(), read=fake_read)
    assert events == ["left", "2", "q"], "按键名按序转发 (线程不碰 bus, 只回调)"
    assert read_calls and read_calls[0][0] == 0, "读 fd 0"


def test_reader_loop_split_esc_sequence_uses_disambiguation():
    """ESC 与序列余字节跨 read 到达 — 60ms 消解窗口后照常解出键名。"""
    events = []
    stop = threading.Event()
    chunks = [b"\x1b", b"[D"]

    class SplitSelect:
        """前两次 select 可读 (主读 + 消解窗口), 其余超时。"""
        def __init__(self):
            self.n = 0

        def select(self, r, w, x, timeout=None):
            self.n += 1
            return ([0], [], []) if self.n <= 2 else ([], [], [])

    def on_key(k):
        events.append(k)
        if k == "left":
            stop.set()  # 解出后停止 (fake select 不真实阻塞, 防测试死循环)

    def fake_read(fd, n):
        return chunks.pop(0) if chunks else b""

    _reader_loop(None, stop, on_key, select_mod=SplitSelect(), read=fake_read)
    assert events == ["left"], f"分片序列应解出 left: {events}"
