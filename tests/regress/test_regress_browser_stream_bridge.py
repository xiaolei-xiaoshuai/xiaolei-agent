"""回归守卫：agent-browser 帧流桥接（2026-11-26，照 OMB server/browser-live.ts）。

daemon .stream 端口解析 + viewer frame 校验 + 推帧到 core 帧总线 + lifespan 接线。
全 hermetic（AGENT_BROWSER_SOCKET_DIR 指 tmp），不写生产目录、不连真实 daemon。
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from core.services import browser_stream as bs
from core.services.live_frames import FrameHub

ROOT = Path(__file__).resolve().parents[2]

JPEG = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAA=="
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="


def _frame_msg(data=JPEG, seq=1):
    return {
        "type": "frame", "seq": seq, "data": data,
        "metadata": {
            "deviceWidth": 1280, "deviceHeight": 720,
            "offsetTop": 0, "pageScaleFactor": 1,
            "scrollOffsetX": 0, "scrollOffsetY": 0, "timestamp": 1795673127158,
        },
    }


@pytest.fixture
def stream_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BROWSER_SOCKET_DIR", str(tmp_path))
    return tmp_path


def test_stream_port_parsing(stream_tmp):
    (stream_tmp / "xiaolei.stream").write_text("59781\n", encoding="utf-8")
    assert bs.stream_port("xiaolei") == 59781
    assert bs.stream_port("missing") is None
    (stream_tmp / "bad.stream").write_text("not-a-port", encoding="utf-8")
    assert bs.stream_port("bad") is None


def test_stream_dir_precedence(stream_tmp, monkeypatch):
    assert bs.stream_dir() == stream_tmp
    monkeypatch.delenv("AGENT_BROWSER_SOCKET_DIR")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/tmp/xdg")
    assert bs.stream_dir() == Path("/tmp/xdg/agent-browser")


def test_normalize_frame_jpeg():
    f = bs.normalize_frame(_frame_msg())
    assert f is not None and f["format"] == "jpeg" and f["seq"] == 1
    assert f["metadata"]["deviceWidth"] == 1280


def test_normalize_frame_png():
    f = bs.normalize_frame(_frame_msg(data=PNG, seq=9))
    assert f is not None and f["format"] == "png" and f["seq"] == 9


def test_normalize_frame_rejects_bad():
    assert bs.normalize_frame({"type": "status", "connected": True}) is None
    assert bs.normalize_frame(_frame_msg(seq=0)) is None
    assert bs.normalize_frame(_frame_msg(data="garbage")) is None
    assert bs.normalize_frame(_frame_msg(data="iVBORw0KGgo!!!")) is None  # 非法 base64 字符
    m = _frame_msg(); m["metadata"]["deviceWidth"] = 0
    assert bs.normalize_frame(m) is None


def test_bridge_publish_to_both_channels(monkeypatch):
    hub = FrameHub()
    monkeypatch.setattr("core.services.live_frames.frame_hub", hub)
    bridge = bs.BrowserStreamBridge(session="sess-x")
    bridge._publish(bs.normalize_frame(_frame_msg()))
    a = hub.last("default")
    b = hub.last("sess-x")
    assert a is not None and b is not None
    assert a.meta["source"] == "agent-browser"
    assert a.meta["seq"] == 1
    assert a.data == JPEG  # 原始 base64，前端拼 data URL
    assert a.mime == "image/jpeg"


def test_no_api_import_and_lifespan_wired():
    src = (ROOT / "core/services/browser_stream.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or "").startswith("api")
        if isinstance(node, ast.Import):
            assert not any(a.name.startswith("api") for a in node.names)
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "browser_stream.start()" in main_src
    assert "browser_stream.stop()" in main_src
    assert "XIAOLEI_BROWSER_STREAM" in main_src


def test_mcp_config_has_agent_browser():
    cfg = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))
    ab = cfg["mcpServers"]["agent-browser"]
    assert ab["command"] == "agent-browser"
    assert "mcp" in ab["args"]
    assert ab["env"]["AGENT_BROWSER_SESSION"] == "xiaolei"
