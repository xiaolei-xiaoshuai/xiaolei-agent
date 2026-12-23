"""api/live.py — 网页实时画面帧总线的 API 面（re-export core/services/live_frames）。

帧总线本体在 `core/services/live_frames.py`（core 层中立，工具执行层可直接推帧，
避免 core→api 反向依赖）。本模块保留 `from api.live import ...` 的历史导入口径，
REST/WS 路由（api/routes/live.py）与 core 工具层共用同一 `frame_hub` 单例。
2026-11-26 落地。
"""

from core.services.live_frames import FrameHub, LiveFrame, frame_hub, publish_frame

__all__ = ["LiveFrame", "FrameHub", "frame_hub", "publish_frame"]
