# tests/regress/test_regress_ui_command_catalog.py
"""回归守卫: 全量命令目录端点（2026-10-26 OMB 质感 批 B, 单源 = CLI）。

session_adapter.ui_commands_catalog（GET /api/extensions/ui-commands-catalog）是前端
⌘K 全面命令面板的数据源: 懒导入 cli.command_panel.get_category_groups（含动态 🔌
Plugins 组）+ cli.command_parser.CommandParser.COMMAND_HELP, 每命令标 executable
（= 现有 UI_COMMANDS 的 name, headless 可执行）+ example（= UI_COMMANDS 的参数示例,
CLI 目录无例时为空）+ engine（LLM 任务类, UI-only 行才有此键）。

锁 4 条:
1. 结构: 返回 groups, 每分组 title + commands, 每命令 {name, desc, executable};
2. 可执行性标注: UI_COMMANDS 的 name 标 executable=True（2026-10-26 批 C: 原
   REPL-only 的 run/smart/recall/sessions/profile/ledger 已 headless 化并纳入
   UI_COMMANDS, 不再是 False）; UI-only 的 wf/switch 并入目录;
3. 不顶层 import cli（AST 锁: 防拖 termios/tty/rich 进服务启动路径）;
4. 懒导入兜底: cli 不可用时返回空 groups + note, 不抛 500。
"""

import ast
import sys
from pathlib import Path

from api.routes import session_adapter

_ADAPTER = Path(__file__).resolve().parents[2] / "api" / "routes" / "session_adapter.py"


def _flat_commands():
    res = session_adapter.ui_commands_catalog()
    return {r["name"]: r for g in res["groups"] for r in g["commands"]}


def test_catalog_structure():
    res = session_adapter.ui_commands_catalog()
    assert res["groups"], "命令目录为空"
    for g in res["groups"]:
        assert g["title"], "分组缺 title"
        for c in g["commands"]:
            assert c["name"] and isinstance(c["executable"], bool) and "desc" in c, c


def test_executable_flags_match_ui_commands():
    cmds = _flat_commands()
    # UI_COMMANDS 全集标 executable（2026-10-26 批 C: 含原 REPL-only 的
    # run/smart/recall/sessions/profile/ledger, 均已 headless 化）
    for c in session_adapter.UI_COMMANDS:
        assert cmds.get(c["name"], {}).get("executable") is True, f"{c['name']} 应可执行"
    # 批 C headless 化的 6 条原 REPL-only 命令必须出现在目录且可执行
    for headless in ("run", "smart", "recall", "sessions", "profile", "ledger"):
        assert cmds.get(headless, {}).get("executable") is True, f"/{headless} 批 C 已 headless 化"


def test_wf_ui_only_in_catalog():
    cmds = _flat_commands()
    # /wf headless 可执行但 CLI 无对应 → 必须并入目录（否则面板丢项）
    assert "wf" in cmds and cmds["wf"]["executable"] is True


def test_no_top_level_cli_import():
    """cli 模块顶层 import 会拖 termios/tty/rich 进服务启动 — 必须只在端点内导入。"""
    tree = ast.parse(_ADAPTER.read_text(encoding="utf-8"))
    top_cli = []
    for node in tree.body:  # 仅模块顶层
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("cli"):
            top_cli.append(node.module)
        elif isinstance(node, ast.Import):
            top_cli += [a.name for a in node.names if a.name.startswith("cli")]
    assert not top_cli, f"session_adapter 顶层 import 了 cli（应懒导入）: {top_cli}"


class _Boom:
    """任何属性访问都抛 ImportError, 模拟 cli 不可用。"""

    def __getattr__(self, name):
        raise ImportError(f"cli blocked: {name}")


def test_lazy_import_fallback_returns_empty(monkeypatch):
    monkeypatch.setitem(sys.modules, "cli", _Boom())
    monkeypatch.setitem(sys.modules, "cli.command_panel", _Boom())
    res = session_adapter.ui_commands_catalog()
    assert res["groups"] == []
    assert res.get("note"), "cli 不可用应带 note 提示, 不静默"


def _orch_factories():
    return {c["name"]: c["fn"] for c in session_adapter.UI_COMMANDS
            if c["name"] in ("orchestrate", "agents")}


def test_orchestrate_commands_return_orch_tuple():
    """2026-10-27 批 D: /orchestrate /agents 必须走 JS 多 Agent 编排引擎, 不是单 Agent ReAct。
    契约: ('__orchestrate__', task_text, forced_pattern)。"""
    fns = _orch_factories()
    assert set(fns) == {"orchestrate", "agents"}, "编排命令未全部注册进 UI_COMMANDS"
    # 普通任务描述 → 无强制模式
    out = fns["orchestrate"]({}, "修复登录页的 3 个 bug")
    assert out == ("__orchestrate__", "修复登录页的 3 个 bug", ""), out
    # 强制模式解析: 1-10 编号前缀（与 CLI handle_orchestrate docstring 对齐）
    assert fns["orchestrate"]({}, "1 全量扫描 50 个文件") == ("__orchestrate__", "全量扫描 50 个文件", "1")
    assert fns["orchestrate"]({}, "3 抓取→解析→入库")[2] == "3"
    assert fns["orchestrate"]({}, "11 越界编号前缀")[2] == "", "11 超出 1-10 不应视为强制模式"
    assert fns["orchestrate"]({}, "team 写一个 CLI 工具") == ("__orchestrate__", "team 写一个 CLI 工具", "")
    # 无参 / 空参 → 用法提示（普通字符串, 不是元组）, 不抛
    assert isinstance(fns["orchestrate"]({}, ""), str) and "需要任务文本" in fns["orchestrate"]({}, "")


def test_orchestrate_not_registered_as_plain_engine():
    """orchestrate/agents 不得被标成 LLM 引擎任务（engine: LLM）—— 它们是真编排。"""
    for c in session_adapter.UI_COMMANDS:
        if c["name"] in ("orchestrate", "agents"):
            assert c.get("engine") != "LLM", f"/{c['name']} 误标为 LLM 引擎任务"
            assert c["fn"]({},"x")[0] == "__orchestrate__"


def test_known_command_names_autodispatch_set():
    """2026-10-27: /cmd 消息即使命未带 slash 标记也自动分派 —— 名集合必须含编排命令。"""
    names = session_adapter._UI_COMMAND_NAMES
    for n in ("orchestrate", "agents", "run", "task", "smart"):
        assert n in names, f"/{n} 缺自动识别名集合"
    # 集合与 UI_COMMANDS 同源, 无悬空名
    assert names == {c["name"] for c in session_adapter.UI_COMMANDS}
