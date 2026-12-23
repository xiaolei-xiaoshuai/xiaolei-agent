"""回归守卫: /btw 侧栏整高带框面板 + CJK 显示宽度换行 (2026-11-18 用户现场).

用户投诉原话: 「它占那么一小块, 它显示的字又不全」— 两个独立的显示缺陷:
  ① 旧侧栏无边框且内容贴顶: 窗口虽 height=Dimension(weight=1) 撑满, 画面只看见
     顶部几行内容, 看着像「一小块」→ 用户以为高度修复没生效;
  ② 旧实现按 width-4 硬截断每行: 长 Q / 长答案尾部直接丢字, 中文切半.

修法定案 (本守卫锁定):
  - btw_sidebar_lines(width, height) 画**整高带框面板**:
    首行 ╭─ ◇ btw 插话 ─…╮, 内容行 │ … │, 末行 ╰─ 再敲 /btw 收起 ─…╯;
    行数恒 = height (不足空白填充), 每行显示宽度恒 = 分配宽度.
  - 内容走 _wrap_disp 显示宽度换行 (全角字任意位可断), 不截断;
    换行后超出内框 → 尾锚定 + 「↑ N 行未显示」标记 (最新内容最重要).
  - LinesControl 把布局分配高度传给 render(width, height);
    1 参旧调用 (状态栏 / 分隔线) 自动降级, 不炸.
"""
from pathlib import Path
import sys

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from cli.pt_app import PTInputSession, _disp_width  # noqa: E402
from cli.tui_bridge import LinesControl  # noqa: E402
from prompt_toolkit.formatted_text import fragment_list_to_text  # noqa: E402


class _FakeCli:
    """最小化 mock cli: 与 test_regress_btw_live_scenario 同款的 PTInputSession 构造桩."""
    session_id = "fullbox_sid"
    user_id = "default_user"

    def __init__(self):
        from cli.command_parser import CommandParser
        self.command_parser = CommandParser()


def _sess():
    return PTInputSession(_FakeCli(), persistent=True)


def _content_texts(sess, w, h):
    """取内容行 (首尾框行之间) 每行中间段的纯文本 (含右填充)."""
    lines = sess.btw_sidebar_lines(w, h)
    return [fragment_list_to_text([r[1]]) for r in lines[1:-1]]


class TestFullHeightGeometry:
    def test_row_count_equals_allocated_height(self):
        """整高: 行数恒 = height (不足空白填充, 超量尾锚定), 不撕裂布局."""
        s = _sess()
        s.toggle_btw_sidebar("你好")
        for h in (4, 12, 50):
            assert len(s.btw_sidebar_lines(36, h)) == h, f"height={h} 行数应恰为 {h}"

    def test_frame_top_title_tail_bottom(self):
        """框四角齐全: 首行带标题, 末行带「再敲 /btw 收起」尾注, 中间行全带 │."""
        s = _sess()
        s.toggle_btw_sidebar("你好")
        lines = s.btw_sidebar_lines(36, 10)
        top, bottom = fragment_list_to_text(lines[0]), fragment_list_to_text(lines[-1])
        assert top.startswith("╭─ ") and "◇ btw 插话" in top and top.endswith("╮")
        assert bottom.startswith("╰─ ") and "再敲 /btw 收起" in bottom and bottom.endswith("╯")
        for r in lines[1:-1]:
            t = fragment_list_to_text(r)
            assert t.startswith("│") and t.endswith("│"), f"内容行缺边框: {t!r}"

    def test_every_row_width_equals_allocated(self):
        """每行显示宽度恰 = 分配宽度: 右边界不溢出不留洞."""
        s = _sess()
        s.toggle_btw_sidebar("你在完成什么任务?")
        s.set_btw_answer("你在完成什么任务?", "答案行内容比较长用来验证中文换行逻辑是否正确工作不截断任何一个全角字。" * 2)
        for w in (24, 36, 60):
            for r in s.btw_sidebar_lines(w, 14):
                assert sum(_disp_width(t) for _, t in r) == w, f"宽 {w} 时有行不贴边"

    def test_rows_are_formatted_tuples_not_bare_strings(self):
        """FormattedText 红线: 每行是 (style, text) 元组列表, 裸字符串会让
        fragment_list_to_text 抛 IndexError 进崩溃屏死循环."""
        s = _sess()
        s.toggle_btw_sidebar("你好")
        for r in s.btw_sidebar_lines(30, 8):
            assert isinstance(r, list) and r, "行必须是列表"
            for frag in r:
                assert len(frag) == 2 and isinstance(frag[0], str) and isinstance(frag[1], str)
        # fragment_list_to_text 全程不炸
        for r in s.btw_sidebar_lines(30, 8):
            fragment_list_to_text(r)


class TestCjkLosslessWrap:
    def test_long_cjk_answer_no_truncation(self):
        """② 根因守卫: 长中文答案经显示宽度换行后一字不丢 (旧实现尾部直接截半)."""
        s = _sess()
        q = "你在完成什么任务?"
        a = "第一行答案内容比较长用来验证中文换行逻辑是否正确工作不截断任何一个全角字。"
        s.toggle_btw_sidebar(q)
        s.set_btw_answer(q, a)
        joined = "".join(_content_texts(s, 36, 30))
        assert a in joined, "长答案换行后必须完整可见, 不允许截断丢字"
        # 问题同样不丢
        assert f"Q: {q}" in joined

    def test_multi_line_answer_newlines_preserved(self):
        """答案自带 \\n 是硬换行: 逐行成独立内容行, 不粘连."""
        s = _sess()
        q = "短?"
        s.toggle_btw_sidebar(q)
        s.set_btw_answer(q, "甲行\n乙行")
        lines = s.btw_sidebar_lines(36, 10)
        texts = [fragment_list_to_text([r[1]]) for r in lines[1:-1]]
        assert any("甲行" in t for t in texts)
        assert any("乙行" in t for t in texts)
        assert not any("甲行乙行" in t for t in texts), "硬换行不许被粘成一行"

    def test_overflow_tail_anchor_with_marker(self):
        """内容超内框 → 尾锚定 + 「↑ N 行未显示」: 最新内容留得住, 总行数不变."""
        s = _sess()
        q, a = "短问题?", "答案" * 60
        s.toggle_btw_sidebar(q)
        s.set_btw_answer(q, a)
        w, h = 24, 12
        lines = s.btw_sidebar_lines(w, h)
        assert len(lines) == h
        texts = [fragment_list_to_text([r[1]]) for r in lines[1:-1]]
        assert texts[0].startswith("↑ ") and "行未显示" in texts[0], "溢出必须有标记行"
        # 尾锚定: 最后一个源片段仍可见
        assert "答案" in texts[-1]


class TestStates:
    def test_waiting_placeholder(self):
        """有 Q 无答案 → 「(等待回答…)」占位."""
        s = _sess()
        s.toggle_btw_sidebar("问题?")
        assert any("(等待回答" in t for t in _content_texts(s, 36, 10))

    def test_empty_state_placeholder(self):
        """无 Q 无答案 → 「(空)」占位."""
        s = _sess()
        s.toggle_btw_sidebar("")  # 收起
        s._show_btw_sidebar = True  # 直接看渲染 (状态与渲染解耦)
        s._btw_q = ""
        s._btw_a = ""
        s._btw_input = ""
        assert any("(空)" in t for t in _content_texts(s, 36, 10))

    def test_input_stash_suppressed_when_same_as_q(self):
        """/btw <问题> 后 _btw_input == _btw_q: 不另开一行重复显示."""
        s = _sess()
        s.toggle_btw_sidebar("问题X?")
        assert s._btw_input == s._btw_q
        assert not any(t.startswith("✎") for t in _content_texts(s, 36, 10))

    def test_input_stash_shown_when_different(self):
        """输入暂存与 Q 不同 → 「✎」行另显."""
        s = _sess()
        s.toggle_btw_sidebar("问题X?")
        s._btw_input = "追问Y?"
        assert any(t.startswith("✎") for t in _content_texts(s, 36, 10))


class TestLinesControlHeight:
    def test_two_arg_render_receives_height(self):
        """2 参 render 拿到 (width, height), 能画满整高框."""
        got = {}

        def render(w, h):
            got["w"], got["h"] = w, h
            return [[("", "x" * w)] for _ in range(h)]

        c = LinesControl(render)
        content = c.create_content(width=15, height=7)
        assert got == {"w": 15, "h": 7}
        assert content.line_count == 7
        assert fragment_list_to_text(content.get_line(3)) == "x" * 15
        assert content.get_line(9) == []

    def test_one_arg_legacy_render_degrades(self):
        """1 参旧调用 (状态栏 / 分隔线 lambda) 不炸, 高度仍按分配值封顶行数."""
        c = LinesControl(lambda w: [[("", "─" * w)]])
        content = c.create_content(width=5, height=8)
        assert content.line_count == 8, "line_count 取 max(0, height)"
        assert fragment_list_to_text(content.get_line(0)) == "─" * 5
        assert content.get_line(1) == []  # 只有 1 行内容, 越界给空行

    def test_render_exception_degrades_to_empty(self):
        """render 抛异常不得把整屏打死: 降级空内容."""
        def boom(w, h):
            raise RuntimeError("boom")

        content = LinesControl(boom).create_content(width=5, height=3)
        assert content.get_line(0) == []
