"""回归守卫：computer_* 坐标层用 Quartz 全局坐标，支持跨屏（2026-12-02）。

背景：pyautogui 的坐标锁死在主屏坐标系 —— moveTo(-100,400) 实测无效（停在
原处），而副屏/虚拟屏（BetterDisplay）在负坐标区（如 x=-2560..0），导致
computer_click/drag/scroll 根本点不到副屏。改用 Quartz CGEventPost 全局坐标。

本守卫锁住：
  1. NUM_X/NUM_Y schema 不再限制 minimum=0（否则副屏负坐标进不来）
  2. computer_list_displays 工具存在（agent 查全部屏坐标范围）
  3. click/move/drag/scroll 实现走 Quartz，不再用 pyautogui 的 click/moveTo/dragTo/scroll
  4. type_text/press/hotkey 仍走 pyautogui（打给当前焦点窗口，这是对的）
  5. 辅助函数 _qclick/_qdrag/_qscroll 用 CGEventPost(kCGHIDEventTap)

不跑真实 GUI —— 用 monkeypatch 模拟 Quartz。
"""
from __future__ import annotations

import ast
import importlib.util
import sys
import types
from pathlib import Path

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
            gui.size = lambda: types.SimpleNamespace(width=2056, height=1329)
            gui.position = lambda: types.SimpleNamespace(x=0, y=0)
            sys.modules["pyautogui"] = gui
    spec = importlib.util.spec_from_file_location("computer_mcp_server_coords_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_source_uses_quartz_for_pointer_ops():
    src = SERVER.read_text()
    # 实现分支里点击/拖拽/滚动/移动走 Quartz 辅助函数
    assert "_qclick(args[\"x\"]" in src
    assert "_qdrag(args[\"from_x\"]" in src
    assert "_qscroll(args[\"x\"]" in src
    # 辅助函数用 CGEventPost(kCGHIDEventTap)
    assert "Quartz.CGEventPost(Quartz.kCGHIDEventTap" in src
    # 打字仍走 pyautogui（焦点窗口）
    assert "pyautogui.write(args[\"text\"]" in src
    assert "pyautogui.hotkey(*args[\"keys\"]" in src


def test_schema_allows_negative_coords():
    srv = _load_server()
    assert "minimum" not in srv.NUM_X, "NUM_X 不能限制 minimum=0（副屏是负 x）"
    assert "minimum" not in srv.NUM_Y


def test_list_displays_tool_declared():
    srv = _load_server()
    names = {t["name"] for t in srv.TOOLS}
    assert "computer_list_displays" in names


def test_qmouse_uses_global_coords(monkeypatch):
    """_qmouse 用 CGPointMake(x,y) + CGEventPost 全局坐标。"""
    srv = _load_server()
    calls = []

    class FakeQuartz:
        kCGEventMouseMoved = 5
        kCGHIDEventTap = 0
        kCGEventLeftMouseDown = 1
        kCGEventLeftMouseUp = 2

        @staticmethod
        def CGEventCreateMouseEvent(src, kind, point, button):
            calls.append(("create", kind, point.x, point.y, button))
            return "event"

        @staticmethod
        def CGEventPost(tap, event):
            calls.append(("post", tap, event))

        @staticmethod
        def CGPointMake(x, y):
            return types.SimpleNamespace(x=x, y=y)

    monkeypatch.setitem(sys.modules, "Quartz", FakeQuartz)
    srv._qmouse(-1280, 650, FakeQuartz.kCGEventMouseMoved)
    assert ("create", 5, -1280.0, 650.0, 0) in calls
    assert ("post", 0, "event") in calls


def test_no_pyautogui_in_pointer_branches():
    """实现分支里不再有 pyautogui.click/moveTo/dragTo/scroll（打字按键保留）。"""
    src = SERVER.read_text()
    for bad in ("pyautogui.click(", "pyautogui.moveTo(", "pyautogui.dragTo(", "pyautogui.scroll("):
        assert bad not in src, f"仍残留 {bad}，坐标未完全迁到 Quartz"
