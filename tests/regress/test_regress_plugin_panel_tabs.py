"""回归守卫 — /plugin 面板 Claude Code 式 Tab 化 (2026-11-08 逆向移植)。

逆向参照: collection-claude-code-source-code/.../commands/plugin/ (CC /plugin =
顶栏 "N active · names" + 标签页 + "Type to search · Space to toggle · Enter to view ·
Esc to go back")。我们无远端 marketplace, 数据源全落本地:
  * 已装 tab   = 能力分区多选 (复用 _grouped_layout + curses_checklist)
  * Discover   = data/known_mcp_servers.json 精选库 (Enter 看安装命令 + /mcp register 提示)
  * 来源 tab   = 插件源目录 (bundled/user/entrypoint, 对标 CC Marketplaces)
  * 错误 tab   = PluginManager.get_state()['errors']
  * 统计 tab   = 六能力面计数
交互逐屏走既有公开弹窗 (TUI 自动路由 pick_blocking/pick_multi_blocking),
不新写 raw curses; XIAOLEI_PLUGIN_PANEL=flat 回滚老扁平 picker。

守卫点 (面板是新增能力, 防后续退化):
  1. _panel_state 把 errors/stats/来源/Discover 目录接进一张快照 (渲染路径不跑 subprocess)
  2. Discover 行含 ★/类别/描述, 过滤行 'ALL N · 类别 n' 对标 CC 目录过滤
  3. Discover Enter → 打印 安装命令 + /mcp register 提示; ESC 无输出
  4. 来源 tab 按 source 分组; 错误 tab 空集显示 ✅; 统计 tab 出计数行
  5. 已装 tab: ENTER 保存新集合, ESC 原样不落盘
  6. tab 循环: 内容屏 ESC 回 tab 条, tab 条 ESC 关面板
  7. 非 TTY 文本降级五 tab 可走, 保存口径一致
  8. XIAOLEI_PLUGIN_PANEL=flat 回滚老扁平 picker (默认走 tab 面板)
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class _Reg:
    def __init__(self, source_plugin):
        self.source_plugin = source_plugin


def _manifest(name, source, version="1.0", desc=""):
    return SimpleNamespace(name=name, version=version, description=desc,
                           source=source, location=f"/plugins/{name}")


@pytest.fixture()
def stub_pm(monkeypatch):
    """假 PluginManager: discover() 固定 3 个插件 (2 bundled + 1 user),
    get_state() 带一个加载错误 + 六面计数 — 数据面全可断言。"""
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
    """Discover 数据源打桩 (不读真 113 条 json, 保持 hermetic + 确定排序)。"""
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
    """保存落点切到 tmp (不碰仓库 data/plugin_state.json 与工作树)。"""
    import cli.plugin_picker as pp
    monkeypatch.setattr(pp, "PLUGIN_STATE_PATH", tmp_path / "plugin_state.json")


# ── 1. 数据快照 ───────────────────────────────────────────────────────
class TestPanelState:
    def test_snapshot_wires_all_tabs(self, stub_pm, stub_catalog):
        import cli.plugin_picker as pp

        st = pp._panel_state()
        # 已装 tab
        assert sorted(n for n, _, _ in st["entries"]) == ["alpha", "beta", "gamma"]
        assert st["enabled"] == set() or isinstance(st["enabled"], set)
        # 错误 / 统计 (来自 get_state)
        assert st["errors"]["gamma"] == "RuntimeError: boom"
        assert st["stats"]["total"] == 3
        assert st["stats"]["mcp_servers"] == 2
        # Discover (打桩目录)
        assert [m["name"] for m in st["discover"]] == ["brave-search", "sqlite"]

    def test_pm_missing_degrades(self, stub_catalog, monkeypatch):
        """插件系统没起来 → errors/stats 空, 面板照开 (渲染路径绝不抛)。"""
        import core.plugin_registry as pr
        import cli.plugin_picker as pp

        def _boom():
            raise RuntimeError("plugin manager 未初始化")

        monkeypatch.setattr(pr, "get_plugin_manager", _boom)
        st = pp._panel_state()
        assert st["errors"] == {} and st["stats"] == {}
        assert st["discover"] == stub_catalog


# ── 2. Discover 行 + 目录过滤行 (对标 CC 'ALL 3695 · Directory N') ───
class TestDiscover:
    def test_row_shows_official_category_desc(self, stub_pm, stub_catalog):
        import cli.plugin_picker as pp

        row = pp._discover_row(stub_catalog[0])
        assert "★" in row  # official 标记
        assert "搜索" in row and "Brave 搜索引擎 MCP" in row
        assert "★" not in pp._discover_row(stub_catalog[1])

    def test_filter_line_counts_categories(self, stub_pm, stub_catalog):
        import cli.plugin_picker as pp

        line = pp._discover_filter_line(stub_catalog)
        assert line == "ALL 2 · 搜索 1 · 数据 1"

    def test_enter_views_install_command_and_register_hint(
            self, stub_pm, stub_catalog, tmp_state, monkeypatch, capsys):
        import cli.curses_ui as cu
        import cli.plugin_picker as pp

        seen = {}

        def _fake_single(title, items, *a, **k):
            seen["title"] = title
            seen["items"] = list(items)
            return 1  # ENTER 选第二行 (sqlite, 带非空 env TOKEN)

        monkeypatch.setattr(cu, "curses_single_select", _fake_single)
        st = pp._panel_state()
        assert pp._tab_discover(st) is False  # 浏览 tab 不改启用集
        out = capsys.readouterr().out
        assert "安装: npx -y s-mcp" in out
        assert "env: TOKEN" in out
        assert "/mcp register sqlite" in out
        # 过滤行进标题; 非 official 行无 ★
        assert "ALL 2" in seen["title"]
        assert not any("★" in r for r in seen["items"][1:2])

    def test_esc_no_side_output(self, stub_pm, stub_catalog, monkeypatch, capsys):
        import cli.curses_ui as cu
        import cli.plugin_picker as pp

        monkeypatch.setattr(cu, "curses_single_select", lambda *a, **k: None)
        assert pp._tab_discover(pp._panel_state()) is False
        assert capsys.readouterr().out.strip() == ""

    def test_empty_catalog_warns(self, stub_pm, tmp_state, monkeypatch, capsys):
        import cli.plugin_picker as pp

        monkeypatch.setattr(pp, "_load_known_mcp_catalog", lambda: [])
        pp._tab_discover(pp._panel_state())
        assert "无已知 MCP 精选库" in capsys.readouterr().out


# ── 3. 来源 / 错误 / 统计 三个只读 tab ────────────────────────────────
class TestReadOnlyTabs:
    def test_sources_grouped_by_source(self, stub_pm):
        import cli.plugin_picker as pp

        rows = pp._source_groups(pp._panel_state())
        assert any("bundled" in r and "2:" in r for r in rows)
        assert any("user" in r and "1:" in r for r in rows)

    def test_errors_rows_and_empty_ok(self, stub_pm, monkeypatch):
        import cli.plugin_picker as pp

        st = pp._panel_state()
        assert any("gamma: RuntimeError: boom" in r for r in pp._error_rows(st))
        st["errors"] = {}
        assert pp._error_rows(st) == ["✅ 无插件加载错误"]

    def test_stats_rows(self, stub_pm):
        import cli.plugin_picker as pp

        rows = pp._stats_rows(pp._panel_state())
        assert any("total 3" in r for r in rows)
        assert any("工具 4" in r and "MCP 2" in r for r in rows)
        assert any("启用: alpha" in r for r in rows)


# ── 4. 已装 tab: ENTER 保存 / ESC 原样 ────────────────────────────────
class TestInstalledTab:
    def _st(self, stub_pm):
        import cli.plugin_picker as pp
        return pp._panel_state()

    def test_enter_saves_new_set(self, stub_pm, stub_catalog, tmp_state, monkeypatch):
        import cli.curses_ui as cu
        import cli.plugin_picker as pp

        st = self._st(stub_pm)
        pp._save_enabled({"alpha"})
        st["enabled"] = {"alpha"}

        # fake: 勾上 beta (按其分组后的行下标), ENTER 保存
        _items, nbi = pp._grouped_layout(st["entries"], st["caps"])
        beta_idx = {i for i, n in nbi.items() if n == "beta"}
        seen = {}

        def _fake_check(title, items, sel, **k):
            seen["sel"] = set(sel)
            return beta_idx

        monkeypatch.setattr(cu, "curses_checklist", _fake_check)
        assert pp._tab_installed(st) is True
        # ENTER 前 curses_checklist 拿到的初始勾选只含 alpha (enabled 口径)
        alpha_idx = {i for i, n in nbi.items() if n == "alpha"}
        assert seen["sel"] == alpha_idx
        saved = set(pp._load_config()["enabled_plugins"])
        assert saved == {"beta"}

    def test_esc_keeps_original(self, stub_pm, stub_catalog, tmp_state, monkeypatch):
        import cli.curses_ui as cu
        import cli.plugin_picker as pp

        st = self._st(stub_pm)
        pp._save_enabled({"alpha"})
        st["enabled"] = {"alpha"}

        def _fake_check(title, items, sel, **k):
            return k.get("cancel_returns", sel)  # ESC → 原样

        monkeypatch.setattr(cu, "curses_checklist", _fake_check)
        assert pp._tab_installed(st) is False
        assert pp._load_config()["enabled_plugins"] == ["alpha"]


# ── 5. tab 条: 标题词边界截断 + 统计计数 (2026-11-08 用户现场截图) ───
class TestTabBar:
    def test_enabled_names_never_breaks_a_word(self):
        """`meituan_tracker` 不许断成 `meituan_tr` + 折行尾段 (旧 `[:50]` 硬截现场)。"""
        import cli.plugin_picker as pp

        names = {"agn", "github_mcp", "growth_calandar_mcp", "meituan_tracker",
                 "plugin_five", "plugin_six", "plugin_seven"}
        out = pp._enabled_names_short(names)
        assert "+" in out  # 有名字被截进余量
        shown = [p.strip() for p in out.split("+")[0].split(",")]
        # 每个展示的名字必须是完整名字 (断半名 = 每个都真在集合里)
        assert all(p in names for p in shown), out
        assert "meituan_tracker" not in shown  # 超 cap 的进 +N, 不展示半名
        assert "meituan_tr " not in out

    def test_pick_tab_title_counts_tabs(self, stub_pm, stub_catalog, monkeypatch):
        import cli.curses_ui as cu
        import cli.plugin_picker as pp

        seen = {}

        def _fake_single(title, items, cur, **k):
            seen["t"] = title
            seen["items"] = list(items)
            return None

        monkeypatch.setattr(cu, "curses_single_select", _fake_single)
        st = pp._panel_state()
        pp._pick_tab(st, 0)
        title = seen["t"]
        assert title.startswith("🔌 Plugins · ") and " active · " in title
        # 五个 tab 行, 每行都带 · 数字计数 (统计 tab 不再是 … 占位)
        assert len(seen["items"]) == 5
        assert all("…" not in r for r in seen["items"])
        assert seen["items"][4].endswith(pp._tab_count("stats", st))

    def test_tab_count_stats_is_a_number(self, stub_pm):
        """统计 tab 计数不许再是 `…` 占位符 (渲染出来的就是垃圾)。"""
        import cli.plugin_picker as pp

        assert pp._tab_count("stats", {"stats": {"total": 7}}) == "7"
        assert pp._tab_count("stats", {}) == "0"  # pm 没起来 → 0, 不是 …
        assert "…" not in pp._tab_count("stats", {})


# ── 6. tab 循环 + 文本降级 + 回滚开关 ────────────────────────────────
class TestPanelLoop:
    def test_tab_loop_esc_back_to_tabs_then_close(self, stub_pm, stub_catalog,
                                                   tmp_state, monkeypatch):
        import cli.curses_ui as cu
        import cli.plugin_picker as pp

        calls = []
        # 第 1 次 = tab 条选「错误」(idx 3); 第 2 次 = 错误内容屏 ESC; 第 3 次 = tab 条 ESC 关面板
        queue = iter([3, None, None])

        def _fake_single(title, items, *a, **k):
            calls.append(title)
            return next(queue)

        monkeypatch.setattr(cu, "curses_single_select", _fake_single)
        st = pp._panel_state()
        assert pp._panel_curses(st) is False
        assert "插件加载错误" in calls[1] and "Plugins" in calls[0]
        assert len(calls) == 3  # tab 条 → 内容屏 → tab 条(关)

    def test_text_panel_walks_all_tabs(self, stub_pm, stub_catalog, tmp_state,
                                       monkeypatch, capsys):
        import cli.plugin_picker as pp

        inputs = iter(["5", "", "q"])  # 统计 tab → 回车返回 → 退出
        monkeypatch.setattr("builtins.input", lambda *a, **k: next(inputs))
        st = pp._panel_state()
        assert pp._panel_text(st) is False
        out = capsys.readouterr().out
        assert "total 3" in out and "📊 统计" in out
        # 未保存
        assert pp._load_config()["enabled_plugins"] == []

    def test_flat_rollback_switch(self, stub_pm, stub_catalog, tmp_state, monkeypatch):
        import cli.plugin_picker as pp

        flat_calls, tab_calls = [], []
        monkeypatch.setattr(pp, "cmd_toggle", lambda: flat_calls.append(1))
        monkeypatch.setattr(pp, "_plugin_panel", lambda: tab_calls.append(1))

        pp.show_plugin_picker()
        assert tab_calls == [1] and flat_calls == []

        monkeypatch.setenv("XIAOLEI_PLUGIN_PANEL", "flat")
        pp.show_plugin_picker()
        assert flat_calls == [1]
