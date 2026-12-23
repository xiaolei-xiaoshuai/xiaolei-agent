"""回归守卫：Browser Live 自动帧源（2026-11-26）。

截图工具结果（MCP image content / data URL）经 tool_executor 出口自动推帧到帧总线，
8801「实时画面」<img> 实时渲染。红线：best-effort、含图才推、不改工具语义、core 不 import api。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from core.services.live_frames import FrameHub, LiveFrame, frame_hub
from core.multi_agent_v2.tools.live_frame_publisher import (
    _scan, publish_from_tool_result,
)
from api.live import frame_hub as api_frame_hub

ROOT = Path(__file__).resolve().parents[2]

PNG_B64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="


@pytest.fixture
def clean_hub(monkeypatch):
    hub = FrameHub()
    monkeypatch.setattr("core.services.live_frames.frame_hub", hub)
    # publisher 在运行时 import publish_frame（用 frame_hub 单例），patch 后生效
    return hub


def test_scan_mcp_image_content():
    result = {
        "result": {
            "content": [
                {"type": "text", "text": "截图完成"},
                {"type": "image", "data": PNG_B64, "mimeType": "image/png"},
            ]
        }
    }
    got = _scan(result["result"])
    assert got is not None
    assert got[0] == PNG_B64
    assert got[1] == "image/png"


def test_scan_data_url():
    result = {"result": {"image": f"data:image/jpeg;base64,{PNG_B64}"}}
    got = _scan(result["result"])
    assert got is not None and got[1] == "image/jpeg" and got[0] == PNG_B64


def test_scan_text_only_returns_none():
    assert _scan({"result": {"content": [{"type": "text", "text": "done"}]}}) is None
    assert _scan("plain text output") is None


def test_publish_from_tool_result_success(clean_hub):
    ok = publish_from_tool_result(
        "browser_screenshot",
        {"success": True, "result": {"content": [
            {"type": "image", "data": PNG_B64, "mimeType": "image/png"}
        ]}},
        ctx=None,
    )
    assert ok is True
    f = clean_hub.last("default")
    assert f is not None and f.data == PNG_B64
    assert f.meta["tool"] == "browser_screenshot"
    assert f.meta["source"] == "tool_result"


def test_failed_result_does_not_publish(clean_hub):
    ok = publish_from_tool_result(
        "browser_screenshot",
        {"success": False, "result": {"error": "boom"}},
        ctx=None,
    )
    assert ok is False
    assert clean_hub.last("default") is None


def test_no_image_no_publish(clean_hub):
    ok = publish_from_tool_result(
        "browser_navigate",
        {"success": True, "result": {"content": [{"type": "text", "text": "ok"}]}},
        ctx=None,
    )
    assert ok is False
    assert clean_hub.last("default") is None


def test_api_live_shares_core_singleton():
    # api/live.py 是 re-export，必须与 core 工具层共用同一帧总线实例
    assert api_frame_hub is frame_hub


def test_tool_executor_hook_is_best_effort_and_wired():
    src = (ROOT / "core/multi_agent_v2/agents/tool_executor.py").read_text(encoding="utf-8")
    ast.parse(src)
    assert "from core.multi_agent_v2.tools.live_frame_publisher import publish_from_tool_result" in src
    # 挂点必须在 result = await _execute_tool_call_impl 之后、事实回执之前
    hook = src.index("publish_from_tool_result(tool_name, result")
    impl = src.index("result = await _execute_tool_call_impl")
    receipt = src.index("事实回执 (2026-11-09)")
    assert impl < hook < receipt


def test_publisher_has_no_api_import():
    path = ROOT / "core/multi_agent_v2/tools/live_frame_publisher.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("api")
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("api") for a in node.names)
