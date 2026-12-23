"""回归守卫：本地桌面控制 MCP（对标 OMB cua-driver，2026-11-26）。

MCP server 工具面 / stdio JSON-RPC / 人机互斥闸 / 截图帧去重。
真实的桌面操作（点击/打字）不在单测里跑（会动用户鼠标），只测协议与接线。
"""
from __future__ import annotations

import ast
import json
import subprocess
from pathlib import Path

import pytest

from core.multi_agent_v2.tools.permission import PermissionService, PermissionLevel
from core.services import human_lock as hl_mod
from core.services.human_lock import HumanLock
from core.multi_agent_v2.tools import live_frame_publisher as lfp
from core.services.live_frames import FrameHub

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "computer-mcp" / "server.py"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8DwHwAFAAH/q842iQAAAABJRU5ErkJggg=="


def test_mcp_config_has_computer_server():
    cfg = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))
    c = cfg["mcpServers"]["computer"]
    assert c["command"].endswith("python")
    assert str(SERVER) in c["args"]


def test_server_jsonrpc_initialize_and_tools_list():
    reqs = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    ]) + "\n"
    out = subprocess.run(
        [str(ROOT / ".venv/bin/python"), str(SERVER)], input=reqs,
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout
    rows = [json.loads(l) for l in out.strip().splitlines() if l]
    init = next(r for r in rows if r.get("id") == 1)
    assert init["result"]["protocolVersion"] == "2024-11-05"
    tl = next(r for r in rows if r.get("id") == 2)
    names = [t["name"] for t in tl["result"]["tools"]]
    for required in ("computer_screenshot", "computer_click", "computer_type_text",
                     "computer_hotkey", "computer_scroll", "computer_list_windows"):
        assert required in names


def test_server_ast_ok():
    ast.parse(SERVER.read_text(encoding="utf-8"))


def test_human_lock_denies_computer_tools(monkeypatch):
    fake = HumanLock()
    fake.acquire("测试锁定")
    monkeypatch.setattr(hl_mod, "human_lock", fake)
    svc = PermissionService(config_path=None)
    for tool in ("computer_click", "computer_type_text", "computer_screenshot"):
        r = svc.check(tool, {})
        assert r.allowed is False and r.level == PermissionLevel.DENY
        assert "人机互斥" in r.reason
    # 非控制工具不受影响
    assert svc.check("file:write", {}).allowed is True


def test_screenshot_hash_dedup(monkeypatch):
    hub = FrameHub()
    monkeypatch.setattr("core.services.live_frames.frame_hub", hub)
    lfp._LAST_FRAME_HASH.clear()
    result = {"success": True, "result": {"content": [{"type": "image", "data": PNG, "mimeType": "image/png"}]}}
    assert lfp.publish_from_tool_result("computer_screenshot", result) is True
    assert lfp.publish_from_tool_result("computer_screenshot", result) is False  # 未变化，跳过
    assert hub.status("default")["frame_count"] == 1
    lfp._LAST_FRAME_HASH.clear()


def test_desktop_tools_not_blocked_when_unlocked(monkeypatch):
    fresh = HumanLock()
    monkeypatch.setattr(hl_mod, "human_lock", fresh)
    svc = PermissionService(config_path=None)
    assert svc.check("computer_click", {}).allowed is True
