"""回归守卫: /qa 质检门运行时开关（2026-12-08）。

覆盖:
- CommandType.QA_GATE / COMMAND_MAP / COMMAND_HELP / 面板 System 分组登记
- handle_qa 各子命令对 os.environ 的运行时修改（off/on/old/new/skip/status）
- 运行时改 env 立即被 _quality_gate_enabled() / independent_qa_enabled() 看到（不缓存）
- /qa skip 一次性标记：run_react 入口消费 env → ctx 标记 → 本轮门关 → 下轮恢复
"""
import contextlib
import os
from types import SimpleNamespace

import pytest


@contextlib.contextmanager
def _env(**kwargs):
    old = {}
    for k, v in kwargs.items():
        old[k] = os.environ.get(k)
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _cmd(action="", remaining=""):
    return SimpleNamespace(action=action, remaining=remaining, params={})


# ── 1. 命令登记 ───────────────────────────────────────────────

def test_qa_registered_in_command_map():
    from cli.command_parser import CommandParser, CommandType
    assert CommandParser.COMMAND_MAP["/qa"] is CommandType.QA_GATE
    assert "/qa" in CommandParser.COMMAND_HELP


def test_qa_parses_subcommand_into_action():
    from cli.command_parser import CommandParser, CommandType
    p = CommandParser().parse("/qa off")
    assert p.is_command is True
    assert p.command_type is CommandType.QA_GATE
    assert p.action == "off"


def test_qa_in_system_panel_group():
    from cli.command_panel import CATEGORY_GROUPS
    system = [cmds for name, cmds in CATEGORY_GROUPS if "System" in name]
    assert system and "/qa" in system[0]


def test_qa_dispatched_in_handler_map():
    """源码级守卫: enhanced_cli 的 handler_map 必须含 QA_GATE 且指向 handle_qa。"""
    import inspect
    import cli.enhanced_cli as ec
    src = inspect.getsource(ec)
    assert "CommandType.QA_GATE" in src
    assert "handle_qa(parsed_cmd" in src


# ── 2. 子命令 → env ────────────────────────────────────────────

def test_qa_off_on_toggle_env(monkeypatch):
    from cli.handlers.qa_handler import handle_qa
    with _env(XIAOLEI_QUALITY_GATE=None):
        handle_qa(_cmd("off"), None)
        assert os.environ["XIAOLEI_QUALITY_GATE"] == "0"
        handle_qa(_cmd("on"), None)
        assert os.environ["XIAOLEI_QUALITY_GATE"] == "1"


def test_qa_old_new_toggle_env(monkeypatch):
    from cli.handlers.qa_handler import handle_qa
    with _env(XIAOLEI_INDEPENDENT_QA=None):
        handle_qa(_cmd("old"), None)
        assert os.environ["XIAOLEI_INDEPENDENT_QA"] == "0"
        handle_qa(_cmd("new"), None)
        assert os.environ["XIAOLEI_INDEPENDENT_QA"] == "1"


def test_qa_skip_sets_one_shot_env():
    from cli.handlers.qa_handler import handle_qa
    with _env(XIAOLEI_QA_SKIP_ONCE=None):
        handle_qa(_cmd("skip"), None)
        assert os.environ["XIAOLEI_QA_SKIP_ONCE"] == "1"


def test_qa_unknown_subcommand_no_env_change(capsys):
    from cli.handlers.qa_handler import handle_qa
    with _env(XIAOLEI_QUALITY_GATE=None):
        handle_qa(_cmd("bogus"), None)
        assert "XIAOLEI_QUALITY_GATE" not in os.environ
    out = capsys.readouterr().out
    assert "未知子命令" in out


# ── 3. 运行时 env 立即生效（无缓存）────────────────────────────

def test_runtime_env_takes_effect_immediately():
    from core.multi_agent_v2.agents.react_core import _quality_gate_enabled
    from core.multi_agent_v2.agents.quality_agent import independent_qa_enabled
    # 非测试模式基线（避免 XIAOLEI_TEST_MODE 干扰）
    with _env(XIAOLEI_TEST_MODE="", XIAOLEI_QUALITY_GATE=None,
              XIAOLEI_INDEPENDENT_QA=None):
        # 2026-12-13 默认关：基线（未设置）→ 关
        assert _quality_gate_enabled() is False
        os.environ["XIAOLEI_QUALITY_GATE"] = "0"
        assert _quality_gate_enabled() is False   # 运行时改 env 立即生效
        os.environ["XIAOLEI_QUALITY_GATE"] = "1"
        assert _quality_gate_enabled() is True
        assert independent_qa_enabled() is True
        os.environ["XIAOLEI_INDEPENDENT_QA"] = "0"
        assert independent_qa_enabled() is False


# ── 4. /qa skip 一次性语义 ─────────────────────────────────────

def test_skip_marker_consumed_into_ctx_flag():
    """run_react 入口消费 env → ctx._quality_gate_skip_this_run=True；env 复位。"""
    import inspect
    from core.multi_agent_v2.agents import react_core
    src = inspect.getsource(react_core.run_react)
    assert 'os.environ.pop("XIAOLEI_QA_SKIP_ONCE"' in src
    assert "ctx._quality_gate_skip_this_run = True" in src


def test_gate_honors_ctx_skip_flag():
    """持标记的 ctx 让 _quality_gate_enabled() 返回 False，即便 env 说开。"""
    from core.multi_agent_v2.agents import react_core
    ctx = SimpleNamespace(_quality_gate_skip_this_run=True)
    tok = react_core._ACTIVE_RUN_CTX.set(ctx)
    try:
        with _env(XIAOLEI_QUALITY_GATE="1", XIAOLEI_TEST_MODE=""):
            assert react_core._quality_gate_enabled() is False
    finally:
        react_core._ACTIVE_RUN_CTX.reset(tok)


def test_gate_without_skip_flag_normal():
    """无标记的 ctx 不影响门判定。"""
    from core.multi_agent_v2.agents import react_core
    ctx = SimpleNamespace(_quality_gate_skip_this_run=False)
    tok = react_core._ACTIVE_RUN_CTX.set(ctx)
    try:
        with _env(XIAOLEI_QUALITY_GATE="1", XIAOLEI_TEST_MODE=""):
            assert react_core._quality_gate_enabled() is True
    finally:
        react_core._ACTIVE_RUN_CTX.reset(tok)
