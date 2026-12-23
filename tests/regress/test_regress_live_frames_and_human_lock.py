"""回归守卫：网页实时画面帧总线 + 人机互斥锁（2026-11-26，对标 OMB Team 地图）。"""
from __future__ import annotations

import asyncio
import ast
from pathlib import Path

import pytest

from api.live import FrameHub, LiveFrame, frame_hub, publish_frame
from core.services.human_lock import HumanLock
from core.multi_agent_v2.tools.permission import PermissionService, PermissionLevel

ROOT = Path(__file__).resolve().parents[2]


def test_frame_hub_publish_last_status():
    hub = FrameHub()
    hub.publish(LiveFrame(data="AAA", meta={"source": "t"}), "c1")
    f = hub.last("c1")
    assert f is not None and f.data == "AAA" and f.meta["source"] == "t"
    s = hub.status("c1")
    assert s["has_frame"] is True and s["frame_count"] == 1
    assert s["last_ts"] == f.ts


def test_frame_hub_subscribe_receives_frames():
    async def go():
        hub = FrameHub()
        q, unsub = hub.subscribe("c2")
        hub.publish(LiveFrame(data="first"), "c2")
        hub.publish(LiveFrame(data="second"), "c2")
        a = await asyncio.wait_for(q.get(), 1)
        b = await asyncio.wait_for(q.get(), 1)
        assert (a.data, b.data) == ("first", "second")
        unsub()
        assert hub.status("c2")["subscribers"] == 0
    asyncio.run(go())


def test_frame_hub_slow_consumer_drops_not_blocks():
    async def go():
        hub = FrameHub()
        q, _ = hub.subscribe("c3")
        for _ in range(20):
            hub.publish(LiveFrame(data="x"), "c3")
        assert q.qsize() <= 8  # 慢消费者丢帧，生产者不阻塞
    asyncio.run(go())


def test_publish_frame_global_singleton():
    publish_frame("BBB", "global-test", source="unit")
    f = frame_hub.last("global-test")
    assert f is not None and f.meta["source"] == "unit"


def test_human_lock_acquire_release_status_subscribe():
    lock = HumanLock()
    seen = []
    unsub = lock.subscribe(lambda s: seen.append(s["locked"]))
    assert lock.locked() is False
    lock.acquire("共享中")
    assert lock.locked() is True and lock.status()["reason"] == "共享中"
    lock.release()
    assert lock.locked() is False
    unsub()
    assert seen == [True, False]


def test_permission_gate_denies_control_tools_when_locked(monkeypatch):
    from core.services import human_lock as hl_mod
    fake = HumanLock()
    fake.acquire("test")
    monkeypatch.setattr(hl_mod, "human_lock", fake)
    svc = PermissionService(config_path=None)
    for tool in ("browser_screenshot", "browser_click:btn", "computer_mouse", "gui_automation"):
        r = svc.check(tool, {})
        assert r.allowed is False
        assert r.level == PermissionLevel.DENY
        assert "人机互斥" in r.reason
    # 非控制类工具不受影响
    assert svc.check("file:write", {}).allowed is True


def test_permission_gate_off_by_default():
    from core.services import human_lock as hl_mod
    saved = hl_mod.human_lock
    fresh = HumanLock()
    try:
        hl_mod.human_lock = fresh
        svc = PermissionService(config_path=None)
        assert svc.check("browser_screenshot", {}).allowed is True
    finally:
        hl_mod.human_lock = saved


def test_routes_registered_and_no_cli_import():
    ast.parse((ROOT / "api/routes/live.py").read_text(encoding="utf-8"))
    src = (ROOT / "api/routes/live.py").read_text(encoding="utf-8")
    assert "from cli" not in src
    assert '@router.websocket("/browser/ws")' in src
    assert '@router.websocket("/lock/ws")' in src
    main_src = (ROOT / "main.py").read_text(encoding="utf-8")
    assert "live_router" in main_src
