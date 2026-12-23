"""回归守卫：操作目标窗口跨进程状态（2026-12-02）。

解决「观察/操作错位」：Screen Watch 看的窗口 ≠ computer_* 操作的前台窗口。
target_window 用 ~/.xiaolei/target_window.json 做后端 REST 与 computer-mcp
独立子进程之间的共享状态。

守卫：
  - get/set/clear 的形状稳定（前端好消费）
  - 原子写、路径受 XIAOLEI_STATE_DIR 覆盖（测试 hermetic）
  - computer-mcp 的 _target_window 能读到同一文件（跨进程约定一致）
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.services import target_window as tw


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    yield
    tw.clear_target()


def test_get_empty_shape():
    s = tw.get_target()
    assert s == {"window_id": "", "app": "", "title": "", "source": "", "set_at": None}


def test_set_and_get_roundtrip():
    tw.set_target("w-3383", "备忘录", "API Key 记录", "screen-watch")
    s = tw.get_target()
    assert s["window_id"] == "w-3383"
    assert s["app"] == "备忘录"
    assert s["title"] == "API Key 记录"
    assert s["source"] == "screen-watch"
    assert s["set_at"] is not None


def test_clear_resets_set_at():
    tw.set_target("w-1", "Code")
    assert tw.get_target()["set_at"] is not None
    s = tw.clear_target()
    assert s["window_id"] == ""
    assert s["set_at"] is None
    assert tw.get_target()["window_id"] == ""


def test_title_truncated():
    tw.set_target("w-1", "X", "标" * 500)
    assert len(tw.get_target()["title"]) == 200


def test_file_is_valid_json(tmp_path):
    tw.set_target("w-9", "Code", "main.py")
    p = tmp_path / "target_window.json"
    assert p.exists()
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["window_id"] == "w-9"


def test_computer_mcp_reads_same_file(tmp_path, monkeypatch):
    """computer-mcp 独立进程用同一路径约定，必须能读到后端写的值。"""
    tw.set_target("w-42", "Code", "跨进程")
    import importlib.util
    import sys
    import types
    spec = importlib.util.spec_from_file_location(
        "cmcp_target_test",
        Path(__file__).resolve().parents[2] / "computer-mcp" / "server.py",
    )
    mod = importlib.util.module_from_spec(spec)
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
    spec.loader.exec_module(mod)
    got = mod._target_window()
    assert got["window_id"] == "w-42"
    assert got["app"] == "Code"


def test_live_rest_endpoints(tmp_path, monkeypatch):
    """REST 端点函数读写同一状态（status 附带 target_window）。"""
    import asyncio
    from api.routes.live import (
        get_target_window, set_target_window, clear_target_window,
        status, SetTargetReq,
    )
    assert asyncio.run(get_target_window())["window_id"] == ""
    r = asyncio.run(set_target_window(SetTargetReq(
        window_id="w-7", app="Code", title="x", source="screen-watch")))
    assert r["window_id"] == "w-7"
    st = asyncio.run(status())
    assert st["target_window"]["window_id"] == "w-7"
    assert asyncio.run(clear_target_window())["window_id"] == ""


def test_space_switch_endpoint(tmp_path, monkeypatch):
    """桌面切换端点：方向校验 + 模拟 Control+方向键。"""
    import asyncio
    from api.routes.live import switch_space, SpaceSwitchReq
    # mock subprocess.run 避免真切 Space（函数内 import subprocess，patch 全局模块）
    import subprocess as sp
    calls = []
    class R:
        returncode = 0
        stderr = ""
    def fake_run(args, **kw):
        calls.append(args)
        return R()
    monkeypatch.setattr(sp, "run", fake_run)
    r = asyncio.run(switch_space(SpaceSwitchReq(direction="next")))
    assert r["ok"] is True and r["direction"] == "next"
    assert "key code 124" in calls[0][-1]  # 124 = →
    r2 = asyncio.run(switch_space(SpaceSwitchReq(direction="prev")))
    assert "key code 123" in calls[1][-1]  # 123 = ←
