"""回归守卫：静默窗口工具（2026-12-02）。

computer_window_list / computer_window_screenshot / computer_a11y_snapshot /
computer_a11y_act —— 选定窗口、不抢前台的观察与语义操作。

真机实测结论（见 Hermes 2026-12-02 分支修复记录）：
  - 静默截图（agent-desktop screenshot --window-id）可用，不激活窗口
  - a11y snapshot/click 只对暴露无障碍树的窗口成立；备忘录等原生应用不可用
  - CGEventPostToPid 对后台窗口无效（系统丢弃）
工具层必须：把不可用场景明确报错，不假装成功。

本守卫用 mock 验证协议逻辑，不跑真实 GUI。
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
    spec = importlib.util.spec_from_file_location("computer_mcp_silent_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def srv(monkeypatch):
    mod = _load_server()
    monkeypatch.setattr(mod, "_ad", lambda *a, **k: {"ok": False, "error": "mock"})
    return mod


def test_tools_registered():
    src = SERVER.read_text(encoding="utf-8")
    for name in ("computer_window_list", "computer_window_screenshot",
                 "computer_a11y_snapshot", "computer_a11y_act"):
        assert f'"name": "{name}"' in src, name
    ast.parse(src)


def test_window_list_uses_agent_desktop_then_cgwindow_fallback(srv, monkeypatch):
    """window_list 优先 agent-desktop 全量清单，失败降级 CGWindow。"""
    monkeypatch.setattr(srv, "_ad_windows", lambda app=None: [
        {"id": "w-1", "app_name": "Notes", "title": "笔记", "accessible": False,
         "is_focused": False, "visible": True},
    ])
    r = srv.call_tool("computer_window_list", {"app": "Notes"})
    rows = __import__("json").loads(r["content"][0]["text"])
    assert rows[0]["id"] == "w-1"
    assert rows[0]["accessible"] is False


def test_window_list_cgwindow_fallback(srv, monkeypatch):
    """agent-desktop 不可用时降级 CGWindow，标记 accessible=None。"""
    monkeypatch.setattr(srv, "_ad_windows", lambda app=None: [])
    monkeypatch.setattr(srv, "_list_windows", lambda: [
        {"app": "Code", "title": "main.py", "x": 0, "y": 0,
         "width": 800, "height": 600, "layer": 0},
    ])
    r = srv.call_tool("computer_window_list", {})
    rows = __import__("json").loads(r["content"][0]["text"])
    assert rows[0]["app"] == "Code"
    assert rows[0]["accessible"] is None


def test_window_screenshot_returns_image(srv, monkeypatch):
    """静默截图返回 image content（headless，不激活）。"""
    import base64
    png = base64.b64encode(b"fake-png").decode()
    calls = []
    def fake_ad(args, timeout=20):
        calls.append(args)
        return {"ok": True, "data": {"data": png}}
    monkeypatch.setattr(srv, "_ad", fake_ad)
    r = srv.call_tool("computer_window_screenshot", {"window_id": "w-3383"})
    assert r["content"][0]["type"] == "image"
    assert "screenshot" in calls[0] and "--window-id" in calls[0]
    assert "--headed" not in calls[0], "必须 headless，不抢焦点"


def test_a11y_snapshot_no_window_is_error(srv, monkeypatch):
    """无窗口 → 明确报错。"""
    monkeypatch.setattr(srv, "_ad_windows", lambda app=None: [])
    r = srv.call_tool("computer_a11y_snapshot", {"app": "Nothing"})
    assert r.get("isError") is True
    assert "没有窗口" in r["content"][0]["text"]


def test_a11y_snapshot_targets_window_id_not_app(srv, monkeypatch):
    """用 window-id 定位而非 --app（agent-desktop --app 实测失效）。"""
    calls = []
    def fake_ad(args, timeout=20):
        calls.append(args)
        return {"ok": True, "data": {"snapshot_id": "s123", "ref_count": 5, "tree": {}}}
    monkeypatch.setattr(srv, "_ad", fake_ad)
    monkeypatch.setattr(srv, "_ad_windows", lambda app=None: [
        {"id": "w-9", "app_name": "Code", "accessible": True},
    ])
    r = srv.call_tool("computer_a11y_snapshot", {"app": "Code", "session": "s1"})
    assert not r.get("isError")
    d = __import__("json").loads(r["content"][0]["text"])
    assert d["snapshot_id"] == "s123" and d["session"] == "s1"
    assert "snapshot" in calls[0] and "--window-id" in calls[0] and "w-9" in calls[0]
    assert "--app" not in calls[0]


def test_a11y_snapshot_failure_guides_to_screenshot(srv, monkeypatch):
    """snapshot 失败 → 人话提示改用截图+坐标，不假装成功。"""
    monkeypatch.setattr(srv, "_ad", lambda *a, **k: {
        "ok": False, "error": {"message": "not exposed through accessibility"}})
    monkeypatch.setattr(srv, "_ad_windows", lambda app=None: [
        {"id": "w-9", "app_name": "备忘录", "accessible": False},
    ])
    r = srv.call_tool("computer_a11y_snapshot", {"app": "备忘录"})
    assert r.get("isError") is True
    text = r["content"][0]["text"]
    assert "computer_window_screenshot" in text and "无障碍" in text


def test_a11y_act_uses_same_session_and_headless(srv, monkeypatch):
    """act 用同 session 的 ref，headless 语义操作。"""
    calls = []
    def fake_ad(args, timeout=20):
        calls.append(args)
        return {"ok": True, "data": {"disposition": {"delivery": "delivered_unverified"},
                                     "steps": [{"mechanism": "semantic_api"}]}}
    monkeypatch.setattr(srv, "_ad", fake_ad)
    r = srv.call_tool("computer_a11y_act", {
        "session": "s1", "ref": "@s123:e10", "action": "click"})
    assert not r.get("isError")
    assert calls[0] == ["click", "@s123:e10", "--session", "s1"]
    assert "--headed" not in calls[0]
    assert "semantic_api" in r["content"][0]["text"]


def test_a11y_act_type_passes_text(srv, monkeypatch):
    """type 动作把文本传给 agent-desktop。"""
    calls = []
    monkeypatch.setattr(srv, "_ad", lambda args, **k: (calls.append(args) or {
        "ok": True, "data": {"steps": [{"mechanism": "semantic_api"}]}}))
    r = srv.call_tool("computer_a11y_act", {
        "session": "s1", "ref": "@s123:e5", "action": "type", "text": "hello"})
    assert not r.get("isError")
    assert calls[0] == ["type", "@s123:e5", "--session", "s1", "hello"]
