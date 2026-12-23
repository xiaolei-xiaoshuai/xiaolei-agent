"""回归守卫 — /plugin 面板「一次都没弹出来」(2026-11-08 用户现场, 任何终端都一样)。

用户原话:「输入 /plugin 就没有弹出一遍吧?」——换终端无效, 说明**不在终端层**。
真 `cli.py` + pty 复跑 (44×110) 抓到两个根因:

① **渲染崩溃(致命)**: provider 行契约允许裸 `(style, text)` 二元组
   (见 `cli/plugin_panel_view.py` 模块 docstring 与 `_subtitle()`),
   但会话侧 `pt_app._panel_formatted_text()` 把行直接喂给 prompt_toolkit 的
   `to_formatted_text()` —— 它只认 str / **这类 tuple 的 list** / HTML / ANSI,
   不认裸 tuple, 于是抛:

       ValueError: No formatted text. Expecting a unicode object, HTML, ANSI
       or a FormattedText instance. Got ('class:cc_sub', '7 mod active · …')

   异常发生在 `App.renderer.render()` 里 → 抛进事件循环 → prompt_toolkit 走
   `_handle_exception` → 屏幕上只剩

       WARNING: your terminal doesn't support cursor position requests (CPR).
       Press ENTER to continue...

   TUI 死在这里, 面板一次都渲染不出来。(顺带澄清: 那句 "Press ENTER to
   continue..." 是 prompt_toolkit 的 `_do_wait_for_enter`, 不是终端宿主打的。)

② **一次回车不执行**: 敲 `/plugin` 时首个 `/` 已把命令面板打开, 回车走
   `_panel_select()` 的旧语义「只回填」→ 输入行变成 `/plugin ` 光标停后面,
   命令**没提交**。用户按一次回车看到的是"完全没反应", 得再按第二次。

守卫点:
  1. 裸 (style, text) 行经 `_panel_formatted_text()` 必须正常拍平 (崩溃回归)
  2. str / 裸 tuple / list-of-tuple 混合行都正常, 行间以 "\\n" 分隔
  3. 真 provider `render()` 的**每一行**都能被会话侧渲染 (端到端形状)
  4. 命令已敲全 (typed == 选中命令) → 回车**直接执行** (入队 + 清输入行)
  5. 命令带参数 (含空格) → 同样直接执行
  6. 半截命令 (typed 是前缀) → 仍回填 `cmd + " "`, 不入队 (语义未退化)
  7. 光标越界/无候选 + 带参数 → 不吞命令, 仍执行

注意: 本文件是**单元层**守卫; 真 Application 的整屏断言在
`tests/manual/` 的 pty 脚本里跑 (pytest 收不到)。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cli.plugin_panel_view import CCStylePluginPanel  # noqa: E402


# ── helpers ────────────────────────────────────────────────────────────────

class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None, "/plugin": None, "/model": None, "/run": None}
        COMMAND_HELP = {"/help": "show help", "/plugin": "plugin manager",
                        "/model": "switch model", "/run": "run workflow"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def _session():
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli(), persistent=True)


def _mk_st(**over):
    st = {
        "entries": [("alpha", "1.0", "A 插件"), ("beta", "2.0", "B 插件")],
        "enabled": {"alpha"},
        "caps": {"alpha": ["工具×1"], "beta": ["MCP×1"]},
        "errors": {"gamma": "RuntimeError: boom"},
        "stats": {"total": 3, "bundled": 2, "user": 1, "tools": 4,
                  "mcp_servers": 2, "skill_providers": 1,
                  "llm_profiles": ["deepseek-native"], "enabled": ["alpha"]},
        "discover": [
            {"name": "brave-search", "category": "搜索", "official": True,
             "description": "Brave 搜索引擎 MCP", "package": "x-mcp",
             "command": "npx", "args": ["-y", "x-mcp"],
             "env": {"BRAVE_API_KEY": None}},
            {"name": "sqlite", "category": "数据", "official": False,
             "description": "SQLite 查询", "package": "s-mcp",
             "command": "npx", "args": ["-y", "s-mcp"], "env": {"TOKEN": "v"}},
        ],
        "sources": ["bundled plugins/ (仓库) — 2: alpha, beta"],
    }
    st.update(over)
    return st


def _plain(fragments):
    """把 `_panel_formatted_text` 的 FormattedText 拍成纯文本。"""
    return "".join(t for _s, t in fragments)


def _queued(s) -> str:
    """取排队的命令行 (无则空串)。"""
    if s._line_queue is None or s._line_queue.empty():
        return ""
    return s._line_queue.get_nowait()


def _with_panel(s, lines):
    s._show_custom_panel = True
    s._custom_lines = list(lines)
    return s


# ── 1. 裸 (style, text) 行不再打死渲染 (现场根因) ─────────────────────────

class TestBareTupleLineRenders:
    def test_bare_style_text_tuple_is_accepted(self):
        """这一步就是现场崩溃点: 旧实现直接 to_formatted_text(裸 tuple) → ValueError。"""
        s = _with_panel(_session(), [("class:cc_sub", "7 mod active · agnes +4")])
        frags = s._panel_formatted_text()          # 不许抛
        assert "7 mod active · agnes +4" in _plain(frags)

    def test_style_is_preserved(self):
        s = _with_panel(_session(), [("class:cc_sub", "hello")])
        frags = s._panel_formatted_text()
        assert any(str(style).endswith("cc_sub") for style, _t in frags)

    def test_mixed_line_kinds_and_newlines(self):
        s = _with_panel(_session(), [
            [("class:cc_tab_active", " Plugins "), ("class:cc_tab", " Discover ")],
            ("class:cc_sub", "7 mod active"),
            "plain str line",
        ])
        frags = s._panel_formatted_text()
        text = _plain(frags)
        assert " Plugins " in text and " Discover " in text
        assert "7 mod active" in text
        assert "plain str line" in text
        # 行间必须有 "\n" 分隔符, 否则多行会挤成一行
        assert text.count("\n") == 2

    def test_no_crash_with_empty_cache(self):
        s = _session()
        s._show_custom_panel = True
        s._custom_lines = []
        assert s._panel_formatted_text() is not None


# ── 2. 真 provider 的每一种行形状都能渲染 (端到端形状) ───────────────────

class TestRealProviderLinesRender:
    @pytest.mark.parametrize("tab", [0, 1, 2, 3, 4, 5])
    def test_every_tab_renders(self, tab):
        p = CCStylePluginPanel(_mk_st())
        p.tab = tab
        lines = p.render(0, "")
        assert lines, "provider 必须至少有 tab 条"
        s = _with_panel(_session(), lines)
        frags = s._panel_formatted_text()          # 任何 tab 都不许抛
        assert "Plugins" in _plain(frags)

    def test_detail_view_renders(self):
        p = CCStylePluginPanel(_mk_st())
        p.tab = 1
        p.detail = True
        p._detail_idx = 0
        s = _with_panel(_session(), p.render(0, ""))
        assert "注册: /mcp register" in _plain(s._panel_formatted_text())

    def test_search_row_tuple_line(self):
        """搜索行返回的是裸 tuple (老现场就是它在渲染层炸的)。"""
        p = CCStylePluginPanel(_mk_st())
        p.tab = 1
        lines = p.render(0, "git")
        assert any(isinstance(l, tuple) for l in lines), \
            "契约里仍允许裸 tuple; 渲染侧必须兼容"
        assert "Search… git" in _plain(_with_panel(_session(), lines)._panel_formatted_text())


# ── 3. 一次回车直接执行 (不再"只回填") ────────────────────────────────────

class TestPanelSelectSubmitsWhenDoneTyping:
    def _panel(self, s, text, cursor=0):
        s._input_buffer.text = text
        s._show_command_panel = True
        s._cmd_cursor = cursor
        return s

    def test_exact_command_executes_on_one_enter(self):
        s = self._panel(_session(), "/plugin")
        s._panel_select()
        assert _queued(s) == "/plugin", "敲全了命令名, 回车必须直接执行"
        assert s._input_buffer.text == "", "执行后输入行必须清空"
        assert s._show_command_panel is False
        assert s._panel_filled is False

    def test_command_with_args_executes(self):
        s = self._panel(_session(), "/plugin list")
        s._panel_select()
        assert _queued(s) == "/plugin list"

    def test_command_with_quoted_args_executes(self):
        s = self._panel(_session(), '/run "make a chess game"')
        s._panel_select()
        assert _queued(s) == '/run "make a chess game"'

    def test_out_of_range_cursor_still_submits_typed_args(self):
        s = self._panel(_session(), "/plugin reload", cursor=99)
        s._panel_select()
        assert _queued(s) == "/plugin reload"

    def test_half_typed_command_still_fills(self):
        s = self._panel(_session(), "/pl")
        s._panel_select()
        assert _queued(s) == "", "半截命令不许直接执行"
        assert s._input_buffer.text.strip() == "/plugin", "回填成完整命令 + 空格"
        assert s._input_buffer.text.endswith(" ")
        assert s._panel_filled is True, "回填后本行内不许重弹面板"
        assert s._show_command_panel is False

    def test_exact_command_submits_even_if_cursor_on_other_candidate(self):
        """光标停在别的候选上 (前缀把 /pluginx 也带进来) 也不能把已敲全的命令改掉。"""
        s = self._panel(_session(), "/plugin", cursor=1)
        s._commands = ["/plugin", "/pluginx"]
        s._panel_select()
        assert _queued(s) == "/plugin", "typed 本身是合法命令 → 就该执行它"

    def test_executed_command_not_refilled_with_trailing_space(self):
        s = self._panel(_session(), "/plugin")
        s._panel_select()
        assert s._input_buffer.text == "", "旧 bug: 变成 '/plugin ' 留在输入行"
