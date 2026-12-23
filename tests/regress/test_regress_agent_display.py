"""回归守卫: agent 独立屏工作区 (2026-12-02)。

agent 在一块专属 display 上工作（Quartz 全局坐标操作真实窗口），人通过网页
看板的 agent-display 频道观察。此守卫锁住：
1. pick_display_id 的选择逻辑（显式 > 非主屏 > 主屏）。
2. REST 端点 GET /display/status、POST /display/config 的字段与配置行为。
3. main.py 启动时挂载 display_stream。
不依赖真实 PyObjC/显示器 —— 用 monkeypatch mock。
"""
import asyncio

import pytest

from core.services import display_stream as ds


FAKE_DISPLAYS = [
    {"id": 1, "width": 2056, "height": 1329, "origin_x": 0, "origin_y": 0, "main": True},
    {"id": 2, "width": 2560, "height": 1440, "origin_x": -2560, "origin_y": -67, "main": False},
]


def test_pick_display_prefers_non_main(monkeypatch):
    monkeypatch.setattr(ds, "list_displays", lambda: FAKE_DISPLAYS)
    assert ds.pick_display_id() == 2  # 非主屏


def test_pick_display_explicit(monkeypatch):
    monkeypatch.setattr(ds, "list_displays", lambda: FAKE_DISPLAYS)
    assert ds.pick_display_id(1) == 1  # 显式指定主屏
    assert ds.pick_display_id(999) == 1  # 无效 id 回退第一个


def test_pick_display_only_main(monkeypatch):
    monkeypatch.setattr(ds, "list_displays", lambda: [FAKE_DISPLAYS[0]])
    assert ds.pick_display_id() == 1  # 只有主屏时用它


def test_pick_display_empty(monkeypatch):
    monkeypatch.setattr(ds, "list_displays", lambda: [])
    assert ds.pick_display_id() is None


def test_configure_clamps_fps(monkeypatch):
    monkeypatch.setattr(ds, "list_displays", lambda: FAKE_DISPLAYS)
    bridge = ds.DisplayStreamBridge()
    st = bridge.configure(display_id=2, fps=99)
    assert st["fps"] == 5.0  # 上限
    st = bridge.configure(fps=-1)
    assert st["fps"] == 0.2  # 下限
    assert st["display_id"] == 2


def test_status_has_required_fields(monkeypatch):
    monkeypatch.setattr(ds, "list_displays", lambda: FAKE_DISPLAYS)
    bridge = ds.DisplayStreamBridge()
    st = bridge.status()
    for k in ("running", "display_id", "fps", "frames", "channel", "displays"):
        assert k in st, f"status 缺字段 {k}"
    assert st["channel"] == "agent-display"


def test_display_rest_endpoints(monkeypatch):
    """REST 端点走 display_stream 的 status/configure。"""
    from api.routes import live as live_mod

    monkeypatch.setattr(ds, "list_displays", lambda: FAKE_DISPLAYS)
    calls = []

    class FakeBridge:
        def status(self):
            return {"running": True, "display_id": 2, "fps": 1.5, "frames": 3,
                    "channel": "agent-display", "displays": FAKE_DISPLAYS}

        def configure(self, display_id=None, fps=None):
            calls.append((display_id, fps))
            return self.status()

    fake = FakeBridge()
    monkeypatch.setattr(ds, "display_stream", fake)
    # 路由内 `from core.services.display_stream import display_stream` 拿到的是 monkeypatch 后的对象
    from api.routes.live import DisplayConfigReq

    st = asyncio.run(live_mod.display_status())
    assert st["channel"] == "agent-display" and st["display_id"] == 2

    r = asyncio.run(live_mod.display_config(DisplayConfigReq(display_id=1, fps=2)))
    assert r["display_id"] == 2  # fake 固定返回
    assert calls == [(1, 2)]


def test_main_mounts_display_stream():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    main_src = (root / "main.py").read_text()
    assert "display_stream.start()" in main_src
    assert "XIAOLEI_DISPLAY_STREAM" in main_src


def test_grab_falls_back_to_screencapture(monkeypatch):
    """Quartz 无屏幕录制权限时，回退到 screencapture -D <sc_index>。"""
    displays = [
        {"id": 1, "width": 1728, "height": 1117, "origin_x": 0, "origin_y": 0, "main": True, "sc_index": 1},
        {"id": 6, "width": 2560, "height": 1440, "origin_x": 1728, "origin_y": -323, "main": False, "sc_index": 2},
    ]
    monkeypatch.setattr(ds, "list_displays", lambda: displays)
    monkeypatch.setattr(ds, "_grab_quartz_b64", lambda did: None)  # Quartz 失败
    calls = []

    def fake_sc(did):
        calls.append(did)
        return "AAAA"  # 假 base64

    monkeypatch.setattr(ds, "_grab_screencapture_b64", fake_sc)
    assert ds._grab_jpeg_b64(6) == "AAAA"
    assert calls == [6]


def test_grab_quartz_priority(monkeypatch):
    """Quartz 成功时不走 screencapture 回退。"""
    monkeypatch.setattr(ds, "_grab_quartz_b64", lambda did: "QUARTZ")
    monkeypatch.setattr(ds, "_grab_screencapture_b64", lambda did: pytest.fail("不该调用回退"))
    assert ds._grab_jpeg_b64(1) == "QUARTZ"


def test_screencapture_uses_sc_index(monkeypatch):
    """screencapture -D 用 sc_index（1-based），不是 CG display id。"""
    import subprocess as sp
    displays = [
        {"id": 1, "sc_index": 1, "main": True},
        {"id": 6, "sc_index": 2, "main": False},
    ]
    monkeypatch.setattr(ds, "list_displays", lambda: displays)
    calls = []

    class FakeResult:
        returncode = 0
        stderr = ""

    def fake_run(args, **kw):
        calls.append(args)
        # 模拟写出图片文件
        path = args[-1]
        with open(path, "wb") as f:
            f.write(b"\xff\xd8\xff\xe0fakejpg")
        return FakeResult()

    monkeypatch.setattr(sp, "run", fake_run)
    # sips 也走同一个 fake_run（会收到 sips 命令）→ 确保写出有效内容即可
    result = ds._grab_screencapture_b64(6)
    assert result is not None
    sc_calls = [c for c in calls if c[0] == "screencapture"]
    assert sc_calls and "-D" in sc_calls[0] and "2" in sc_calls[0], sc_calls
