"""回归守卫: 持久化会话侧栏 / 左栏 (Phase 1 骨架, 2026-11-19 用户拍板「进行持久化骨架」).

方案: Hermes执行记录/2026-11-19-会话切换UX修复实施方案.md 第一阶段.
锁定规则:
  - 默认关 → 布局与老版逐字节等价 (纯 HSplit, 不占列不显形), 不破
    test_regress_switch_tui_picker (裸 /switch 仍走 curses picker) 与
    test_regress_btw_sidebar_* (btw 侧栏 _rebuild_layout 源码字面保留);
  - /switch panel → 左栏常驻 VSplit(会话侧栏 | 主列), 切换会话/点日志都不消失;
    /switch panel close 收起;
  - 窄终端 (<100 列) 开栏被拒 → 回落单列 / picker (open 返回 False);
  - 渲染路径 session_sidebar_lines 纯内存快照 (只读 handler 灌好的 _session_rows),
    不查库不读盘不跑子进程 (TUI 渲染红线);
  - 行 → sid 用渲染期快照 _session_click_sids (与 sids_for_range 同口径),
    点击行 → _submit_line("/switch <sid>") (命令层排队, 不碰渲染路径);
  - /switch panel 的 handler 入口: TUI 开栏, 非 TUI/窄终端回落 picker/文本列表.
"""
from pathlib import Path
from types import SimpleNamespace

_REPO = Path(__file__).resolve().parents[2]
_PTAPP = _REPO / "cli" / "pt_app.py"
_HANDLER = _REPO / "cli" / "handlers" / "session_handler.py"

import sys  # noqa: E402

sys.path.insert(0, str(_REPO))

from cli.pt_app import PTInputSession, _disp_width  # noqa: E402
from prompt_toolkit.formatted_text import fragment_list_to_text  # noqa: E402


class _FakeCli:
    """最小化 mock cli: 与 test_regress_btw_sidebar_fullbox 同款构造桩."""
    session_id = "sess_main"
    user_id = "default_user"

    def __init__(self):
        from cli.command_parser import CommandParser
        self.command_parser = CommandParser()


def _sess():
    return PTInputSession(_FakeCli(), persistent=True)


def _rows(n=3, active_idx=0):
    """handler 层灌入的形状: [{"sid","line","active"}] (overview 行文本简化版)."""
    rows = []
    for i in range(n):
        mark = "●" if i == active_idx else "○"
        rows.append({
            "sid": f"aaaa{i:02d}",
            "line": f"  {mark} aaaa{i:02d} [done] {i:>3} 轮/{i * 10:>4} 行  今天 18:{20 + i}  任务{i}",
            "active": i == active_idx,
        })
    return rows


def _data_texts(s, w, h):
    """内容行 (首尾框行之间) 纯文本."""
    lines = s.session_sidebar_lines(w, h)
    return [fragment_list_to_text(r) for r in lines[1:-1]]


def _kids(root):
    """HSplit/VSplit 子窗格 (pt 3.0 新容器 API: .children; 老版 .windows)."""
    for attr in ("children", "windows"):
        kids = getattr(root, attr, None)
        if kids is not None:
            return list(kids)
    return [root]


class TestLayoutSkeleton:
    def test_default_off_pure_hsplit(self):
        """初始 _show_session_sidebar=False → 根容器就是左主列, 不占列不显形."""
        src = _PTAPP.read_text(encoding="utf-8")
        assert "self._show_session_sidebar = False" in src
        s = _sess()
        assert s.session_sidebar_visible() is False
        assert s._layout.container is s._left_split, "侧栏关时根容器必须是左主列 (逐字节等价)"

    def test_rebuild_layout_keeps_btw_literals(self):
        """btw 侧栏既有守卫的字面断言不许丢 (test_regress_btw_sidebar_toggle)."""
        src = _PTAPP.read_text(encoding="utf-8")
        assert "VSplit([self._left_split, self._btw_window])" in src
        assert "Layout(self._left_split)" in src

    def test_open_columns_session_window_left(self):
        """开栏 → 会话侧栏被排进根容器 (VSplit), 关栏 → 退回纯左主列."""
        s = _sess()
        assert s.open_session_sidebar(_rows(3), "aaaa00", term_w=180) is True
        root = s._layout.container
        assert s._session_window in _kids(root), "开栏后侧栏窗口必须在布局里"
        assert s.session_sidebar_visible() is True
        assert s.toggle_session_sidebar(term_w=180) is False
        assert s._layout.container is s._left_split, "关栏必须退回纯 HSplit"

    def test_both_sidebars_open_three_columns(self):
        """会话左栏 + btw 右栏同开 → 三列共存, 互不挤掉."""
        s = _sess()
        s.open_session_sidebar(_rows(2), "aaaa00", term_w=180)
        s.toggle_btw_sidebar("问题?")
        root = s._layout.container
        kids = _kids(root)
        assert s._session_window in kids and s._btw_window in kids
        assert s._left_split in kids

    def test_narrow_terminal_refuses_open(self):
        """<100 列开栏被拒 (单列回落), 关不受影响."""
        s = _sess()
        assert s.open_session_sidebar(_rows(3), "aaaa00", term_w=80) is False
        assert s.session_sidebar_visible() is False
        assert s.toggle_session_sidebar(term_w=80) is False
        assert s.open_session_sidebar(_rows(3), "aaaa00", term_w=180) is True
        s.toggle_session_sidebar(term_w=80)   # 关永远放行
        assert s.session_sidebar_visible() is False


class TestRenderGeometry:
    def test_row_count_equals_allocated_height(self):
        """整高: 行数恒 = height (不足空白填充, 超量头锚定+标记), 不撕裂布局."""
        s = _sess()
        s.open_session_sidebar(_rows(5), "aaaa00", term_w=180)
        for h in (4, 12, 50):
            assert len(s.session_sidebar_lines(48, h)) == h, f"height={h} 行数应恰为 {h}"

    def test_every_row_width_equals_allocated(self):
        """每行显示宽度恰 = 分配宽度: 右边界不溢出不留洞."""
        s = _sess()
        s.open_session_sidebar(_rows(4), "aaaa01", term_w=180)
        for w in (28, 48, 72):
            for r in s.session_sidebar_lines(w, 10):
                assert sum(_disp_width(t) for _, t in r) == w, f"宽 {w} 时有行不贴边"

    def test_frame_corners(self):
        """框四角齐全: 首行 ◇ 会话, 末行 点击行切换/收起提示, 中间行全带 │."""
        s = _sess()
        s.open_session_sidebar(_rows(2), "aaaa00", term_w=180)
        lines = s.session_sidebar_lines(48, 10)
        top, bottom = fragment_list_to_text(lines[0]), fragment_list_to_text(lines[-1])
        assert top.startswith("╭─ ") and "◇ 会话" in top and top.endswith("╮")
        assert bottom.startswith("╰─ ") and "switch panel" in bottom and bottom.endswith("╯")
        for t in _data_texts(s, 48, 10):
            assert t.startswith("│") and t.endswith("│")

    def test_rows_are_formatted_tuples(self):
        """FormattedText 红线: 裸字符串会让 fragment_list_to_text 抛 IndexError 进崩溃屏."""
        s = _sess()
        s.open_session_sidebar(_rows(2), "aaaa00", term_w=180)
        for r in s.session_sidebar_lines(48, 8):
            assert isinstance(r, list) and r
            for frag in r:
                assert len(frag) == 2 and isinstance(frag[0], str) and isinstance(frag[1], str)
            fragment_list_to_text(r)

    def test_rows_head_anchored_with_marker(self):
        """会话列表头锚定 (最新在上): 超内框保留前 N 条 + 「↓ N 条以下」标记行."""
        s = _sess()
        s.open_session_sidebar(_rows(6), "aaaa00", term_w=180)
        texts = _data_texts(s, 48, 4)          # 内框 2 行
        assert "aaaa00" in texts[0], "第一条 (最新) 必须留得住"
        assert "以下" in texts[-1], "溢出必须有「N 条以下」标记行"
        assert not any("aaaa03" in t for t in texts), "超出的条目让位给标记行"

    def test_empty_state_placeholder(self):
        s = _sess()
        s.open_session_sidebar([], "", term_w=180)
        assert any("(无会话)" in t for t in _data_texts(s, 48, 8))

    def test_active_row_accent_style(self):
        """当前会话行用 accent 色, 其余常规色 — 一眼定位."""
        from cli.tui_chrome import C_ASK, C_VALUE
        s = _sess()
        s.open_session_sidebar(_rows(3, active_idx=0), "aaaa00", term_w=180)
        lines = s.session_sidebar_lines(48, 12)
        styles = {}
        for i, r in enumerate(lines[1:-1]):
            text = fragment_list_to_text(r)
            for frag in r:
                if "aaaa" in frag[1]:
                    styles[i] = frag[0]
                    break
        active = [i for i, t in zip(styles, _data_texts(s, 48, 12)) if "aaaa00" in t]
        assert active and styles[active[0]] == C_ASK, "当前会话行必须是 accent 色"
        others = [i for i, t in zip(styles, _data_texts(s, 48, 12))
                  if "aaaa01" in t]
        assert others and styles[others[0]] == C_VALUE

    def test_render_is_memory_only(self):
        """渲染红线: session_sidebar_lines 只读 _session_rows, 不查库不读盘不跑子进程."""
        src = _PTAPP.read_text(encoding="utf-8")
        m = src[src.index("def session_sidebar_lines"):]
        m = m[:m.index("\n    def ", 10)]
        assert "open(" not in m and "subprocess" not in m
        assert "session_overview" not in m, "渲染期不许查库 (数据由 handler 灌)"

    def test_click_snapshot_aligned_to_rows(self):
        """渲染期快照 _session_click_sids 与数据行 1:1 (标记行 sid=\"\"), 顺序=灌入序."""
        s = _sess()
        s.open_session_sidebar(_rows(3), "aaaa00", term_w=180)
        s.session_sidebar_lines(48, 12)
        assert s._session_click_sids == ["aaaa00", "aaaa01", "aaaa02"]
        s.open_session_sidebar(_rows(6), "aaaa00", term_w=180)
        s.session_sidebar_lines(48, 4)          # 内框 2 行: 1 条 + 标记
        assert s._session_click_sids == ["aaaa00", ""]
        # 关闭侧栏后清快照, 旧行号不许映射到旧 sid
        s.toggle_session_sidebar(term_w=180)
        assert s._session_click_sids == []


class TestMouseClick:
    def _wired(self, rows=3):
        s = _sess()
        s.open_session_sidebar(_rows(rows), "aaaa00", term_w=180)
        s.session_sidebar_lines(48, 12)          # 生成行快照
        s._wire_session_sidebar_mouse()
        return s

    def _click(self, s, y, kind):
        from prompt_toolkit.mouse_events import MouseEventType  # noqa: F401  (kind 是其实例)
        return s._session_window.content.mouse_handler(
            SimpleNamespace(event_type=kind, position=SimpleNamespace(x=0, y=y)))

    def test_click_submits_switch_for_that_row(self):
        """点第 k 数据行 → 排 /switch <该行sid> (命令层, 不阻塞渲染)."""
        from prompt_toolkit.mouse_events import MouseEventType
        s = self._wired()
        submitted = []
        s._submit_line = lambda t: submitted.append(t)
        self._click(s, y=2, kind=MouseEventType.MOUSE_UP)   # y=1 是第 1 条 → aaaa01
        assert submitted == ["/switch aaaa01"]

    def test_click_on_blank_or_marker_row_noop(self):
        s = self._wired(rows=2)
        submitted = []
        s._submit_line = lambda t: submitted.append(t)
        from prompt_toolkit.mouse_events import MouseEventType
        self._click(s, y=10, kind=MouseEventType.MOUSE_UP)  # 空白填充行
        assert submitted == []

    def test_click_before_first_render_safe(self):
        """没渲染过 → 快照空, 点击 no-op 不炸."""
        s = _sess()
        s.open_session_sidebar(_rows(2), "aaaa00", term_w=180)
        s._wire_session_sidebar_mouse()
        submitted = []
        s._submit_line = lambda t: submitted.append(t)
        from prompt_toolkit.mouse_events import MouseEventType
        s._session_window.content.mouse_handler(
            SimpleNamespace(event_type=MouseEventType.MOUSE_UP,
                           position=SimpleNamespace(x=0, y=1)))
        assert submitted == []

    def test_wheel_falls_through_to_base(self):
        """滚轮事件交给通用 wrapper (滚日志), 不炸."""
        s = self._wired()
        from prompt_toolkit.mouse_events import MouseEventType
        s._session_window.content.mouse_handler(
            SimpleNamespace(event_type=MouseEventType.SCROLL_DOWN,
                           modifiers=frozenset(),
                           position=SimpleNamespace(x=0, y=1)))
        # 走到 base 即成功 (base 里 _scroll_log + _invalidate, 无异常)

    def test_wiring_idempotent(self):
        """重复 wire 不许双重包 handler (滚轮会被处理两次)."""
        s = self._wired()
        h1 = s._session_window.content.mouse_handler
        s._wire_session_sidebar_mouse()
        assert s._session_window.content.mouse_handler is h1


class TestHandlerWiring:
    def test_panel_verb_dispatched(self):
        """`/switch panel` (含 `--panel` / `sidebar` 别名) 走新分支.

        迁移注明 (2026-11-19 Phase 3): 动词组扩了 `cc` (CC 式 6-tab 面板,
        同一次 verb 分发里分流到 _switch_cc_panel_enter) — 原两动词字面断言
        迁到三字面, panel/sidebar 行为口径不变。
        """
        src = _HANDLER.read_text(encoding="utf-8")
        assert 'verb in ("panel", "sidebar", "cc")' in src
        assert "def _switch_panel_enter" in src
        assert "open_session_sidebar" in src

    def test_panel_enter_covers_tui_and_fallback(self):
        m = _HANDLER.read_text(encoding="utf-8")
        m = m[m.index("def _switch_panel_enter"):]
        m = m[:m.index("\n    def ", 10)]
        assert "active_session" in m, "TUI 侧走 tui_bridge.active_session()"
        assert "_pick_session" in m, "非 TUI/窄终端必须回落 picker (不破裸 /switch 口径)"
        assert "close" in m, "支持 /switch panel close 收起"

    def test_bare_switch_picker_guard_intact(self):
        """裸 /switch 仍走 curses picker (test_regress_switch_tui_picker 锁定面未动)."""
        src = _HANDLER.read_text(encoding="utf-8")
        assert "_pick_session" in src
        assert "curses_radiolist" in src


class TestRoleColorRendering:
    """侧栏行按 role 上色: user=cyan / assistant=green / tool=yellow;
    当前行强制 C_ASK; 无 role 回退 C_VALUE (向后兼容)."""

    def _style_for(self, s, target_text: str):
        """在数据行里找包含 target_text 的 fragment 的 style."""
        lines = s.session_sidebar_lines(48, 8)
        for r in lines[1:-1]:
            for frag in r:
                if target_text in frag[1]:
                    return frag[0]
        return None

    def test_user_role_cyan(self):
        """user 角色非当前行用 cyan."""
        s = _sess()
        s.open_session_sidebar([
            {"sid": "aaaa00", "line": "● aaaa00 你│ 写个快排", "active": False, "role": "user"},
        ], "", term_w=180)
        assert self._style_for(s, "你") == "fg:#06b6d4"

    def test_assistant_role_green(self):
        """assistant 角色非当前行用 green."""
        s = _sess()
        s.open_session_sidebar([
            {"sid": "aaaa00", "line": "○ aaaa00 助手│ 已交付 qsort.py", "active": False, "role": "assistant"},
        ], "", term_w=180)
        assert self._style_for(s, "助手") == "fg:#22c55e"

    def test_tool_role_yellow(self):
        """tool 角色非当前行用 yellow."""
        s = _sess()
        s.open_session_sidebar([
            {"sid": "aaaa00", "line": "○ aaaa00 ⚙│ write_file → /tmp/qsort.py", "active": False, "role": "tool"},
        ], "", term_w=180)
        assert self._style_for(s, "⚙") == "fg:#eab308"

    def test_active_row_always_ask_even_with_role(self):
        """当前行无论 role 都用 C_ASK accent."""
        from cli.tui_chrome import C_ASK
        s = _sess()
        s.open_session_sidebar([
            {"sid": "aaaa00", "line": "● aaaa00 你│ 写个快排", "active": True, "role": "user"},
        ], "aaaa00", term_w=180)
        assert self._style_for(s, "你") == C_ASK

    def test_active_row_by_sid_matches_active_sid(self):
        """row.sid == _session_active_sid 也视为当前, 用 C_ASK."""
        from cli.tui_chrome import C_ASK
        s = _sess()
        s.open_session_sidebar([
            {"sid": "aaaa00", "line": "○ aaaa00 助手│ hi", "active": False, "role": "assistant"},
        ], "aaaa00", term_w=180)
        assert self._style_for(s, "助手") == C_ASK

    def test_no_role_fallback_c_value(self):
        """无 role 字段回退 C_VALUE (向后兼容旧行格式)."""
        from cli.tui_chrome import C_VALUE
        s = _sess()
        s.open_session_sidebar([
            {"sid": "aaaa00", "line": "○ aaaa00 任务标题", "active": False},
        ], "", term_w=180)
        assert self._style_for(s, "aaaa00") == C_VALUE

    def test_click_sid_still_mapped_with_role_rows(self):
        """role 行不影响 _session_click_sids 行→sid 映射."""
        s = _sess()
        s.open_session_sidebar([
            {"sid": "aaaa00", "line": "● aaaa00 你│ 写个快排", "active": False, "role": "user"},
            {"sid": "aaaa01", "line": "○ aaaa01 助手│ 已交付", "active": False, "role": "assistant"},
        ], "", term_w=180)
        s.session_sidebar_lines(48, 8)
        assert s._session_click_sids == ["aaaa00", "aaaa01"]
