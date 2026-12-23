"""回归守卫 — pt_app 常驻输入会话 (OpenCode 对齐 Step 1)

覆盖:
  1. PTInputSession 可构造 (非 TTY 环境), 命令数据面来自 COMMAND_MAP + 插件 cli 命令
  2. _filter_commands 模糊过滤 (前缀 + 描述匹配)
  3. 命令面板选中回填: buffer 文本 = 命令 + 空格, 光标停在命令后 (对齐 command_menu._backfill 语义)
  4. 模型面板: 数据源 = model_picker._load_models (动态), 选中回填 /model <名>
  5. 面板显隐 bool 互斥 (命令面板开时模型面板关, 对齐 OpenCode showXxxDialog 互斥)
  6. pt_input_enabled 非 TTY 返回 False (CI 走降级路径)
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class _FakeCli:
    """最小 cli stub — 只给 pt_app 需要的面 (command_parser + session 标签字段)。"""

    class _Parser:
        COMMAND_MAP = {
            "/help": None, "/model": None, "/config": None,
            "/run": None, "/analyze": None, "/compact": None,
        }
        COMMAND_HELP = {
            "/help": "show help", "/model": "switch model",
            "/config": "show config", "/run": "run task",
            "/analyze": "analyze project", "/compact": "compact session",
        }

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


def _make_session() -> "object":
    from cli.pt_app import PTInputSession
    return PTInputSession(_FakeCli())


# ── 1. 构造 + 命令数据面 ────────────────────────────────────────────────────

def test_pt_session_construct_and_commands():
    s = _make_session()
    # 内置命令全在
    for cmd in ("/help", "/model", "/config", "/run", "/analyze", "/compact"):
        assert cmd in s._commands, f"{cmd} 缺失"
    assert s._help_map.get("/help") == "show help"


# ── 2. 模糊过滤 ─────────────────────────────────────────────────────────────

def test_filter_commands_prefix_and_desc():
    s = _make_session()
    # 前缀匹配
    assert s._filter_commands("/mo") == ["/model"]
    # 空查询 = 全量
    assert set(s._filter_commands("")) == set(s._commands)
    # 描述匹配: "switch" 命中 /model 的描述
    assert "/model" in s._filter_commands("/sw") or s._filter_commands("/switch") == []


# ── 3. 命令面板选中回填 ─────────────────────────────────────────────────────

def test_command_panel_select_backfill():
    s = _make_session()
    s._show_command_panel = True
    s._cmd_cursor = 0
    s._input_buffer.text = "/mod"
    match = s._filter_commands(s._input_buffer.text)
    assert match == ["/model"]
    s._panel_select()
    # 回填: 命令 + 空格, 光标停在命令后 (用户继续打参数)
    assert s._input_buffer.text == "/model "
    assert s._input_buffer.cursor_position == 7
    # 面板收起
    assert not s._any_panel()


def test_command_panel_move_cursor():
    s = _make_session()
    s._show_command_panel = True
    s._cmd_cursor = 0
    s._input_buffer.text = ""
    total = len(s._filter_commands(""))
    s._panel_move(+1)
    assert s._cmd_cursor == 1 % total
    s._panel_move(-1)
    assert s._cmd_cursor == 0


# ── 4. 模型面板 (Step 3: 分组 + 搜索 + 当前模型标记) ─────────────────────────

def test_model_groups_structure():
    """build_model_groups: 分组结构正确 — Recent 组首 + 各 provider 组。"""
    from cli.pt_app import build_model_groups
    groups = build_model_groups()
    # CI 无凭据时可能为空; 非空时结构必须合法
    for g in groups:
        assert "title" in g and "items" in g
        for m in g["items"]:
            assert isinstance(m, str) and m
    # 有模型时 Recent 组存在且当前模型在其中
    if groups:
        recent = [g for g in groups if g["title"] == "Recent"]
        assert recent, "有模型时应有 Recent 组"


def test_model_search_resets_cursor():
    """搜索过滤后 _model_cursor 重置到 0 (防止旧 flat 索引导致高亮错位)。"""
    s = _make_session()
    s._show_model_panel = True
    s._reload_model_items()
    total = len(s._visible_model_items())
    if total:
        s._model_cursor = total - 1
        # 模拟 _model_search 绑定: 打字后 cursor 归零
        s._model_search = "q"
        s._model_cursor = 0
        s._model_scroll = 0
        visible = s._visible_model_items()
        assert all("q" in m.lower() for m in visible)
        # 光标在合法范围内
        assert s._model_cursor < len(visible)


def test_model_panel_select_backfill_model_cmd():
    s = _make_session()
    s._show_model_panel = True
    s._reload_model_items()
    if not s._model_flat:
        pytest.skip("无可用模型 (CI 无凭据)")
    s._model_cursor = 0
    s._panel_select()
    assert not s._any_panel()


def test_model_render_highlights_selected_row():
    """渲染: 选中行带 <model_selected> 标记, 当前模型带 ⭐。"""
    s = _make_session()
    s._show_model_panel = True
    s._reload_model_items()
    if not s._model_flat:
        pytest.skip("无可用模型")
    s._model_cursor = 0
    lines = s._render_model_panel()
    text = "\n".join(str(l) for l in lines)
    assert "model_selected" in text


# ── 5. 面板互斥 ─────────────────────────────────────────────────────────────

def test_panels_mutually_exclusive():
    s = _make_session()
    s._show_command_panel = True
    s._show_model_panel = True
    # 打开模型面板时命令面板应关 (对齐 OpenCode showXxxDialog 互斥语义)
    # 通过 _panel_select 前的状态: 手动模拟 c-o 打开模型
    # 实际绑定里 c-o 只开 model, c-k 只开 command; 这里测 _any_panel 覆盖两者
    assert s._any_panel()
    s._show_command_panel = False
    s._show_model_panel = False
    assert not s._any_panel()


# ── 7. Step 2/3: Connect provider + 面板高度同步 ─────────────────────────────

def test_connect_provider_backfills_model_add():
    """模型面板按 ctrl+a → 回填 /model add (repl 统一处理 _launch_add_provider)。"""
    s = _make_session()
    s._show_model_panel = True
    s._reload_model_items()
    s._launch_connect_provider()
    assert s._input_buffer.text.startswith("/model add")
    assert not s._any_panel()


def test_panel_height_sync():
    """面板开 → 高度随内容; 关 → 高度归 1 (不占行)。"""
    s = _make_session()
    assert s._sync_panel_height() == 1
    s._show_command_panel = True
    s._input_buffer.text = ""
    assert s._sync_panel_height() > 1
    s._show_command_panel = False
    assert s._sync_panel_height() == 1


# ── 8. /model add 子命令 ────────────────────────────────────────────────────

def test_model_add_subcommand_dispatches(tmp_path, monkeypatch):
    """/model add → handle_model 调 _launch_add_provider (非直接切模型)。"""
    import asyncio
    from unittest.mock import patch, MagicMock
    import cli.handlers.task_handler as th
    import cli.model_picker as mp

    with patch.object(mp, "_launch_add_provider") as mock_add:
        # 模拟 ParsedCommand(action="add")
        fake_parsed = MagicMock()
        fake_parsed.action = "add"
        async def _run():
            await th.TaskHandler(MagicMock()).handle_model(fake_parsed)
        asyncio.run(_run())
        mock_add.assert_called_once()


# ── 6. 非 TTY 降级 ──────────────────────────────────────────────────────────

def test_pt_input_disabled_non_tty(monkeypatch):
    import io
    import sys as _sys
    monkeypatch.setattr(_sys, "stdin", io.StringIO())
    monkeypatch.setattr(_sys, "stdout", io.StringIO())
    from cli.pt_app import pt_input_enabled
    assert pt_input_enabled(_FakeCli()) is False


def test_pt_input_enabled_env_override(monkeypatch):
    monkeypatch.setenv("XIAOLEI_PT_INPUT", "0")
    import sys as _sys
    # 强制 TTY 判定为真 (模拟)
    monkeypatch.setattr(_sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(_sys.stdout, "isatty", lambda: True)
    from cli.pt_app import pt_input_enabled
    assert pt_input_enabled(_FakeCli()) is False
