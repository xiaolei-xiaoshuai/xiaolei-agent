"""agent 独立屏帧流桥接 —— 把一块 display 的画面持续推到 core 帧总线。

用途：让 agent 在一块「专属画布」上工作（用 Quartz 全局坐标操作真实应用窗口），
人在网页看板的 Agent Display 频道实时观察这块屏。你的主屏不受影响。

设计要点：
- 默认选「非主屏」那块 display（第二块物理屏 / BetterDisplay 虚拟屏都可以）。
  也可通过 configure(display_id=...) 或环境变量 XIAOLEI_AGENT_DISPLAY_ID 指定。
- 定时抓屏 → JPEG 编码 → base64 → publish_frame 到 `agent-display` 频道。
- 抓屏用 Quartz.CGDisplayCreateImage（纯 PyObjC，无 subprocess）。
- best-effort：抓屏失败静默重试，绝不影响主链路。
- macOS 没有虚拟显示器 API；BetterDisplay 之类的虚拟屏在系统里就是一块 display，
  本模块对物理副屏和虚拟屏一视同仁 —— 都是 CGDisplayCreateImage(id)。

2026-12-02 落地。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import subprocess
import tempfile
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

CHANNEL = "agent-display"
DEFAULT_FPS = 1.5
_JPEG_QUALITY = 0.6


def list_displays() -> list[Dict[str, Any]]:
    """枚举物理/虚拟显示器。返回 id、尺寸、原点、是否主屏。"""
    try:
        import Quartz
        import AppKit
        screens = AppKit.NSScreen.screens()
        main = AppKit.NSScreen.mainScreen()
        out = []
        for idx, s in enumerate(screens, start=1):
            f = s.frame()
            d = s.deviceDescription()
            out.append({
                "id": int(d.get("NSScreenNumber", -1)),
                # screencapture -D 用 1-based 索引（按 NSScreen 顺序），不是 CG display id
                "sc_index": idx,
                "width": int(f.size.width),
                "height": int(f.size.height),
                "origin_x": int(f.origin.x),
                "origin_y": int(f.origin.y),
                "main": bool(s == main),
            })
        return out
    except Exception as e:
        logger.debug("枚举显示器失败: %s", e)
        return []


def pick_display_id(prefer: Optional[int] = None) -> Optional[int]:
    """选 agent 专用屏：显式指定 > 非主屏 > 主屏。"""
    displays = list_displays()
    if not displays:
        return None
    if prefer is not None:
        return prefer if any(d["id"] == prefer for d in displays) else displays[0]["id"]
    non_main = [d["id"] for d in displays if not d["main"]]
    return non_main[0] if non_main else displays[0]["id"]


def _grab_quartz_b64(display_id: int) -> Optional[str]:
    """首选：CGDisplayCreateImage + Quartz JPEG 编码。无屏幕录制权限时返回 None。"""
    try:
        import Quartz as Q
        img = Q.CGDisplayCreateImage(display_id)
        if img is None:
            return None
        data = Q.CFDataCreateMutable(None, 0)
        dest = Q.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
        if dest is None:
            return None
        Q.CGImageDestinationAddImage(dest, img, {"kCGImageDestinationLossyCompressionQuality": _JPEG_QUALITY})
        if not Q.CGImageDestinationFinalize(dest):
            return None
        n = Q.CFDataGetLength(data)
        raw = Q.CFDataGetBytes(data, Q.CFRangeMake(0, n), None)
        return base64.b64encode(raw).decode("ascii")
    except Exception as e:
        logger.debug("Quartz 抓屏失败(display=%s): %s", display_id, e)
        return None


def _grab_screencapture_b64(display_id: int) -> Optional[str]:
    """回退：screencapture -D <index>。系统工具自带屏幕录制权限，绕开 Python 的 TCC 限制。

    screencapture -D 用 1-based 屏幕索引（按 NSScreen 顺序），不是 CG display id。
    """
    sc_index = next((d.get("sc_index") for d in list_displays() if d["id"] == display_id), None)
    if sc_index is None:
        return None
    try:
        fd, path = tempfile.mkstemp(suffix=".jpg")
        os.close(fd)
        try:
            r = subprocess.run(
                ["screencapture", "-x", "-t", "jpg", "-D", str(sc_index), path],
                capture_output=True, text=True, timeout=10,
            )
            if r.returncode != 0 or not os.path.exists(path) or os.path.getsize(path) == 0:
                logger.debug("screencapture 失败(display=%s idx=%s): %s", display_id, sc_index, r.stderr[:200])
                return None
            with open(path, "rb") as f:
                raw = f.read()
            # screencapture 输出 Retina 2x 原图，压到合理宽度降带宽
            try:
                # 用 sips 降采样（系统工具，无额外依赖）
                subprocess.run(["sips", "-Z", "1600", path, "--out", path],
                               capture_output=True, timeout=10)
                with open(path, "rb") as f:
                    raw = f.read()
            except Exception:
                pass
            return base64.b64encode(raw).decode("ascii")
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    except Exception as e:
        logger.debug("screencapture 回退失败(display=%s): %s", display_id, e)
        return None


def _grab_jpeg_b64(display_id: int) -> Optional[str]:
    """抓一块屏并编码成 JPEG base64。Quartz 优先，失败回退 screencapture。"""
    return _grab_quartz_b64(display_id) or _grab_screencapture_b64(display_id)


class DisplayStreamBridge:
    """后台任务：定时抓 agent 专属屏推到 frame_hub 的 agent-display 频道。"""

    def __init__(self) -> None:
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._display_id: Optional[int] = None
        self._fps = DEFAULT_FPS
        self._frames = 0
        self._last_error = ""
        self._last_ts = 0.0

    async def start(self) -> None:
        if self._running:
            return
        # 环境变量可指定 display id（BetterDisplay 虚拟屏建好后设这个即可）
        env_id = os.environ.get("XIAOLEI_AGENT_DISPLAY_ID", "").strip()
        prefer = int(env_id) if env_id.isdigit() else None
        self._display_id = pick_display_id(prefer)
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="display-stream-bridge")
        logger.info("agent 独立屏帧流启动: display=%s fps=%s", self._display_id, self._fps)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def configure(self, display_id: Optional[int] = None, fps: Optional[float] = None) -> Dict[str, Any]:
        """运行时切换 display / fps。"""
        if display_id is not None:
            self._display_id = pick_display_id(display_id)
        if fps is not None:
            self._fps = max(0.2, min(float(fps), 5.0))
        return self.status()

    def status(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "display_id": self._display_id,
            "fps": self._fps,
            "frames": self._frames,
            "last_ts": self._last_ts,
            "last_error": self._last_error,
            "channel": CHANNEL,
            "displays": list_displays(),
        }

    async def _loop(self) -> None:
        interval = 1.0 / self._fps
        while self._running:
            t0 = time.monotonic()
            if self._display_id is not None:
                # 抓屏是同步阻塞（CGDisplayCreateImage），放到线程避免卡事件循环
                b64 = await asyncio.to_thread(_grab_jpeg_b64, self._display_id)
                if b64:
                    self._frames += 1
                    self._last_ts = time.time()
                    self._last_error = ""
                    try:
                        from core.services.live_frames import publish_frame
                        publish_frame(
                            b64, CHANNEL, mime="image/jpeg",
                            source="agent-display", display=self._display_id,
                            note="agent 独立画布",
                        )
                    except Exception as e:
                        self._last_error = str(e)[:200]
                else:
                    self._last_error = "抓屏失败"
            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.05, interval - elapsed))


display_stream = DisplayStreamBridge()

__all__ = ["CHANNEL", "list_displays", "pick_display_id", "DisplayStreamBridge", "display_stream"]
