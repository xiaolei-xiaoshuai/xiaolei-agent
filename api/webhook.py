"""api/webhook.py — 外部 Webhook 触发管理。

外部 HTTP（GitHub push / 自定义 Webhook）打进来，通过 run_unified 派发一条 ReAct 任务。
只依赖 stdlib + core.*（严禁 import cli，见 api/routes/*.py AST 锁：
tests/regress/test_regress_ui_command_catalog.py 锁定 api 顶层不得 import cli）。

webhook 配置持久化到 data_path("webhook")/<id>.json（XIAOLEI_STATE_DIR 可覆盖，测试 hermetic）。
请求驱动，无后台轮询；无运行中的 event loop 时仅返回错误，不后台派发。
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.paths import data_path
from core.multi_agent_v2.agents.unified_agent import run_unified

logger = logging.getLogger(__name__)


def _webhook_dir() -> Path:
    """webhook 配置文件目录（仅解析路径，不自动创建，避免 import 时污染生产目录）。"""
    return data_path("webhook")


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


@dataclass
class Webhook:
    id: str
    secret: str = ""           # 可选：外部 HTTP 须在 X-Webhook-Secret 头带匹配值
    task: str = ""             # 触发后派发的 ReAct 任务描述
    user_id: str = "default_user"
    session_id: str = ""
    enabled: bool = True
    max_trigger: Optional[int] = None  # None = 不限
    trigger_count: int = 0
    created_at: str = field(default_factory=lambda: _iso(_now()))
    last_triggered: Optional[str] = None
    last_result: Optional[str] = None
    done: bool = False


class WebhookManager:
    """进程内 webhook 管理器（模块级单例 webhook_manager）。"""

    def __init__(self) -> None:
        self._webhooks: Dict[str, Webhook] = {}
        self._load()

    # ── 持久化 ──
    def _file_path(self, wid: str) -> Path:
        return _webhook_dir() / f"{wid}.json"

    def _load(self) -> None:
        d = _webhook_dir()
        if not d.exists():
            return
        for p in d.glob("*.json"):
            try:
                wh = Webhook(**json.loads(p.read_text(encoding="utf-8")))
                self._webhooks[wh.id] = wh
            except Exception as e:  # 损坏的配置不应阻塞启动
                logger.warning("跳过损坏的 webhook 文件 %s: %s", p, e)

    def _persist(self, wh: Webhook) -> None:
        d = _webhook_dir()
        d.mkdir(parents=True, exist_ok=True)
        self._file_path(wh.id).write_text(
            json.dumps(asdict(wh), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    # ── 公共 API ──
    def add_webhook(
        self,
        task: str,
        secret: str = "",
        user_id: str = "default_user",
        session_id: Optional[str] = None,
        max_trigger: Optional[int] = None,
        enabled: bool = True,
    ) -> str:
        """新建一条 webhook 配置并持久化，返回 webhook_id。"""
        wid = str(uuid.uuid4())
        sess = session_id or str(uuid.uuid4())
        wh = Webhook(
            id=wid, secret=secret, task=task,
            user_id=user_id, session_id=sess,
            enabled=enabled, max_trigger=max_trigger,
            created_at=_iso(_now()),
        )
        self._webhooks[wid] = wh
        self._persist(wh)
        logger.info("webhook 已注册: id=%s task=%s", wid[:8], task)
        return wid

    def list_webhooks(self) -> List[dict]:
        return [asdict(w) for w in self._webhooks.values()]

    def get_webhook(self, wid: str) -> Optional[dict]:
        w = self._webhooks.get(wid)
        return asdict(w) if w else None

    def remove_webhook(self, wid: str) -> bool:
        if wid not in self._webhooks:
            return False
        self._webhooks.pop(wid, None)
        try:
            self._file_path(wid).unlink()
        except FileNotFoundError:
            pass
        return True

    def enable_webhook(self, wid: str, enabled: bool = True) -> bool:
        w = self._webhooks.get(wid)
        if w is None:
            return False
        w.enabled = enabled
        self._persist(w)
        return True

    # ── 触发（外部 HTTP 调用入口）──
    async def trigger(
        self,
        wid: str,
        payload: Any,
        provided_secret: Optional[str] = None,
    ) -> dict:
        """外部 HTTP 触发：校验密钥、记录计数、后台派发 run_unified 任务。

        返回 dict 含：accepted(bool), reason(str), webhook_id(str, 仅 accepted 时),
        status(int HTTP 状态码)。
        """
        wh = self._webhooks.get(wid)
        if wh is None:
            return {"accepted": False, "reason": "webhook 不存在", "status": 404}
        if not wh.enabled:
            return {"accepted": False, "reason": "webhook 已禁用", "status": 404}
        if wh.secret and provided_secret != wh.secret:
            return {"accepted": False, "reason": "webhook 密钥不匹配", "status": 401}
        if wh.max_trigger is not None and wh.trigger_count >= wh.max_trigger:
            wh.done = True
            self._persist(wh)
            return {"accepted": False, "reason": "webhook 已达最大触发次数", "status": 403}

        wh.trigger_count += 1
        wh.last_triggered = _iso(_now())
        self._persist(wh)

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("webhook 未派发：当前无运行中的 event loop")
            return {"accepted": False, "reason": "无运行中的 event loop", "status": 500}

        asyncio.create_task(self._run_task(wh, payload))
        return {"accepted": True, "webhook_id": wid, "reason": "已接受，后台派发"}

    async def _run_task(self, wh: Webhook, payload: Any) -> None:
        task = self._compose_task(wh, payload)
        try:
            result = await run_unified(
                task,
                max_rounds=0,
                user_id=wh.user_id,
                session_id=wh.session_id,
                mode="react",
            )
            ok = bool(result.get("success")) if isinstance(result, dict) else bool(result)
            wh.last_result = "ok" if ok else f"failed: {result.get('error', '')}"
        except Exception as e:  # 单次任务失败不杀 webhook 管理器
            logger.error("webhook 任务执行失败 (id=%s): %s", wh.id[:8], e)
            wh.last_result = f"error: {e}"
        self._persist(wh)

    @staticmethod
    def _compose_task(wh: Webhook, payload: Any) -> str:
        payload_json = json.dumps(payload, ensure_ascii=False) if payload is not None else "{}"
        return (
            f"【外部 Webhook 触发】id={wh.id}\n"
            f"事件负载：{payload_json}\n\n"
            f"请按以下任务处理：{wh.task}"
        )


# 模块级单例（与 api/routes/*.py、cli handler 共享）
webhook_manager = WebhookManager()
