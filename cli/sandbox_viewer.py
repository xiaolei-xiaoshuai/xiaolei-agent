"""沙盒查看器 — 展示层薄壳 (O1: 真实现已下沉 core/services/sandbox_viewer.py)

保留本模块只为既有 `from cli.sandbox_viewer import ...` 调用路径不破。
新代码请直接 `from core.services.sandbox_viewer import get_viewer`。

注意: 原 render_compact/render_panel/render_inline 三个渲染方法无调用方
(dead code 且依赖 cli.ui_components)，已随下沉移除。
"""

from core.services.sandbox_viewer import (
    SANDBOX_LOG_FILE,
    SandboxEntry,
    SandboxEvent,
    SandboxViewer,
    get_viewer,
    record_event,
)

__all__ = [
    "SANDBOX_LOG_FILE", "SandboxEntry", "SandboxEvent", "SandboxViewer",
    "get_viewer", "record_event",
]
