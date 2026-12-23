"""回归守卫: /mcp 两级 TUI 面板 (2026-10-22).

用户定调: 裸 /mcp (及 /mcp tui) 打开 curses 两级面板 —
  一级: 列 MCP server (上下键 + / 过滤 + Enter 进详情)
  二级: 对选中 server 做 开(smart_connect) / 关(disconnect+撤插件) / 删(删任何来源)
引擎复用 cli/curses_ui.py (curses_single_select), 与 /plugin、/model 同款。
非 TTY 降级编号文本。

守卫锁定:
  1. 面板入口存在 (cli/mcp_picker.py + handler.mcp_tui + dispatcher "tui")
  2. 一级/二级 都走 curses_single_select (复用引擎, 不自造 termios)
  3. 开/关/删 三动作语义: open→smart_connect, close→disconnect+deactivate,
     delete→删任何来源 (user 删目录, bundled 撤活单例)
  4. 裸 /mcp 直接进面板 (不再只打印 help)
"""
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PICKER = _REPO_ROOT / "cli" / "mcp_picker.py"
_HANDLER = _REPO_ROOT / "cli" / "handlers" / "mcp_handler.py"


class TestPanelEntryExists:
    """面板模块 + handler 接线存在。"""

    def test_mcp_picker_module_exists(self):
        assert _PICKER.exists(), "cli/mcp_picker.py (两级 TUI 面板) 应存在"

    def test_handler_has_mcp_tui(self):
        src = _HANDLER.read_text(encoding="utf-8")
        assert "def mcp_tui" in src, "McpHandler.mcp_tui 应存在"
        assert '"tui": self.mcp_tui' in src, "dispatcher 应注册 tui 子命令"

    def test_bare_mcp_opens_panel_not_help(self):
        """裸 /mcp (无子命令) 应进面板, 不再只打印 help。"""
        src = _HANDLER.read_text(encoding="utf-8")
        m = __import__("re").search(
            r"if not action:\s*\n\s*await self\.mcp_tui", src)
        assert m, "handle_mcp 应有裸 /mcp 分支进 TUI 面板"


class TestReusesCursesEngine:
    """一级/二级 都复用 cli/curses_ui 引擎, 不自造 termios 读键。"""

    def test_uses_curses_single_select(self):
        src = _PICKER.read_text(encoding="utf-8")
        assert "curses_single_select" in src, (
            "一级/二级面板应复用 cli/curses_ui.curses_single_select"
        )
        assert "termios" not in src, "面板不应自造 termios 读键 (复用引擎)"

    def test_has_search_filter(self):
        """一级面板应支持 / 打字过滤 (searchable)。"""
        src = _PICKER.read_text(encoding="utf-8")
        assert "searchable=True" in src, "一级 server 列表应支持 / 过滤"

    def test_no_invalid_kwargs_to_curses_single_select(self):
        """curses_single_select 只接受 title/items/default_index/cancel_label/searchable。

        2026-10-22 实测 bug: 曾误传 search_labels (= curses_checklist/radiolist 的参数),
        运行时 'unexpected keyword argument' 降级文本, 而静态守卫查不出。
        用 inspect 核对真实签名, 扫 mcp_picker 里每个 curses_single_select 调用的 kwargs。
        """
        import inspect
        import re
        from cli.curses_ui import curses_single_select

        sig = inspect.signature(curses_single_select)
        valid = set(sig.parameters)
        src = _PICKER.read_text(encoding="utf-8")
        for m in re.finditer(r"curses_single_select\(([^)]*)\)", src, re.S):
            kwargs = set(re.findall(r"(\w+)\s*=", m.group(1)))
            bad = kwargs - valid
            assert not bad, (
                f"curses_single_select 调用传了非法 kwarg {sorted(bad)} "
                f"(真实签名: {sorted(valid)})"
            )

    def test_no_dead_imports_in_action_functions(self):
        """_action_* 函数里的 `from X import Y` 的 Y 必须真在 X 里。

        2026-10-23 实测 bug: _action_open 第一行 import 了不存在的模块级
        _authorized_smart_connect (那是 McpHandler 的方法, 非模块函数) →
        ImportError 被 run_mcp_tui 外层 except 吞掉 → 面板点"开启"完全没反应。
        用 AST 扫 mcp_picker 所有 import, 逐个 importlib 验证目标名存在。
        """
        import ast
        import importlib
        src = _PICKER.read_text(encoding="utf-8")
        tree = ast.parse(src)
        checked = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            if not node.module or node.module.startswith(("cli", "core")):
                continue
            mod = importlib.import_module(node.module)
            for alias in node.names:
                if alias.name == "*":
                    continue
                assert hasattr(mod, alias.name), (
                    f"mcp_picker 死 import: from {node.module} import {alias.name} "
                    f"在 {node.module} 里不存在 (运行时 ImportError)"
                )
                checked += 1
        assert checked > 0, "守卫应扫到 mcp_picker 里的 from-import"


class TestActionSemantics:
    """开/关/删 三动作语义锁定 (防退化成纯连接/断开无撤插件)。"""

    def test_open_uses_smart_connect_with_permission_gate(self):
        src = _PICKER.read_text(encoding="utf-8")
        assert "_mcp_connect_authorized" in src, "open 应过 mcp_server_access 权限闸"
        assert "smart_connect" in src, "open 应走 smart_connect"

    def test_close_disconnects_and_deactivates_plugin(self):
        """关 = 断开 + 撤出插件 (pm.deactivate source_plugin)。"""
        src = _PICKER.read_text(encoding="utf-8")
        assert "disconnect_server" in src, "close 应断开连接"
        assert "deactivate" in src, "close 应撤出插件注册面"

    def test_delete_any_source(self):
        """删 = 删任何来源 (user 删目录, bundled 撤活单例)。"""
        src = _PICKER.read_text(encoding="utf-8")
        assert "shutil.rmtree" in src, "删 user 插件应 rmtree 插件目录"
        assert "bundled" in src, "删 bundled 应识别来源并撤活单例 (不删仓库文件)"


class TestDetailPanelActions:
    """二级面板四个动作: 开/关/删/返回。"""

    def test_detail_actions_defined(self):
        src = _PICKER.read_text(encoding="utf-8")
        for action in ("open", "close", "delete", "back"):
            assert f'"{action}"' in src, f"二级面板应定义 {action} 动作"
