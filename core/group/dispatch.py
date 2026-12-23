"""群投递钩子（T1 任务实现实际唤醒/mailbox 投递后注册到这里）。

基础层只留槽位：`set_dispatch_hook(fn)`，fn(gid, decision, user_message) -> None。
默认 no-op + 记日志 —— 保证 P0 基础层上线不派活也安全（消息照落群流，
routed_to 照算，只是没人执行）。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

Hook = Callable[[str, Any, dict], None]
_hook: Optional[Hook] = None


def set_dispatch_hook(fn: Optional[Hook]) -> None:
    global _hook
    _hook = fn


def get_dispatch_hook() -> Optional[Hook]:
    return _hook


def dispatch(gid: str, decision: Any, user_message: dict) -> None:
    if _hook is None:
        logger.info(
            "group %s 路由到 %s（mode=%s）— 投递钩子未注册（T1 任务接入前为 no-op）",
            gid, decision.targets, decision.mode,
        )
        return
    _hook(gid, decision, user_message)
