"""回归守卫：computer_launch_app 必须验证窗口真的出现（2026-12-02）。

背景：真机演示里 agent 调 computer_launch_app('TextEdit') 返回「已打开」，
但屏幕上 0 个窗口（进程活着、无窗口），agent 随后 type_text 把字打到
了错误的焦点窗口。根因：open -a 只启动进程、不保证窗口。

本守卫锁住：
  1. 有可见窗口 → 成功，返回窗口数
  2. 0 窗口且兜底也无效 → isError=True，明确报「没有可见窗口」
  3. 0 窗口但 Cmd+N 兜底后出现 → 成功
  4. 工具描述里声明了窗口验证语义

不跑真实 GUI（会动用户鼠标）——用 monkeypatch 模拟窗口列表与子进程。
"""
from __future__ import annotations

import ast
import importlib.util
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "computer-mcp" / "server.py"


def _load_server():
    # 系统 python3 没有 pyautogui/Quartz（在 .venv 里）；测试只验证逻辑，
    # 用轻量 stub 顶替这些 GUI 依赖，避免全套测试因环境差异报错。
    if "pyautogui" not in sys.modules:
        try:
            import pyautogui  # noqa: F401
        except ImportError:
            gui = types.ModuleType("pyautogui")
            gui.FAILSAFE = True
            gui.PAUSE = 0
            for fn in ("click", "doubleClick", "rightClick", "moveTo", "dragTo",
                       "scroll", "write", "press", "hotkey", "screenshot"):
                setattr(gui, fn, lambda *a, **k: None)
            sys.modules["pyautogui"] = gui
    spec = importlib.util.spec_from_file_location("computer_mcp_server_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def srv(monkeypatch):
    mod = _load_server()
    # 所有场景都不真起进程、不动鼠标
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": 0})())
    monkeypatch.setattr(mod.pyautogui, "hotkey", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_activate_app", lambda name: True)
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return mod


def test_launch_app_success_with_window(srv, monkeypatch):
    """有可见窗口 → 成功并返回窗口数。"""
    monkeypatch.setattr(srv, "_app_window_count", lambda name: 2)
    r = srv.call_tool("computer_launch_app", {"name": "TextEdit"})
    assert not r.get("isError")
    assert "2" in r["content"][0]["text"]
    assert "TextEdit" in r["content"][0]["text"]


def test_launch_app_no_window_is_error(srv, monkeypatch):
    """0 窗口且兜底无效 → isError=True，明确报没有可见窗口。"""
    monkeypatch.setattr(srv, "_app_window_count", lambda name: 0)
    r = srv.call_tool("computer_launch_app", {"name": "WeChat"})
    assert r.get("isError") is True
    text = r["content"][0]["text"]
    assert "0 窗口" in text or "没有可见窗口" in text
    assert "type_text" not in text or "不要" in text  # 不让 agent 继续盲打


def test_launch_app_cmd_n_fallback_succeeds(srv, monkeypatch):
    """起初 0 窗口、Cmd+N 兜底后出现 → 成功。"""
    counts = iter([0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1])  # 轮询 12 次 0，兜底后 1
    monkeypatch.setattr(srv, "_app_window_count", lambda name: next(counts))
    r = srv.call_tool("computer_launch_app", {"name": "TextEdit"})
    assert not r.get("isError")
    assert "1" in r["content"][0]["text"]


def test_launch_app_unknown_window_state_is_soft(srv, monkeypatch):
    """窗口列表不可用（-1）→ 软提示，不报硬失败。"""
    monkeypatch.setattr(srv, "_app_window_count", lambda name: -1)
    r = srv.call_tool("computer_launch_app", {"name": "Safari"})
    assert not r.get("isError")
    assert "无法验证" in r["content"][0]["text"]


def test_tool_description_mentions_window_verification():
    """工具描述声明窗口验证语义 —— agent 能据此判断 0 窗口时别打字。"""
    src = SERVER.read_text(encoding="utf-8")
    assert "可见窗口" in src
    assert "0 窗口" in src
    ast.parse(src)
