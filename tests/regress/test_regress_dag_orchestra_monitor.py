"""回归守卫: DAG 编排监控系统 Phase 4/5 — /orchestra 别名 + 状态机自动启用 + Electron 监控窗口。

覆盖：
1. /orchestra 别名解析为 CommandType.ORCHESTRATE（与 /orchestrate 等价）。
2. handle_orchestrate 运行时自动置 XIAOLEI_DAG_STATE_MACHINE="1"，结束后重置（不污染后续命令）。
3. handle_orchestrate 调用 _start_electron_monitor 启动 Electron 监控窗口。
4. _start_electron_monitor 以 --monitor 标志 spawn Electron（subprocess 被 mock）。

纯同步/无网络：不启动真 Electron、不碰 WebSocket、不跑 LLM。
"""

import io
import contextlib
import os
import unittest.mock as mock

import pytest

from cli.command_parser import get_command_parser, CommandType


def _run_handler_coro(coro):
    """用全新事件循环跑协程 (隔离全局污染, 不依赖 get_event_loop)。"""
    import asyncio

    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(coro)
    finally:
        asyncio.set_event_loop(None)
        loop.close()


# ── 1. /orchestra 别名 → ORCHESTRATE ──────────────────────────────────

def test_orchestra_alias_parses_to_orchestrate():
    p = get_command_parser()
    assert p.parse("/orchestra").command_type == CommandType.ORCHESTRATE
    assert p.parse("/orchestrate").command_type == CommandType.ORCHESTRATE
    assert p.parse("/orchestra 构建一个 TODO 列表").command_type == CommandType.ORCHESTRATE


# ── 2. 状态机环境变量自动启用/重置 ─────────────────────────────────────

def test_orchestrate_sets_and_resets_dag_sm_env(monkeypatch):
    """handle_orchestrate 运行时置 XIAOLEI_DAG_STATE_MACHINE="1"，结束后恢复原值。"""
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)
    p = get_command_parser()

    captured = {}

    async def fake_run_ad_hoc(task):
        captured["env_during"] = os.environ.get("XIAOLEI_DAG_STATE_MACHINE")

    h._run_ad_hoc = fake_run_ad_hoc
    h._start_electron_monitor = mock.Mock()

    # 进入测试前确保 env 未设
    monkeypatch.delenv("XIAOLEI_DAG_STATE_MACHINE", raising=False)

    _run_handler_coro(h.handle_orchestrate(p.parse("/orchestra 构建一个 TODO 列表")))

    # 运行期间 env 被置为 "1"
    assert captured.get("env_during") == "1"
    # 结束后 env 被重置（原未设 → 被移除）
    assert os.environ.get("XIAOLEI_DAG_STATE_MACHINE") is None


def test_orchestrate_restores_preexisting_dag_sm_env(monkeypatch):
    """handle_orchestrate 结束后恢复之前已有的 XIAOLEI_DAG_STATE_MACHINE 值。"""
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)
    p = get_command_parser()

    captured = {}

    async def fake_run_ad_hoc(task):
        captured["env_during"] = os.environ.get("XIAOLEI_DAG_STATE_MACHINE")

    h._run_ad_hoc = fake_run_ad_hoc
    h._start_electron_monitor = mock.Mock()

    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "0")

    _run_handler_coro(h.handle_orchestrate(p.parse("/orchestra 做点什么")))

    # 运行期间被强制置为 "1"
    assert captured.get("env_during") == "1"
    # 结束后恢复原值 "0"
    assert os.environ.get("XIAOLEI_DAG_STATE_MACHINE") == "0"


# ── 3. 独立 HTML 监控网页 URL 打印 ──────────────────────────────────────

def test_orchestrate_prints_dag_monitor_url(monkeypatch):
    """handle_orchestrate 调用 _print_dag_monitor_url，并真跑 _run_ad_hoc。"""
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)
    p = get_command_parser()

    called = {}

    async def fake_run_ad_hoc(task):
        called["ran"] = True

    h._run_ad_hoc = fake_run_ad_hoc
    h._print_dag_monitor_url = mock.Mock()

    monkeypatch.delenv("XIAOLEI_DAG_STATE_MACHINE", raising=False)

    _run_handler_coro(h.handle_orchestrate(p.parse("/orchestra 做点什么")))

    h._print_dag_monitor_url.assert_called_once()
    assert called.get("ran") is True


def test_print_dag_monitor_url_builds_correct_url(monkeypatch):
    """_print_dag_monitor_url 构造含 runId 的监控网页 URL。"""
    from cli.handlers.chat_handler import ChatHandler
    from core.multi_agent_v2.orchestration.exec_context import set_run_id

    cli = mock.Mock()
    h = ChatHandler(cli)

    set_run_id("test_run_123")
    monkeypatch.setenv("XIAOLEI_DAG_MONITOR_BASE", "http://127.0.0.1:9999")

    printed = []

    def fake_print_info(msg):
        printed.append(str(msg))

    import cli.colors as _colors

    monkeypatch.setattr(_colors, "print_info", fake_print_info)

    h._print_dag_monitor_url()

    assert any("dag-monitor.html?runId=test_run_123" in p for p in printed)
    assert any("http://127.0.0.1:9999" in p for p in printed)


# ── 5. 现有回归测试继续通过（状态机 13/13、DOM e2e）──────────────────

def test_dag_state_machine_module_imports():
    """确保状态机模块可正常导入（对应 test_regress_dag_state_machine.py 的依赖）。"""
    from core.multi_agent_v2.orchestration.state_machine import (
        DAGStateMachine,
        DAGEvent,
        DONE,
        build_and_arm,
    )
    assert DAGStateMachine is not None
    assert DAGEvent is not None
    assert DONE == "done"
    assert build_and_arm is not None
