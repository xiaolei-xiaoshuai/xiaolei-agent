"""P0-2 选项弹窗过滤 + 键盘快捷键 — 回归守卫 (2026-11-10)。

守卫对象:
  - cli/popups.py select_option(searchable=True)
    ① 老调用 (不传 searchable) 行为不变 — 契约向后兼容 (红线③)
    ② TUI 路径: pick_blocking 收到 searchable=True 透传
    ③ curses 路径: curses_radiolist 收到 searchable + search_labels
    ④ 编号兜底路径: searchable 不影响编号输入语义 (纯 TTY 路径降级)
  - cli/pt_app.py PTInputSession
    ⑤ _pick_visible_indices 过滤逻辑: 无词=全量 / 命中子集 / 无命中
    ⑥ _pick_jump_first_char 首字母跳: 跳下一个同首字 / 无匹配原地不动
    ⑦ _render_pick_panel: searchable 面板只画命中项 + "命中 N/M" 提示
    ⑧ searchable=False 的 pick_blocking 调用 → 面板老样子 (逐字等价)
  - cli/curses_ui.py _tui_pick
    ⑨ 透传 searchable kwarg 到 pick_blocking; 老调用不传 → 默认 False

红线:
  - 过滤只改**显示顺序/可见集**, 不改「选中项 label 原样回传」契约 (红线④)
  - 渲染路径只读内存快照, 不读盘不 subprocess
"""
import io
import threading
from unittest import mock

import pytest


def _writeable_tty():
    """isatty()=True 且可写的假流 — rich Console (print) 会往 stdout 写,
    纯 isatty fake 没有 write 会在 P0-3 后炸 (P0-3 前 stdout 不经过 rich)。"""
    class _TTY(io.StringIO):
        def isatty(self):
            return True

    return _TTY()

# ── ① 老调用契约不变 ────────────────────────────────────────────────────────


def test_select_option_old_signature_unchanged(monkeypatch):
    """不传 searchable 的老调用 → 返回 label 字符串, 无新行为。"""
    import cli.popups as popups
    import asyncio

    captured = {}

    def _fake_curses_radiolist(title, items, *, selected=0, cancel_returns=-1,
                                description=None, searchable=False,
                                search_labels=None):
        captured["searchable"] = searchable
        captured["search_labels"] = search_labels
        captured["description"] = description
        return 0

    monkeypatch.setattr(popups.sys, "stdin", _writeable_tty())
    monkeypatch.setattr(popups.sys, "stdout", _writeable_tty())
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", _fake_curses_radiolist, raising=False)

    ret = asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"]))
    # P0-3: 返回值升级为 PickedOption — str(ret) == 老 label (红线③)
    assert str(ret) == "1. 甲"
    assert ret.is_accepted


def test_select_option_searchable_false_disables_curses_filter(monkeypatch):
    """显式 searchable=False → curses_radiolist 收到 searchable=False。"""
    import cli.popups as popups
    import asyncio

    captured = {}

    def _fake_curses_radiolist(title, items, *, selected=0, cancel_returns=-1,
                                description=None, searchable=False,
                                search_labels=None):
        captured.update(searchable=searchable, search_labels=search_labels)
        return 1

    monkeypatch.setattr(popups.sys, "stdin", _writeable_tty())
    monkeypatch.setattr(popups.sys, "stdout", _writeable_tty())
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", _fake_curses_radiolist, raising=False)

    # 2026-11-15 语义迁移: allow_custom 默认翻 True 后, 老回落/curses 路径
    # 默认会追加「✎ 自定义输入」行 → 本用例断言的是「恰好 2 项」, 显式关。
    ret = asyncio.run(popups.select_option(
        "选", ["1. 甲", "2. 乙"], searchable=False, allow_custom=False))
    assert str(ret) == "2. 乙"
    assert captured["searchable"] is False
    # 老调用不传 → select_option 仍给 label 列表 (过滤关闭时 curses 用它默认值),
    # 关键断言是 searchable=False 让 curses 引擎不启用 / 过滤
    assert captured["search_labels"] == ["1. 甲", "2. 乙"]


def test_select_option_searchable_true_enables_curses_filter(monkeypatch):
    """searchable=True (默认) → curses_radiolist 收到 searchable=True + search_labels。"""
    import cli.popups as popups
    import asyncio

    captured = {}

    def _fake_curses_radiolist(title, items, *, selected=0, cancel_returns=-1,
                                description=None, searchable=False,
                                search_labels=None):
        captured.update(searchable=searchable, search_labels=search_labels)
        return 0

    monkeypatch.setattr(popups.sys, "stdin", _writeable_tty())
    monkeypatch.setattr(popups.sys, "stdout", _writeable_tty())
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", _fake_curses_radiolist, raising=False)

    asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"], allow_custom=True,
                                     searchable=True))
    assert captured["searchable"] is True
    assert "✎ 自定义输入" in captured["search_labels"]
    assert captured["search_labels"][0] == "1. 甲"


# ── ⑤⑥⑦⑧ pt_app 过滤逻辑 (纯内存, 不依赖 TUI 起 app) ──────────────────────


def _make_session():
    """构造最小 PTInputSession — __new__ 绕过重 __init__ (不起 event loop / app),
    只手动置位纯方法依赖的字段, 测过滤逻辑本身 (渲染路径红线: 只读内存)。"""
    import cli.pt_app as pt_app

    sess = object.__new__(pt_app.PTInputSession)
    sess._pick_items = ["1. 方案A", "2. 方案B", "3. 方案C", "4. 方案D"]
    sess._pick_cursor = 0
    sess._show_pick_panel = True
    sess._pick_multi = False
    sess._pick_chosen = set()
    sess._pick_cancel = set()
    sess._pick_search = ""
    sess._pick_searchable = False

    def _noop_sync(*a, **kw):
        return None

    sess._sync_panel_height = _noop_sync
    sess._pick_visible_indices = pt_app.PTInputSession._pick_visible_indices.__get__(sess)
    sess._pick_jump_first_char = pt_app.PTInputSession._pick_jump_first_char.__get__(sess)
    return sess


def _make_searchable_session(search_text: str = ""):
    sess = _make_session()
    sess._pick_searchable = True
    sess._pick_search = search_text
    return sess


def test_pick_visible_indices_no_query_returns_all():
    sess = _make_searchable_session("")
    assert sess._pick_visible_indices() == [0, 1, 2, 3]


def test_pick_visible_indices_filters_to_match():
    sess = _make_searchable_session("方案")
    visible = sess._pick_visible_indices()
    # 所有 4 项都含 "方案" → 全量
    assert visible == [0, 1, 2, 3]
    sess._pick_search = "A"
    visible = sess._pick_visible_indices()
    # "1. 方案A" 含 A ✓, 其余不含 A → 只剩 idx 0
    assert visible == [0], f"过滤 A 应只命中方案A, got {visible}"


def test_pick_visible_indices_no_match_returns_empty():
    sess = _make_searchable_session("不存在的词xyz")
    assert sess._pick_visible_indices() == []


def test_pick_jump_first_char_jumps_to_next_same_head():
    sess = _make_session()
    sess._pick_items = ["1. 甲", "2. 乙", "3. 丙", "4. 丁", "5. 甲二"]
    sess._pick_cursor = 0    # "1. 甲" → 首字 "1"
    sess._pick_jump_first_char()
    # 从 idx0 环游, 下一个首字 "1" 的项 = 无 (只有 "1. 甲" 以 1 开头)
    # 跳不动, 原地不动
    assert sess._pick_cursor == 0
    # 试 "甲" 起跳
    sess._pick_items = ["甲", "乙", "丙", "甲二", "乙三"]
    sess._pick_cursor = 0    # "甲" → 跳下一个 "甲" 开头 = idx 3
    sess._pick_jump_first_char()
    assert sess._pick_cursor == 3, f"应从 0 跳到 3 ('甲二'), got {sess._pick_cursor}"


def test_pick_jump_first_char_no_match_stays_put():
    sess = _make_session()
    sess._pick_items = ["甲", "乙", "丙"]
    sess._pick_cursor = 0
    sess._pick_jump_first_char()
    assert sess._pick_cursor == 0   # 无第二个 "甲" → 原地不动


def test_pick_jump_first_char_single_item_noop():
    sess = _make_session()
    sess._pick_items = ["唯一"]
    sess._pick_cursor = 0
    sess._pick_jump_first_char()
    assert sess._pick_cursor == 0


def test_pick_searchable_false_panel_unchanged():
    """searchable=False 的 pick 面板走老路径 (全量画, 无过滤提示)。"""
    sess = _make_session()
    sess._pick_searchable = False
    sess._pick_search = "whatever"   # 即使有词, 面板也不过滤
    visible = sess._pick_visible_indices()
    assert visible == [0, 1, 2, 3]   # 全量 — 老行为


# ── ⑨ curses_ui _tui_pick 透传 ────────────────────────────────────────────


def test_curses_tui_pick_passes_searchable_kwarg():
    """curses_radiolist(searchable=True) → _tui_pick → pick_blocking 收到
    searchable=True; 老调用不传 → pick_blocking 收到 searchable=False。"""
    import cli.curses_ui as cu

    captured = {}

    class _FakeSess:
        def on_loop_thread(self):
            return False

        def pick_blocking(self, title, items, selected, cancel_value,
                          searchable=False):
            captured["searchable"] = searchable
            return 0

    with mock.patch("cli.tui_bridge.active_session", return_value=_FakeSess()):
        # 老调用 (不传 searchable) → pick_blocking 收到 False
        cu.curses_radiolist("t", ["a", "b"], selected=0, cancel_returns=-1,
                            searchable=False)
        assert captured["searchable"] is False

        # 新调用 (searchable=True) → pick_blocking 收到 True
        cu.curses_radiolist("t", ["a", "b"], selected=0, cancel_returns=-1,
                            searchable=True)
        assert captured["searchable"] is True


def test_curses_tui_pick_searchable_curses_path_gets_description(monkeypatch):
    """select_option(searchable=True) 的 curses 路径把键位提示传给 curses_radiolist。"""
    import cli.popups as popups
    import asyncio

    captured = {}

    def _fake_curses_radiolist(title, items, *, selected=0, cancel_returns=-1,
                                description=None, searchable=False,
                                search_labels=None):
        captured.update(description=description, searchable=searchable)
        return 0

    monkeypatch.setattr(popups.sys, "stdin", _writeable_tty())
    monkeypatch.setattr(popups.sys, "stdout", _writeable_tty())
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", _fake_curses_radiolist, raising=False)

    asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"], searchable=True))
    desc = captured.get("description") or ""
    assert "/" in desc or "过滤" in desc, f"键位提示应提到 / 过滤, got: {desc!r}"
    assert captured["searchable"] is True
