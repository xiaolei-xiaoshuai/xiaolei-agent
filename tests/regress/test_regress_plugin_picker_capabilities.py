"""回归守卫 — 插件面板必须显示「这个插件提供了什么」(2026-11-02 用户现场)。

现场 (截图对比):
  `/mcp` 面板: `filesystem [在册] ← webserver_mcp` / `remotion-mcp [在册] ← remotion`
              —— MCP 侧知道来源插件 (cli/mcp_picker.py:66 拼 `← 来源`)。
  `/plugin` 面板: `remotion v1.0  Remotion 视频渲染引擎…`
              —— 只画 name/version/description, 不知道也不显示它挂了 remotion-mcp。
  用户原话:「Plugin 里面没有 MCP, 这就很怪呀」= 信息只往一个方向流。

修法 (cli/plugin_picker.py):
  * 新增 `_capability_map()` — 只读 PluginManager 活单例的六个注册面
    (mcp / tool / llm / skill / cli / memory), **纯内存**, 不查盘/不跑子进程/
    不调 activate_all (否则会把用户关掉的插件重新点亮, 凭空造出副作用)。
  * `_build_rows(entries, caps)` 把能力片段放在**描述之前**:
    面板按宽度截断, 挂尾必被切掉, 而用户要看的正是这一截。
  * `caps` 缺省 = 老行为 (纯 name+version+desc), 文本降级路径同样吃能力。

守卫点:
  1. 六个注册面都能折算成能力片段 (MCP 带 server 名 / 工具与模型带计数)。
  2. 未激活插件不显示能力 (不撒谎), 且 `_capability_map` 绝不调 activate_all。
  3. 能力片段在描述之前 (截断先吃描述, 不吃能力)。
  4. `_build_rows(entries)` 老签名行为不变 (向后兼容)。
  5. 非 TTY 文本降级也显示能力 (否则跑在管道里又看不见)。
  6. 面板路径不碰 subprocess (渲染/组装路径的红线)。
"""
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# ── 桩: 只提供 _capability_map 需要的读接口 ──────────────────────────
class _Reg:
    def __init__(self, source_plugin):
        self.source_plugin = source_plugin


class _SkillReg:
    def __init__(self, name):
        self.name = name


def _stub_pm(mcp=None, tools=None, llm=None, skills=(), memory=(), cli=None,
             activate_all_calls=None):
    class _PM:
        def discover(self, force=False):
            return {}

        def get_mcp_servers(self):
            return dict(mcp or {})

        def get_tools(self):
            return dict(tools or {})

        def get_llm_profiles(self):
            return dict(llm or {})

        def get_skill_providers(self):
            return list(skills)

        def get_memory_providers(self):
            return list(memory)

        def get_cli_commands(self):
            return dict(cli or {})

        def activate_all(self):  # 绝不该被能力探测调用
            if activate_all_calls is not None:
                activate_all_calls.append(1)
            raise AssertionError(
                "_capability_map 不得调 activate_all —— 会把用户关掉的插件重新点亮")

    return _PM()


@pytest.fixture()
def stub_pm(monkeypatch):
    """装一个假 plugin_manager; 返安装函数, 便于逐用例定制。"""
    import core.plugin_registry as pr

    def _install(**kwargs):
        pm = _stub_pm(**kwargs)
        monkeypatch.setattr(pr, "get_plugin_manager", lambda: pm)
        return pm

    return _install


# ── 1. 六个注册面 → 能力片段 ─────────────────────────────────────────
class TestCapabilityMap:
    def test_mcp_server_shows_plugin_and_server_name(self, stub_pm):
        from cli.plugin_picker import _capability_map

        stub_pm(mcp={
            "filesystem": _Reg("webserver_mcp"),
            "remotion-mcp": _Reg("remotion"),
        })
        caps = _capability_map()
        assert caps["webserver_mcp"] == ["MCP×1 (filesystem)"]
        assert caps["remotion"] == ["MCP×1 (remotion-mcp)"]

    def test_multiple_servers_aggregate_with_names(self, stub_pm):
        from cli.plugin_picker import _capability_map

        stub_pm(mcp={
            "a-mcp": _Reg("duo"),
            "b-mcp": _Reg("duo"),
        })
        assert _capability_map()["duo"] == ["MCP×2 (a-mcp, b-mcp)"]

    def test_tools_llm_skill_memory_cli_all_counted(self, stub_pm):
        from cli.plugin_picker import _capability_map

        def _cmd(_args):
            return None

        _cmd.__module__ = "xiaolei_plugin_demo"

        stub_pm(
            mcp={"d-mcp": _Reg("demo")},
            tools={"t1": _Reg("demo"), "t2": _Reg("demo")},
            llm={"deepseek-native": _Reg("demo")},
            skills=[_SkillReg("demo")],
            memory=[_Reg("demo")],
            cli={"demo": _cmd},
        )
        caps = _capability_map()["demo"]
        assert "MCP×1 (d-mcp)" in caps
        assert "工具×2" in caps
        assert "模型×1" in caps
        assert "技能目录×1" in caps
        assert "记忆×1" in caps
        assert "命令×1" in caps

    def test_plugin_manager_missing_is_swallowed(self, monkeypatch):
        """插件系统没起来 → 返回 {}, 面板照开 (能力只是增强)。"""
        import core.plugin_registry as pr
        from cli.plugin_picker import _capability_map

        def _boom():
            raise RuntimeError("plugin manager 未初始化")

        monkeypatch.setattr(pr, "get_plugin_manager", _boom)
        assert _capability_map() == {}

    def test_never_activates_plugins(self, stub_pm):
        """红线: 探测能力不许有副作用 (重新点亮用户关掉的插件)。"""
        from cli.plugin_picker import _capability_map

        calls = []
        stub_pm(mcp={"x-mcp": _Reg("x")}, activate_all_calls=calls)
        _capability_map()
        assert calls == []


# ── 2. 行渲染: 能力在描述之前 + 老行为不变 ───────────────────────────
class TestBuildRows:
    ENTRIES = [
        ("remotion", "1.0", "Remotion 视频渲染引擎 — 用 React 代码生成视频, 支持提示词→视频"),
        ("webserver_mcp", "1.0", "官方 MCP: server-filesystem (npx 真连, 读写指定目录)"),
        ("qwen", "1.0", "Qwen 提供商 (用户添加)"),
    ]

    def test_capability_precedes_description(self):
        """挂尾会被面板宽度截断 → 能力必须在描述之前。"""
        from cli.plugin_picker import _build_rows

        caps = {"remotion": ["MCP×1 (remotion-mcp)"],
                "webserver_mcp": ["MCP×1 (filesystem)"]}
        rows = _build_rows(self.ENTRIES, caps)
        remo = rows[0]
        assert "MCP×1 (remotion-mcp)" in remo
        assert remo.index("MCP×1 (remotion-mcp)") < remo.index("Remotion 视频渲染引擎")
        assert "MCP×1 (filesystem)" in rows[1]

    def test_plugin_without_capability_stays_plain(self):
        from cli.plugin_picker import _build_rows

        rows = _build_rows(self.ENTRIES, {"remotion": ["MCP×1 (remotion-mcp)"]})
        assert rows[2] == "qwen v1.0  Qwen 提供商 (用户添加)"
        assert "·" not in rows[2]

    def test_old_signature_unchanged(self):
        """`_build_rows(entries)` 必须还是老样子 (调用方/测试兼容)。"""
        from cli.plugin_picker import _build_rows

        assert _build_rows(self.ENTRIES) == [
            "remotion v1.0  Remotion 视频渲染引擎 — 用 React 代码生成视频, 支持提示词→",
            "webserver_mcp v1.0  官方 MCP: server-filesystem (npx 真连, 读写指定目",
            "qwen v1.0  Qwen 提供商 (用户添加)",
        ]

    def test_capability_is_searchable(self):
        """行同时是过滤源 → 打 "mcp" 能筛出挂 MCP 的插件。"""
        from cli.plugin_picker import _build_rows

        rows = _build_rows(self.ENTRIES, {"webserver_mcp": ["MCP×1 (filesystem)"]})
        assert [r for r in rows if "MCP×" in r] == [rows[1]]


# ── 3. 文本降级路径也显示能力 ────────────────────────────────────────
class TestTextFallback:
    def test_text_picker_prints_capability(self, stub_pm, monkeypatch, capsys, tmp_path):
        import cli.plugin_picker as pp

        stub_pm(mcp={"filesystem": _Reg("webserver_mcp")})
        monkeypatch.setattr(pp, "PLUGIN_STATE_PATH", tmp_path / "plugin_state.json")
        monkeypatch.setattr("builtins.input", lambda *a, **k: "q")

        pp._text_picker(
            [("webserver_mcp", "1.0", "官方 MCP: server-filesystem")],
            ["webserver_mcp"],
            set(),
        )
        out = capsys.readouterr().out
        assert "MCP×1 (filesystem)" in out, out

    def test_curses_picker_renders_capability(self, stub_pm, monkeypatch):
        """curses 路径传给 curses_checklist 的 items 里必须带能力。"""
        import cli.curses_ui as cu
        import cli.plugin_picker as pp

        stub_pm(mcp={"remotion-mcp": _Reg("remotion")})
        seen = {}

        def _fake_checklist(title, items, selected, **kwargs):
            seen["items"] = list(items)
            return selected

        monkeypatch.setattr(cu, "curses_checklist", _fake_checklist)
        pp._curses_picker(
            [("remotion", "1.0", "Remotion 视频渲染引擎")],
            ["remotion"],
            {"remotion"},
        )
        assert "MCP×1 (remotion-mcp)" in seen["items"][0]


# ── 4. 组装路径不碰子进程 ────────────────────────────────────────────
class TestNoSubprocess:
    def test_capability_map_never_spawns(self, stub_pm, monkeypatch):
        import cli.plugin_picker as pp

        stub_pm(mcp={"x-mcp": _Reg("x")}, tools={"t": _Reg("x")})

        def _boom(*a, **k):
            raise AssertionError("_capability_map 不得起子进程 (面板随时开关都要秒开)")

        monkeypatch.setattr(subprocess, "run", _boom)
        monkeypatch.setattr(subprocess, "Popen", _boom)
        assert pp._capability_map()["x"][0] == "MCP×1 (x-mcp)"
