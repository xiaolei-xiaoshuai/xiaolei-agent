"""回归守卫 — 选择面板「方块布局」+ 数字直选 (2026-11-12 用户拍板)。

用户现场: 权限弹窗要"弹到稍微偏下面的地方, 但是是一个独立的方块" —
位置不变 (面板槽本就在输入行上方, 上方日志区自动让位), 渲染升级为三段式:
  ① 问题区 (整宽折行, 行数上限 4, 超出截断 '…')
  ② 上下分隔线 ('─', 与底栏 chrome rule_line 同色 C_RULE)
  ③ 编号选项 `N. 标签  描述` (同页对齐, 整行超宽 ellipsize, 选中行底色)
  ④ 提示行 `↑↓ 移动 · 1-N 直选 · ENTER 选中 · ESC 取消` (替掉「选中值回给调用方」开发噪音)

范围 (用户拍板「所有选择弹窗, 统一」): 全部 select_option 驱动的选择弹窗
(权限 / 澄清 / /orchestrate 选 pattern / 自定义输入 …) 都走方块;
老调用方 (curses_ui._tui_pick 不传 descriptions / 多选勾选面板) 保持
老条状**逐字渲染** (红线③, 既有守卫断言不破)。

守卫口径:
  - 纯函数 (_disp_width / _wrap_disp / _ellipsize_disp / _term_width) 单测;
  - _open_pick(descriptions=) 状态: None=老条状, 非 None=方块; 多选忽略方块;
  - 老条状渲染逐字等价 (footer 行 / 2 空格选项行原样保留);
  - 方块渲染三段式 + 编号 + 描述 + 行数上限 + 超宽 ellipsize + footer 消失;
  - 面板高度公式: 方块 = 问题行数 + 选项数 + 4 (上限 18), 老式 = 选项数 + 3;
  - 数字直选: 方块单选按 1-9 跳第 N 项; 老式/多选按数字照旧进输入框;
  - pick_blocking/pick_async/pick_multi_blocking 的 descriptions= 透传;
  - popups.select_option TUI 分支把选项 description 传给面板; 老 fake 会话
    (pick_blocking 无 descriptions 参) 走 TypeError 回落, 不崩不丢参 (P0-3 教训)。
"""
import asyncio
import concurrent.futures
import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ── 假 CLI / 会话 harness (与 test_regress_tui_multiselect_pickers.py 同构) ──

class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None, "/model": None}
        COMMAND_HELP = {"/help": "show help", "/model": "switch model"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def _session(persistent: bool = True):
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli(), persistent=persistent)


def _drive(session, steps, timeout: float = 8.0):
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def _run():
        with create_pipe_input() as inp:
            session._app.input = inp
            session._app.output = DummyOutput()
            task = asyncio.create_task(session.run_persistent())
            await asyncio.sleep(0.1)
            try:
                await steps(inp)
            finally:
                session.close()
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    asyncio.run(asyncio.wait_for(_run(), timeout))


def _line_str(ln) -> str:
    """取行文本: prompt_toolkit HTML 对象 → .value (原始标签串); 普通 str 原样。"""
    if isinstance(ln, str):
        return ln
    v = getattr(ln, "value", None)
    return str(v) if v is not None else str(ln)


def _lines_text(lines) -> str:
    """把 _render_pick_panel 的行列表压成纯文本 (HTML 标签原样保留, 好断言)。"""
    return " ".join(
        " ".join(seg[1] if isinstance(seg, tuple) else str(seg)
                 for seg in ln) if isinstance(ln, (list, tuple)) else _line_str(ln)
        for ln in lines)


def _open_block(s, title, items, descs, selected=0):
    """不开 app 直接开方块面板 (渲染/状态测试用); fut 永不 resolve, 只渲染。"""
    s._open_pick(title, items, selected, concurrent.futures.Future(),
                 descriptions=descs)


def _open_legacy(s, title, items, selected=0):
    s._open_pick(title, items, selected, concurrent.futures.Future())


def _open_multi(s, title, items, descs=None):
    s._open_pick(title, items, 0, concurrent.futures.Future(),
                 multi=True, chosen=set(), cancel=set(),
                 descriptions=descs)


class _FakeTTY:
    """把真实流包一层, 只把 isatty 改 True (与 multiselect 守卫同构)。"""

    def __init__(self, real):
        self._real = real

    def isatty(self) -> bool:
        return True

    def __getattr__(self, name):
        return getattr(self._real, name)


# ── 1. 纯函数: CJK 显示宽度 / 折行 / 截断 ───────────────────────────────────


def test_disp_width_cjk_is_two_columns():
    from cli import pt_app as _pt
    assert _pt._disp_width("AB") == 2
    assert _pt._disp_width("选择") == 4
    assert _pt._disp_width("选A择B") == 6
    # 换行/制表符不参与宽度
    assert _pt._disp_width("a\nb\tc") == 3
    assert _pt._disp_width("") == 0


def test_wrap_disp_respects_width_and_hard_breaks():
    from cli import pt_app as _pt
    # 纯 ASCII: 10 个字符宽折行
    lines = _pt._wrap_disp("abcdefghij", 5)
    assert lines == ["abcde", "fghij"], f"按显示宽度折行: {lines!r}"
    # 全角字 = 2 列: "一二三四五" (10 列) 在 8 列下折成 "一二三四" / "五"
    lines = _pt._wrap_disp("一二三四五", 8)
    assert lines == ["一二三四", "五"], f"全角宽度口径要一致: {lines!r}"
    # 硬断行保留
    assert _pt._wrap_disp("第一行\n第二行", 10) == ["第一行", "第二行"]
    # 宽度下限 4 (防除零/退化)
    assert all(_pt._disp_width(l) <= 4 for l in _pt._wrap_disp("abcdabcd", 1))


def test_ellipsize_disp_truncates_with_ellipsis():
    from cli import pt_app as _pt
    # 放得下 → 原样
    assert _pt._ellipsize_disp("abc", 10) == "abc"
    # 超宽 → 截断 + '…' (全角口径: 宽 8 的串在 4 列下只剩 1 列 + 省略号)
    out = _pt._ellipsize_disp("一二三四", 4)
    assert out.endswith("…") and _pt._disp_width(out) <= 4, f"超宽必须 ellipsize: {out!r}"
    # 空串不炸
    assert _pt._ellipsize_disp("", 4) == ""


def test_term_width_deterministic_fallback():
    from cli import pt_app as _pt
    w = _pt._term_width()
    # 无 TTY / 测试环境: get_terminal_size 回落 COLUMNS 或 80, 下限 40
    assert 40 <= w <= 400, f"终端宽度必须落在合理区间: {w}"


# ── 2. 状态面: _open_pick(descriptions=) 开方块, None 走老条状 ────────────


def test_open_pick_descriptions_enables_block_state():
    s = _session(True)
    _open_block(s, "哪个模式", ["串行", "并行", "混合"], ["a", "b", "c"])
    assert s._pick_block is True
    assert s._pick_descs == ["a", "b", "c"]
    s2 = _session(True)
    _open_legacy(s2, "t", ["a", "b"])
    assert s2._pick_block is False and s2._pick_descs == []


def test_multi_pick_ignores_block_layout():
    """多选勾选面板没有描述行语义 → 传了 descriptions 也走老勾选条状。"""
    s = _session(True)
    _open_multi(s, "t", ["a", "b", "c"], descs=["x", "y", "z"])
    assert s._pick_block is True and s._pick_multi is True   # 状态记了…
    lines = _lines_text(s._render_pick_panel())
    assert "[✓]" in lines or "[ ]" in lines, "多选渲染必须还是勾选框条状"
    assert "1. a" not in lines, "多选面板不许渲染方块编号行"


# ── 3. 渲染: 老条状逐字等价 (红线③) vs 方块三段式 ──────────────────────────


def test_legacy_strip_render_is_byte_identical(monkeypatch):
    """不传 descriptions 的单选面板: 逐字与 2026-11-12 前完全一致。"""
    from cli import pt_app as _pt
    monkeypatch.setattr(_pt, "_term_width", lambda: 80)
    s = _session(True)
    _open_legacy(s, "选一个", ["甲", "乙", "丙"], selected=1)
    lines = s._render_pick_panel()
    text = _lines_text(lines)
    # 标题行 = 标题 + 提示 同一条 (老排版特征, 不许拆成两段)
    head = str(lines[0])
    assert "<panel_title>" in head and "<panel_hint>" in head, \
        f"老条状标题行必须一行带提示: {head!r}"
    # 2026-12-08 方案一: 提示说人话（↑↓选 / 数字直选 / ENTER 确认）
    assert "↑↓ 选" in text and "ENTER 确认" in text
    for item in ("甲", "乙", "丙"):
        assert f"  {item}" in text, f"老条状选项行必须 2 空格前缀: {text!r}"
    # 2026-12-08 方案一: 开发噪音尾行从老条状也删掉（历史曾要求保留, 已反转）
    assert "选中值回给调用方" not in text, "方案一: 条状排版也不许带开发噪音尾行"


def test_block_render_three_sections(monkeypatch):
    from cli import pt_app as _pt
    monkeypatch.setattr(_pt, "_term_width", lambda: 80)
    s = _session(True)
    _open_block(s, "哪个模式", ["串行", "并行", "混合"],
                ["按顺序跑", "同时跑", "a 完再 b"], selected=1)
    lines = s._render_pick_panel()
    text = _lines_text(lines)
    # ① 问题区: 短标题 = 1 行, 独立成行 (不再和提示挤一起)
    head = _line_str(lines[0])
    assert head.startswith("<panel_title>") and "哪个模式" in head
    assert "<panel_hint>" not in head, "方块排版标题行必须独占"
    # ② 上下分隔线
    rules = [i for i, ln in enumerate(lines) if "<panel_rule>" in _line_str(ln)]
    assert len(rules) == 2, f"必须上下各一条分隔线: {text!r}"
    assert _line_str(lines[rules[0]]).count("─") >= 70, "分隔线要整宽"
    # ③ 编号选项 + 描述 + 选中行底色
    assert " 1. 串行" in text and " 2. 并行" in text and " 3. 混合" in text, \
        f"选项必须带编号: {text!r}"
    assert "按顺序跑" in text and "同时跑" in text
    sel = [ln for ln in lines if "<cmd_selected>" in _line_str(ln)]
    assert len(sel) == 1 and "2. 并行" in _line_str(sel[0]), \
        f"选中行 (第 2 项) 必须整行高亮: {[_line_str(x) for x in lines]}"
    # ④ 提示行: 数字直选键位, 开发噪音尾行消失 (2026-12-08 方案一口径: 确认不选中)
    assert "1-3 直选" in text, f"提示行必须告知 1-N 直选: {text!r}"
    assert "↑↓ 选" in text and "ENTER 确认" in text
    assert "选中值回给调用方" not in text, "方块排版不许再带开发噪音尾行"
    assert "SPACE 勾选" not in text


def test_block_question_section_caps_at_four_lines(monkeypatch):
    from cli import pt_app as _pt
    monkeypatch.setattr(_pt, "_term_width", lambda: 80)
    s = _session(True)
    _open_block(s, "x" * 400, ["a"], ["d"])
    lines = s._render_pick_panel()
    titles = [_line_str(ln) for ln in lines if "<panel_title>" in _line_str(ln)]
    assert len(titles) == 4, f"问题区行数上限 4: 实际 {len(titles)}"
    assert "…" in titles[-1], f"超出上限必须截断加省略号: {titles[-1][-20:]!r}"


def test_block_row_wraps_when_desc_overflows(monkeypatch):
    """超长选项描述必须折行而非 ellipsize — 全字符可达，不用拉宽终端。"""
    from cli import pt_app as _pt
    monkeypatch.setattr(_pt, "_term_width", lambda: 80)
    s = _session(True)
    _open_block(s, "t", ["x"], ["d" * 200])
    lines = s._render_pick_panel()
    opt = [ln for ln in lines if " 1. x" in _line_str(ln)]
    assert len(opt) == 1, f"选项首行必须出现: {_lines_text(lines)!r}"
    # 2026-11-22: 折行取代截断 — 不再有 '…'，且 200 个 d 全部渲染出来。
    text = _lines_text(lines)
    assert "…" not in text, f"超宽行不应再 ellipsize: {text[-40:]!r}"
    assert text.count("d") >= 200, f"折行后全部字符必须可达: 实际 {text.count('d')} 个 d"


def test_block_no_descriptions_text_for_blank_entries(monkeypatch):
    """描述全空 (老调用只有 label) 也要方块: 编号保留, 不拼出描述空位尾巴。"""
    from cli import pt_app as _pt
    monkeypatch.setattr(_pt, "_term_width", lambda: 80)
    s = _session(True)
    _open_block(s, "t", ["a", "bb"], ["", ""])
    lines = s._render_pick_panel()
    for ln in lines:
        t = _line_str(ln).replace("<cmd_selected>", "").replace("</cmd_selected>", "")
        if "  1. a" in t:
            assert t.rstrip() == "  1. a", f"空描述行尾不许留空位: {t!r}"
        if "  2. bb" in t:
            assert t.rstrip() == "  2. bb", f"空描述行尾不许留空位: {t!r}"


# ── 4. 面板高度公式 ─────────────────────────────────────────────────────────


def test_panel_height_block_vs_legacy(monkeypatch):
    from cli import pt_app as _pt
    monkeypatch.setattr(_pt, "_term_width", lambda: 80)
    s = _session(True)
    _open_legacy(s, "t", ["a", "b", "c"])
    assert s._sync_panel_height() == 6, "老式: 选项数 + 3"
    s2 = _session(True)
    _open_block(s2, "短标题", ["a", "b", "c"], ["", "", ""])
    assert s2._sync_panel_height() == 8, "方块: 问题 1 行 + 选项 3 + 分隔线2 + 提示1"
    s3 = _session(True)
    _open_block(s3, "y" * 1000, ["a", "b"], ["", ""])
    assert s3._sync_panel_height() == 10, "方块: 问题上限 4 行 + 选项 2 + 4"
    s4 = _session(True)
    _open_block(s4, "t", [str(i) for i in range(20)], [""] * 20)
    assert s4._sync_panel_height() == 18, "方块高度上限 18 行"
    s5 = _session(True)
    _open_multi(s5, "t", ["a", "b", "c"], descs=["", "", ""])
    assert s5._sync_panel_height() == 6, "多选带 descs 也走老式高度公式"


# ── 5. 数字直选键位 ─────────────────────────────────────────────────────────


def test_pick_number_jump_state_guards():
    s = _session(True)
    # 老条状: 数字不进面板 (没绑), 方法直调也必须 no-op
    _open_legacy(s, "t", ["a", "b", "c"])
    s._pick_number_jump("2")
    assert s._pick_cursor == 0, "老条状面板按数字必须是 no-op (字符进输入框)"
    # 多选: 勾选走 SPACE, 数字无定义
    _open_multi(s, "t", ["a", "b", "c"], descs=["", "", ""])
    s._pick_number_jump("3")
    assert s._pick_cursor == 0, "多选面板数字直选必须 no-op"
    # 方块: 1-9 跳第 N 项, 越界 no-op
    _open_block(s, "t", ["a", "b", "c"], ["", "", ""])
    s._pick_number_jump("9")
    assert s._pick_cursor == 0, "越界数字必须 no-op (不许绕回/崩)"
    s._pick_number_jump("2")
    assert s._pick_cursor == 1, "按 2 → 光标第 2 项"
    s._pick_number_jump("3")
    assert s._pick_cursor == 2


def test_pick_panel_block_number_key_enter_real_keys():
    """真按键驱动: 方块面板按 3 → 光标跳到第 3 项 → ENTER 选中 2 (索引)。"""
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = asyncio.ensure_future(asyncio.to_thread(
            s.pick_blocking, "哪个模式?", ["串行", "并行", "混合"], 0, -1,
            descriptions=["按顺序跑", "同时跑", "a 完再 b"]))
        await asyncio.sleep(0.2)
        assert s._show_pick_panel is True and s._pick_block is True
        inp.send_text("3")                       # 数字直选 → 第 3 项
        await asyncio.sleep(0.15)
        assert s._pick_cursor == 2, "按 3 必须把光标跳到第 3 项"
        seen["lines"] = s._render_pick_panel()
        inp.send_text("\r")                      # ENTER 选中
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["result"] == 2, f"方块面板 3+ENTER 必须选中第 3 项, 实际 {seen['result']}"
    text = _lines_text(seen["lines"])
    assert " 3. 混合" in text and "1-3 直选" in text


def test_legacy_panel_digit_typing_goes_to_input_buffer():
    """对照: 老条状面板按数字 → 字符进输入框 (搜索词通道), 光标不动。

    P0-2 红线④: 打字只加速不改语义 — 老面板数字行为必须原样保留,
    方块布局不得把这条通道吃掉。
    """
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = asyncio.ensure_future(asyncio.to_thread(
            s.pick_blocking, "选一个", ["a", "b", "c"], 0, -1))
        await asyncio.sleep(0.2)
        inp.send_text("2")
        await asyncio.sleep(0.15)
        assert s._pick_block is False
        assert s._pick_cursor == 0, "老条状按 2 不许动光标 (那是输入框的字)"
        seen["typed"] = s._input_buffer.text
        inp.send_text("\r")
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["typed"] == "2", f"数字必须落进输入框, 实际 {seen['typed']!r}"
    assert seen["result"] == 0, "光标没动 → ENTER 选中第 1 项 (索引 0)"


def test_block_panel_esc_cancels():
    s = _session(True)
    seen = {}

    async def steps(inp):
        fut = asyncio.ensure_future(asyncio.to_thread(
            s.pick_blocking, "t", ["a", "b"], 0, -1, descriptions=["", ""]))
        await asyncio.sleep(0.2)
        inp.send_text("2")
        await asyncio.sleep(0.1)
        inp.send_text("\x1b")                    # ESC 取消 → cancel_value
        await asyncio.sleep(0.15)
        seen["result"] = await fut
        s.close()

    _drive(s, steps)
    assert seen["result"] == -1, "方块面板 ESC 必须取消 (回 -1)"


# ── 6. pick_* 透传 + popups.select_option 传描述 ───────────────────────────


def test_pick_methods_accept_descriptions_kwarg():
    import inspect
    from cli.pt_app import PTInputSession
    for name in ("pick_blocking", "pick_async", "pick_multi_blocking"):
        sig = inspect.signature(getattr(PTInputSession, name))
        assert "descriptions" in sig.parameters, f"{name} 必须收 descriptions="
        assert sig.parameters["descriptions"].default is None, \
            f"{name} 的 descriptions 默认必须 None (老调用零变化)"


class _DescPanelSession:
    """假会话: 记录 pick_blocking 的 descriptions 透传。"""

    def __init__(self, value=1):
        self.value = value
        self.calls = []

    def on_loop_thread(self) -> bool:
        return True   # 强制 maybe_offload 丢 worker 线程 (测试可观察)

    def pick_blocking(self, title, items, selected, cancel_value,
                      searchable=False, descriptions=None):
        self.calls.append({
            "title": title, "items": list(items),
            "searchable": searchable,
            "descs": [str(d) for d in descriptions] if descriptions is not None else None,
        })
        return self.value


class _LegacyPanelSession:
    """P0-3 前形状的假会话: pick_blocking 没有 descriptions 参 → TypeError。"""

    def __init__(self, value=1):
        self.value = value
        self.calls = []

    def on_loop_thread(self) -> bool:
        return True

    def pick_blocking(self, title, items, selected, cancel_value,
                      searchable=False):
        self.calls.append({"items": list(items), "searchable": searchable})
        return self.value


def _run_select_option(monkeypatch, sess, options, **kw):
    import cli.popups as popups
    from cli import tui_bridge
    monkeypatch.setattr(tui_bridge, "_session", sess)
    monkeypatch.setattr(popups.sys, "stdin", _FakeTTY(popups.sys.stdin))
    monkeypatch.setattr(popups.sys, "stdout", _FakeTTY(popups.sys.stdout))
    return asyncio.run(popups.select_option("选哪个", options, **kw))


def test_select_option_forwards_descriptions(monkeypatch):
    """select_option TUI 分支必须把选项 description 传给面板 (方块布局数据源)。

    2026-11-15 语义迁移: allow_custom 默认翻转 True (自动「其他」行),
    本用例断言的是 items 侧不加行 (老回落口径) → 显式 allow_custom=False。
    """
    import cli.popups as popups
    sess = _DescPanelSession(value=1)
    opts = [{"label": "甲", "description": "描述甲"},
            {"label": "乙", "description": "描述乙"}]
    picked = _run_select_option(monkeypatch, sess, opts, allow_custom=False)
    assert str(picked) == "乙", "P0-3 红线③: str(picked) == label"
    assert sess.calls and sess.calls[0]["descs"] == ["描述甲", "描述乙"], \
        f"descriptions 必须随 items 平行透传: {sess.calls}"
    assert sess.calls[0]["items"] == ["甲", "乙"]


def test_select_option_custom_entry_has_its_own_description(monkeypatch):
    import cli.popups as popups
    sess = _DescPanelSession(value=0)
    opts = [{"label": "甲", "description": "描述甲"}]
    picked = _run_select_option(monkeypatch, sess, opts, allow_custom=True)
    c = sess.calls[0]
    assert c["items"] == ["甲", "✎ 自定义输入"], "自定义项仍追加在末尾"
    assert len(c["descs"]) == 2 and c["descs"][0] == "描述甲", \
        f"descriptions 必须与 items 等长平行: {c['descs']!r}"
    assert c["descs"][1] and "输入" in c["descs"][1], \
        f"自定义项必须有自己的描述行: {c['descs'][1]!r}"
    assert str(picked) == "甲", "选第 1 项必须带回来 (P0-3 红线③)"


def test_select_option_legacy_session_falls_back_without_crash(monkeypatch):
    """老 fake 会话 (pick_blocking 无 descriptions 参) → TypeError 回落老调用。

    P0-3 教训: fake 缺 kwarg 时不能崩 (外层兜底吞异常 → 选中值全丢),
    也不能静默丢参 — 必须显式回落成老调用, 语义不变。
    """
    import cli.popups as popups
    sess = _LegacyPanelSession(value=1)
    opts = [{"label": "甲", "description": "描述甲"}, {"label": "乙"}]
    picked = _run_select_option(monkeypatch, sess, opts)
    assert str(picked) == "乙", "老 fake 回落路径也必须把选中值带回来"
    assert sess.calls and sess.calls[0]["searchable"] is True
    assert "descs" not in sess.calls[0], "回落路径不许带 descriptions 参"


if __name__ == "__main__":
    sys.exit(__import__("pytest").main([__file__, "-q"]))
