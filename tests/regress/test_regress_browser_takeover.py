"""回归守卫：浏览器双向接管（2026-11-26，对标 OMB browser-live control）。

人鼠标键盘经白名单校验 → 注入 agent 浏览器；只在接管态注入；他人不能替还；断线归还。
真注入需 daemon，本测试只测协议/状态机（真机在单独验证节记录）。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.services.browser_takeover import parse_input, TakeoverManager
from core.services.human_lock import HumanLock
from core.services import human_lock as hl_mod

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def clean(monkeypatch):
    fresh = HumanLock()
    monkeypatch.setattr(hl_mod, "human_lock", fresh)
    # browser_takeover 在 import 时直接绑定了 human_lock，也要替换它
    monkeypatch.setattr("core.services.browser_takeover.human_lock", fresh)
    mgr = TakeoverManager()
    mgr._owner = ""
    return mgr


def test_parse_input_mouse():
    m = parse_input({"type": "input_mouse", "eventType": "mouseMoved", "x": 100, "y": 200,
                     "button": "none", "clickCount": 0, "modifiers": 0, "deltaX": 0, "deltaY": 0})
    assert m and m["action"] == "input_mouse" and m["x"] == 100


def test_parse_input_keyboard():
    m = parse_input({"type": "input_keyboard", "eventType": "keyDown", "key": "a", "code": "KeyA", "modifiers": 4})
    assert m and m["action"] == "input_keyboard" and m["key"] == "a" and m["code"] == "KeyA"


def test_parse_input_char():
    m = parse_input({"type": "input_keyboard", "eventType": "char", "text": "你好"})
    assert m and m["action"] == "keyboard" and m["subaction"] == "insertText"


def test_parse_input_navigate_https_only():
    m = parse_input({"type": "navigate", "url": "https://example.com"})
    assert m is not None and m["action"] == "navigate"  # daemon relay 动作名是 navigate，非 open
    assert parse_input({"type": "navigate", "url": "javascript:alert(1)"}) is None
    assert parse_input({"type": "navigate", "url": "file:///etc/passwd"}) is None


def test_parse_input_rejects_injection():
    # 绝不透传任意命令 / CDP 方法 / 越界坐标
    assert parse_input({"type": "execute_shell", "command": "rm -rf /"}) is None
    assert parse_input({"type": "input_mouse", "eventType": "mouseMoved", "x": 99999, "y": 0}) is None
    assert parse_input({"type": "input_mouse", "eventType": "hack", "x": 1, "y": 1}) is None
    assert parse_input({"type": "input_keyboard", "eventType": "keyDown", "key": "a", "modifiers": 99}) is None
    assert parse_input({"type": "input_keyboard", "eventType": "char", "text": "x" * 5000}) is None


def test_take_release_state_machine(clean):
    assert clean.status()["held"] is False
    s = clean.take("alice", "登录")
    assert s["held"] is True and s["owner"] == "alice" and s["reason"] == "登录"
    # 他人不能替还
    assert clean.release("bob")["held"] is True
    assert clean.release("alice")["held"] is False


def test_take_idempotent(clean):
    clean.take("alice", "第一次")
    import time
    before = hl_mod.human_lock.status()["since"]
    time.sleep(0.01)
    clean.take("alice", "第二次")
    assert hl_mod.human_lock.status()["since"] == before  # 幂等不重置计时


def test_inject_requires_take(clean, monkeypatch):
    monkeypatch.setattr("core.services.browser_takeover._relay", lambda port, cmd: True)
    monkeypatch.setattr("core.services.browser_takeover.stream_port", lambda: 12345)
    msg = {"type": "input_mouse", "eventType": "mouseMoved", "x": 10, "y": 10}
    assert clean.inject(msg) is False   # 未接管 → 拒绝
    clean.take("alice")
    assert clean.inject(msg) is True    # 接管态 → 注入


def test_ws_route_wired_and_no_cli_import():
    src = (ROOT / "api/routes/live.py").read_text(encoding="utf-8")
    ast.parse(src)
    assert '@router.websocket("/takeover/ws")' in src
    assert "takeover.inject(msg)" in src
    assert "from cli" not in src
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "live_router" in main_src


def test_frontend_takeover_wired():
    mod = (ROOT / "ui/omb/src/xlb/xlb-api.ts").read_text(encoding="utf-8")
    for m in ("takeoverStatus", "takeoverTake", "takeoverRelease", "useTakeoverWs"):
        assert m in mod
    assert "/api/live/takeover" in mod
    view = (ROOT / "ui/omb/src/xlb/xlb-views/LiveView.tsx").read_text(encoding="utf-8")
    assert "我来接管" in view and "还给他" in view
    assert "input_mouse" in view and "input_keyboard" in view
