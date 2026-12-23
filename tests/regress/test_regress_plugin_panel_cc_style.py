"""回归守卫 — /plugin 面板 CC 式一体化界面 (2026-11-08, 用户拍板"一模一样"界面)。

背景: 用户现场 (Claude Code /plugin Discover 截图): "我想要这个一模一样的界面,
你之前做的界面太难看了, 功能也不全。" → 竖版 single_select tab 条被否,
改走 pt_app 自定义面板通道:
  * `cli/plugin_panel_view.py`  — provider 状态机 (纯逻辑, 渲染不跑 subprocess):
    横向 tab 条 (Plugins/Discover/Installed/Marketplaces/Errors/Stats, 活动 tab
    反色框) + "N mod active · names" 副行 + 区块标题 + "○ Search..." 行 +
    "ALL N · 类别 n …" 过滤行 + 两行条目 (○/★ name · 类别 · 官方 / 缩进灰描述) +
    "↓ more below" + 斜体脚注。搜索词 = 输入行文本 (on_text_changed 同步,
    不拦 Keys.Any — 与模型面板搜索同款口径)。
  * `cli/pt_app.py` — 自定义面板通道: 专属按键绑定注册在通用导航之后 (prompt_toolkit
    key_processor 取 matches[-1] = 注册最晚者胜出), j/k 落 _panel_move 兜底分支;
    阻塞侧 custom_panel_blocking 有界等待 (同 pick_blocking)。
  * `cli/plugin_picker.py` — _panel_state 加 sources 键; _plugin_panel 在 TTY 下先试
    TUI 通道 (tui_bridge.active_session), 无会话回落 _panel_curses。

守卫点 (防退化):
  1. provider 默认 discover tab + 横向 tab 条活动框 + "N mod active" 副行
  2. discover 两行条目 / 过滤行 / 搜索行 / 光标 marker / 分页 "↓ more below"
  3. ENTER → 详情 (安装命令 + env + 注册提示), 详情跟随搜索过滤, ESC 回列表清搜索
  4. ←→/tab 循环切 tab 且清搜索; 只读 tab (来源/错误/统计) 渲染 + ENTER 无动作
  5. installed: SPACE 勾选 + ENTER 整体保存 (有差异才落盘, sorted 名单)
  6. 空 st 全降级不抛
  7. _panel_state 暴露 sources 键 (CC Marketplaces tab 的本地映射)
  8. 会话通道: _open_custom 开面板 / _custom_key 路由 / _close_custom resolve future /
     无 loop 时 custom_panel_blocking 直接返回 default (不挂死)
  9. _plugin_panel 路由: 有 TUI 会话 → provider 路径; 无会话 → _panel_curses 回落
"""
import concurrent.futures
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cli.plugin_panel_view import CCStylePluginPanel, KEPT  # noqa: E402


# ── 夹具: 与 test_regress_plugin_panel_tabs.py 同口径 (hermetic) ──────────

class _Reg:
    def __init__(self, source_plugin):
        self.source_plugin = source_plugin


def _manifest(name, source, version="1.0", desc=""):
    from types import SimpleNamespace as _NS
    return _NS(name=name, version=version, description=desc,
               source=source, location=f"/plugins/{name}")


@pytest.fixture()
def stub_pm(monkeypatch):
    import core.plugin_registry as pr

    class _PM:
        def discover(self, force=False):
            return {
                "alpha": _manifest("alpha", "bundled", "1.0", "A 插件"),
                "beta": _manifest("beta", "bundled", "2.0", "B 插件"),
                "gamma": _manifest("gamma", "user", "0.1", "用户插件"),
            }

        def get_state(self):
            return {
                "total": 3, "bundled": 2, "user": 1, "activated": ["alpha"],
                "errors": {"gamma": "RuntimeError: boom"},
                "tools": 4, "mcp_servers": 2, "skill_providers": 1,
                "llm_profiles": ["deepseek-native"],
                "sandboxed": ["gamma"],
                "enabled": ["alpha"],
            }

        def get_mcp_servers(self):
            return {"gamma-mcp": _Reg("gamma")}

        def get_tools(self):
            return {"t1": _Reg("alpha"), "t2": _Reg("alpha")}

        def get_llm_profiles(self):
            return {}

        def get_skill_providers(self):
            return []

        def get_memory_providers(self):
            return []

        def get_cli_commands(self):
            return {}

    monkeypatch.setattr(pr, "get_plugin_manager", lambda: _PM())


@pytest.fixture()
def stub_catalog(monkeypatch):
    import cli.plugin_picker as pp
    catalog = [
        {"name": "brave-search", "category": "搜索", "official": True,
         "description": "Brave 搜索引擎 MCP", "package": "x-mcp",
         "command": "npx", "args": ["-y", "x-mcp"], "env": {"BRAVE_API_KEY": None}},
        {"name": "sqlite", "category": "数据", "official": False,
         "description": "SQLite 查询", "package": "s-mcp",
         "command": "npx", "args": ["-y", "s-mcp"], "env": {"TOKEN": "v"}},
    ]
    monkeypatch.setattr(pp, "_load_known_mcp_catalog", lambda: catalog)
    return catalog


@pytest.fixture()
def tmp_state(monkeypatch, tmp_path):
    import cli.plugin_picker as pp
    monkeypatch.setattr(pp, "PLUGIN_STATE_PATH", tmp_path / "plugin_state.json")


# ── 纯 provider 用的小数据面 (不依赖 pm) ────────────────────────────────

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


def _texts(lines):
    """render 行拍平成纯文本 (tuple → text, list → 拼接段 text, 原样 str)。"""
    out = []
    for l in lines:
        if isinstance(l, tuple):
            out.append(l[1])
        elif isinstance(l, list):
            out.append("".join(seg[1] for seg in l))
        else:
            out.append(str(l))
    return out


# ── 1. 默认态: discover tab + 横向 tab 条 + 副行 ────────────────────────

class TestDefaultTab:
    def test_default_tab_is_discover_with_active_box(self):
        p = CCStylePluginPanel(_mk_st())
        assert p.tab == 1, "默认必须落在 discover (CC 截图默认态)"
        strip = p.render(0, "")[0]
        assert isinstance(strip, list) and len(strip) == 6, "六个横向 tab"
        active = [i for i, seg in enumerate(strip)
                  if seg[0] == "class:cc_tab_active"]
        assert active == [1], "活动 tab 必须反色框, 且只在 discover"
        labels = [seg[1].strip() for seg in strip]
        assert labels == ["Plugins", "Discover", "Installed",
                          "Marketplaces", "Errors", "Stats"]

    def test_subtitle_n_mod_active(self):
        p = CCStylePluginPanel(_mk_st())
        assert _texts(p.render(0, ""))[1] == "1 mod active · alpha"

    def test_subtitle_empty_enabled(self):
        p = CCStylePluginPanel(_mk_st(enabled=set()))
        assert _texts(p.render(0, ""))[1] == "no plugins active"


# ── 2. discover 列表: 标题/搜索行/过滤行/两行条目/分页 ──────────────────

class TestDiscoverList:
    def test_two_row_items_filter_line_and_footer(self):
        p = CCStylePluginPanel(_mk_st())
        t = _texts(p.render(0, ""))
        assert "Discover plugins (1/2)" in t
        assert "○ Search..." in t
        assert "ALL 2 · 搜索 1 · 数据 1" in t
        assert "› brave-search · 搜索 · 官方" in t      # 光标行 marker
        assert "  Brave 搜索引擎 MCP" in t               # 缩进灰描述
        assert "○ sqlite · 数据 · 社区" in t             # 非光标行
        assert t[-1] == "Type to search · Enter to view · Esc to close"
        # 样式: 光标头必须是 cc_cur, 描述行必须 cc_desc
        lines = p.render(0, "")
        assert ("class:cc_cur", "› brave-search · 搜索 · 官方") in lines
        assert ("class:cc_desc", "  Brave 搜索引擎 MCP") in lines

    def test_cursor_moves_title_position(self):
        p = CCStylePluginPanel(_mk_st())
        t = _texts(p.render(1, ""))
        assert "Discover plugins (2/2)" in t
        lines = p.render(1, "")
        assert ("class:cc_cur", "› sqlite · 数据 · 社区") in lines

    def test_search_filters_items_and_search_row_styles(self):
        p = CCStylePluginPanel(_mk_st())
        lines = p.render(0, "sqlite")
        t = _texts(lines)
        assert "Discover plugins (1/1)" in t
        assert "ALL 1 · 数据 1" in t
        assert "brave-search" not in " ".join(t)
        assert ("class:cc_search", "○ Search… sqlite") in lines

    def test_paging_more_below(self):
        disc = [{"name": f"srv-{i}", "category": "infra", "official": i % 2 == 0,
                 "description": f"desc {i}", "package": f"p{i}"}
                for i in range(7)]
        p = CCStylePluginPanel(_mk_st(discover=disc))
        t = _texts(p.render(0, ""))
        assert "↓ more below (2 left)" in t, "每页 5 条, 7 条留 2 条"
        assert "Discover plugins (1/7)" in t


# ── 3. 详情视图 (Enter to view) ─────────────────────────────────────────

class TestDetail:
    def test_enter_opens_detail_then_esc_back_clears_search(self):
        p = CCStylePluginPanel(_mk_st())
        assert p.on_key("enter", 0, "") == (0, KEPT, False)
        assert p.detail is True
        t = _texts(p.render(0, ""))
        assert "Discover · brave-search" in t
        assert "  搜索 · 官方" in t
        assert "  安装: npx -y x-mcp" in t
        assert "  env: BRAVE_API_KEY (需环境变量)" in t
        assert "  注册: /mcp register brave-search" in t
        assert t[-1] == "Type to search · Enter to view · Esc to close", \
            "脚注必须压在最后一行"
        assert p.on_key("esc", 0, "x") == (0, KEPT, True), "ESC 回列表并清搜索"
        assert p.detail is False

    def test_detail_follows_search_filter_space(self):
        """详情下标在**过滤后**空间里 — 搜索 sqlite 时 ENTER 必须给 sqlite
        (不修这个, 详情会指到被滤掉的 brave-search 上)。"""
        p = CCStylePluginPanel(_mk_st())
        assert p.on_key("enter", 0, "sqlite") == (0, KEPT, False)
        t = _texts(p.render(0, "sqlite"))
        assert "Discover · sqlite" in t
        assert "npx -y s-mcp" in " ".join(t)

    def test_detail_empty_catalog_no_raise(self):
        p = CCStylePluginPanel(_mk_st(discover=[]))
        # 空目录: ENTER 无条目可进详情 (no-op 面板保持开), 列表降级 (no matches)
        assert p.on_key("enter", 0, "") == (None, KEPT, False)
        assert p.detail is False
        assert "(no matches)" in _texts(p.render(0, ""))
        # 防御分支: 详情视图撞空目录 → "(empty)" 标题, 不抛
        p.detail = True
        assert "Discover · (empty)" in _texts(p.render(0, ""))


# ── 4. tab 循环 + 只读 tab (来源/错误/统计) ─────────────────────────────

class TestTabs:
    def test_left_right_tab_cycle_wraps(self):
        p = CCStylePluginPanel(_mk_st())
        p.tab = 5  # stats
        assert p.on_key("left", 0, "") == (0, KEPT, True)
        assert p.tab == 4
        for _ in range(6):
            p.on_key("tab", 0, "")
        assert p.tab == 4, "六 tab 循环一圈回原位"

    def test_readonly_tabs_render_enter_noop(self):
        p = CCStylePluginPanel(_mk_st())
        p.tab = 4  # errors
        blob = " ".join(_texts(p.render(0, "")))
        assert "Plugin load errors (1)" in blob
        assert "gamma: RuntimeError: boom" in blob  # 光标行带 › 前缀, 子串匹配
        lines = p.render(0, "")
        assert ("class:cc_cur", "› gamma: RuntimeError: boom") in lines, \
            "错误行高亮光标"
        assert p.on_key("enter", 0, "") == (None, KEPT, False), "只读 tab ENTER 无动作"

    def test_errors_empty_shows_ok(self):
        p = CCStylePluginPanel(_mk_st(errors={}))
        p.tab = 4
        assert "✅ 无插件加载错误" in " ".join(_texts(p.render(0, "")))

    def test_stats_rows_and_empty_degrade(self):
        p = CCStylePluginPanel(_mk_st())
        p.tab = 5
        blob = " ".join(_texts(p.render(0, "")))
        assert "total 3 · bundled 2 · user 1" in blob
        assert "工具 4 · MCP 2 · 技能 1 · 模型 1" in blob
        assert "启用: alpha" in blob
        p2 = CCStylePluginPanel(_mk_st(stats={}))
        p2.tab = 5
        assert "(插件系统未启动, 无统计)" in " ".join(_texts(p2.render(0, "")))

    def test_sources_empty_placeholder(self):
        p = CCStylePluginPanel(_mk_st(sources=[]))
        p.tab = 3
        assert "(未发现插件来源目录" in " ".join(_texts(p.render(0, "")))


# ── 5. installed: SPACE 勾选 + ENTER 整体保存 ───────────────────────────

class TestInstalled:
    def test_space_toggle_then_enter_saves_sorted_set(self):
        calls = []
        p = CCStylePluginPanel(_mk_st(), save_fn=calls.append)
        p.tab = 2  # installed
        assert p.on_key("down", 0, "") == (1, KEPT, False)     # 移到 beta
        assert p.on_key("space", 1, "") == (1, KEPT, False)    # 勾上 beta
        lines = p.render(1, "")
        assert ("class:cc_cur", "✓ beta v2.0 · MCP×1") in lines
        assert p.on_key("enter", 1, "") == (None, True, False), "有差异保存 → True"
        assert calls == [["alpha", "beta"]], "保存 sorted 名单"

    def test_enter_without_diff_does_not_save(self):
        calls = []
        p = CCStylePluginPanel(_mk_st(), save_fn=calls.append)
        p.tab = 2
        assert p.on_key("enter", 0, "") == (None, False, False)
        assert calls == [], "无差异不落盘 (避免无意义重写)"

    def test_esc_keeps_no_save(self):
        calls = []
        p = CCStylePluginPanel(_mk_st(), save_fn=calls.append)
        p.tab = 2
        p.on_key("down", 0, "")
        p.on_key("space", 1, "")
        assert p.on_key("esc", 1, "") == (None, False, False)
        assert calls == [], "ESC 原样关闭, 勾选不生效"

    def test_installed_tab_searches_caps_too(self):
        """打 'mcp' 必须筛出挂 MCP 的插件 (能力片段进搜索 haystack)。
        active tab 只滤启用集, 能力搜索落在 installed (全量) tab。
        注: 副行 '1 mod active · alpha' 始终带启用名, 所以按 'v版本号'
        条目行断言, 不能按裸 'alpha' 子串。"""
        p = CCStylePluginPanel(_mk_st())
        p.tab = 2
        t = " ".join(_texts(p.render(0, "mcp")))
        assert "Installed plugins (1)" in t
        assert "beta v2.0" in t, "挂 MCP 的 beta 被筛出"
        assert "alpha v1.0" not in t, "不挂 MCP 的 alpha 被滤掉"


# ── 6. 空 st 全降级不抛 ─────────────────────────────────────────────────

class TestDegrade:
    def test_empty_st_renders_without_raising(self):
        p = CCStylePluginPanel({})
        t = _texts(p.render(0, ""))
        assert "no plugins active" in t
        assert "(no matches)" in t
        p.on_key("down", 0, "")
        p.tab = 4
        assert p.on_key("enter", 0, "") == (None, KEPT, False)


# ── 7. _panel_state 暴露 sources 键 (CC Marketplaces 的本地映射) ────────

class TestPanelStateSources:
    def test_sources_key_grouped_by_source(self, stub_pm, stub_catalog):
        import cli.plugin_picker as pp
        st = pp._panel_state()
        assert isinstance(st["sources"], list)
        assert any("bundled plugins/" in r and "2:" in r for r in st["sources"])
        assert any("user ~/.xiaolei/plugins/" in r and "gamma" in r
                   for r in st["sources"])

    def test_sources_key_degrades_to_placeholder(self, stub_catalog, monkeypatch):
        """pm discover() 全空 (仓库 bundled 迁出 + 用户目录无插件) → 占位行,
        键必须还在 (provider 靠它画 Marketplaces tab)。"""
        import core.plugin_registry as pr
        import cli.plugin_picker as pp

        def _boom():
            raise RuntimeError("plugin manager 未初始化")

        monkeypatch.setattr(pr, "get_plugin_manager", _boom)
        st = pp._panel_state()
        assert st["sources"] == ["(未发现插件来源目录 — bundled plugins/ 已迁出, 用户目录为空)"]


# ── 8. 会话通道 (pt_app 自定义面板) ─────────────────────────────────────

class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None}
        COMMAND_HELP = {"/help": "show help"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def _session():
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli(), persistent=True)


class TestSessionChannel:
    def test_open_key_route_close_resolves_future(self):
        s = _session()
        p = CCStylePluginPanel(_mk_st(), save_fn=None)
        fut = concurrent.futures.Future()
        s._open_custom(p, fut)
        assert s._show_custom_panel is True
        assert s._custom_lines and len(s._custom_lines) >= 4, "预渲染行缓存"
        assert s._input_buffer.text == "", "开面板清输入行 (搜索词起点)"
        s._custom_key("down")
        assert s._custom_cursor == 1, "按键必须路由进 provider 状态机"
        s._custom_key("esc")
        assert s._show_custom_panel is False
        assert fut.result(timeout=1.0) is False, "ESC 原样关闭 → False"

    def test_blocking_without_loop_returns_default(self):
        s = _session()
        assert s._loop is None
        p = CCStylePluginPanel(_mk_st())
        assert s.custom_panel_blocking(p, default=False) is False
        assert s._show_custom_panel is False, "无 loop 不许开面板 (worker 不挂死)"

    def test_render_survives_provider_exception(self):
        class _Boom:
            def render(self, *a, **k):
                raise RuntimeError("boom")

            def on_key(self, *a, **k):
                return (None, KEPT, False)

        s = _session()
        fut = concurrent.futures.Future()
        s._open_custom(_Boom(), fut)
        assert s._custom_lines == [""], "provider 炸了兜底单行空白, 不炸事件循环"


# ── 9. _plugin_panel 路由 ────────────────────────────────────────────────

def _fake_tty(monkeypatch):
    """假 TTY: 必须可写 (rich Console 会往 sys.stdout 写), 但 isatty() 为真。"""
    import io

    class _TtyTextIO(io.StringIO):
        def isatty(self):
            return True

    out = _TtyTextIO()
    monkeypatch.setattr(sys, "stdin", out)
    monkeypatch.setattr(sys, "stdout", out)
    return out


class TestRouting:
    def test_tui_channel_without_session_returns_none(
            self, stub_pm, stub_catalog, tmp_state, monkeypatch):
        import cli.plugin_picker as pp
        import cli.tui_bridge as tb
        monkeypatch.setattr(tb, "active_session", lambda: None)
        assert pp._plugin_panel_tui(pp._panel_state()) is None

    def test_plugin_panel_routes_to_provider_when_session_live(
            self, stub_pm, stub_catalog, tmp_state, monkeypatch):
        import cli.plugin_picker as pp
        import cli.tui_bridge as tb

        seen = {}

        def _fake_block(panel, default=None):
            seen["panel"] = panel
            return True

        fake_sess = SimpleNamespace(custom_panel_blocking=_fake_block)
        monkeypatch.setattr(tb, "active_session", lambda: fake_sess)
        out = _fake_tty(monkeypatch)
        assert pp._plugin_panel() is True
        assert isinstance(seen["panel"], CCStylePluginPanel), "必须走 provider"
        assert "插件已更新" in out.getvalue()

    def test_plugin_panel_falls_back_to_curses_without_session(
            self, stub_pm, stub_catalog, tmp_state, monkeypatch):
        import cli.plugin_picker as pp
        import cli.tui_bridge as tb

        monkeypatch.setattr(tb, "active_session", lambda: None)
        calls = []
        monkeypatch.setattr(pp, "_panel_curses", lambda st: calls.append(st) or False)
        out = _fake_tty(monkeypatch)
        assert pp._plugin_panel() is False
        assert len(calls) == 1, "无 TUI 会话必须回落 curses 链路"
        assert "sources" in calls[0], "回落链路也拿到完整快照 (含 sources)"
        assert "插件已更新" not in out.getvalue()
