"""ui_session_bridge.py — 网页端会话 → CLI 会话库的单向补齐桥（2026-10-26）。

## 为什么需要

网页端（``api/routes/session_adapter.py``）把会话存在
``state_dir()/ui_sessions.json``；CLI 的 ``/switch``、``/sessions`` 只读
``session_standard.db``。网页端新建会话默认 ``auto_approve=False``，走轻引擎，
压根不写 core 账本 —— 于是网页里明明有对话，CLI 却报“会话不存在”。

这里在 CLI 读会话库前做一次幂等补齐：

  - 只搬 ``user`` / ``assistant`` 人话（网页端也只存这两种）；
  - ``meta.ui_synced_count`` 记已同步到第几条 → 网页继续聊，下次 ``/switch``
    只补新增消息；
  - 已有核心账本消息、但还没有同步位点的会话（信任模式真核已落账）→ 只记位点，
    不重复搬，避免工具流水会话被灌成双份；
  - 保留网页端会话的原始时间，避免 10/24 的老对话全部显示成“刚刚”，把真正
    最近的 CLI 会话挤出 ``/switch`` 的最近 15 条。

反方向（CLI 会话出现在网页侧栏）不在本模块：那需要网页端读会话库，改动面在
API/UI 层，等单独评估。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.memory.session_db_standard import (
    SESSION_STATUS_COMPLETE,
    SESSION_STATUS_INTERRUPTED,
    StandardSessionDB,
)

logger = logging.getLogger(__name__)

_META_SYNC_KEY = "ui_synced_count"


def _ui_sessions_file() -> Path:
    """网页端会话文件 — 每次调用懒解析 ``state_dir()``（测试覆盖即时生效）。"""
    from core.paths import state_dir

    return state_dir() / "ui_sessions.json"


def _iso_from_epoch(value: Any) -> Optional[str]:
    """网页端时间戳（epoch 秒）→ 会话库的本地 ISO 字符串；坏值返回 None。"""
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def _load_ui_rows(path: Path) -> Dict[str, Any]:
    """读网页端会话文件；缺失/坏 JSON 都当空，不让某个坏文件拖垮 /switch。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _human_messages(session: Dict[str, Any]) -> List[Dict[str, str]]:
    """只取能进 chat_history 的人话，工具流水/空内容一律丢。"""
    out: List[Dict[str, str]] = []
    for m in session.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        content = str(m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            out.append({"role": role, "content": content})
    return out


def _title(msgs: List[Dict[str, str]]) -> str:
    """会话标题 = 第一条用户消息压成一行（网页端没有 title 字段）。"""
    for m in msgs:
        if m["role"] == "user":
            return " ".join(m["content"].split())[:100]
    return " ".join(msgs[0]["content"].split())[:100] if msgs else ""


def _json_obj(value: Any) -> Dict[str, Any]:
    """把 DB 里的 JSON 文本列解成 dict；坏值当空，不让补桥炸掉。"""
    if isinstance(value, dict):
        return value
    try:
        obj = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return obj if isinstance(obj, dict) else {}


def _meta(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return _json_obj((row or {}).get("meta_json"))


def _status_for(session: Dict[str, Any], msgs: List[Dict[str, str]]) -> str:
    """网页端状态 → 会话库状态。

    网页端 ``status=running`` 只代表那个浏览器会话可能还在跑；CLI 并不知道它的
    进程是否还活着，按「未完成」处理最安全（可续接，且不会假装已完成）。
    已经以助手答复收尾的会话记「已完成」。
    """
    if str(session.get("status") or "").lower() == "running":
        return SESSION_STATUS_INTERRUPTED
    if msgs and msgs[-1]["role"] == "assistant":
        return SESSION_STATUS_COMPLETE
    return SESSION_STATUS_INTERRUPTED


def _import_one(
    db: StandardSessionDB,
    sid: str,
    session: Dict[str, Any],
    msgs: List[Dict[str, str]],
    *,
    allow_empty: bool = False,
) -> int:
    row = db.get_session_row(sid)
    meta = _meta(row)
    # upsert 的 ON CONFLICT 会覆盖这两个列；补桥只该补消息，不能顺手把
    # CLI 侧的归档标记/模型配置清空。
    lifecycle = _json_obj((row or {}).get("lifecycle_flags"))
    model_cfg = _json_obj((row or {}).get("model_config"))

    if not msgs:
        # 网页端刚点“新会话”、还没说话的会话：常规批量补桥跳过（避免空壳
        # 刷屏 /switch 列表）；只有用户明确 /switch <id> 时才定向补一行。
        if not allow_empty or row:
            return 0
        created = _iso_from_epoch(session.get("created"))
        updated = _iso_from_epoch(session.get("updated")) or created
        title = f"网页会话 {sid}"
        db.upsert(
            sid,
            status=SESSION_STATUS_INTERRUPTED,
            lifecycle_flags=lifecycle,
            model_config=model_cfg,
            meta={"task": title, "display_name": title, "source": "web",
                  _META_SYNC_KEY: 0},
            created_at=created,
            updated_at=updated,
        )
        return 0

    try:
        synced = int(meta.get(_META_SYNC_KEY) or 0)
    except (TypeError, ValueError):
        synced = 0
    existing = db.count_messages(sid)

    # 同步位点比实际消息还多（CLI 侧删过消息）→ 从头补，别静默丢内容。
    if synced > len(msgs) or (existing == 0 and synced > 0):
        synced = 0

    if existing > 0 and _META_SYNC_KEY not in meta:
        # 真核（信任模式）已经落过账，但没有同步位点：视为已同步，
        # 只补位点。否则同一段对话会在库里出现两份。
        meta[_META_SYNC_KEY] = len(msgs)
        meta.setdefault("source", "web")
        db.upsert(
            sid,
            status=(row or {}).get("status") or SESSION_STATUS_INTERRUPTED,
            parent_id=(row or {}).get("parent_id"),
            lifecycle_flags=lifecycle,
            model_config=model_cfg,
            meta=meta,
            updated_at=(row or {}).get("updated_at"),
        )
        return 0

    new_msgs = msgs[synced:]
    if not new_msgs:
        return 0

    created = _iso_from_epoch(session.get("created"))
    updated = _iso_from_epoch(session.get("updated")) or created

    # 已有核心账本消息（真核会话）时，网页端"同步补齐"不得**降级**它的状态：
    # sessions.status 是 CLI 侧的生命周期事实（running = 进程还在跑），网页端只
    # 知道自己那个浏览器标签闲下来了 (idle)，并不知道 CLI 进程还活着没。若拿
    # 网页端 idle 去翻 CLI 侧 running 的状态，/switch 会显示「已完成」— 用户误判
    # 任务已结束没结果，实际进程还在跑（2026-10-27 69229af4 现场）。
    # 纯网页会话 (无核心账本消息) 不受影响，仍按网页端状态推。
    _keep_cli_status = row is not None and existing > 0
    if not row:
        target_status = _status_for(session, msgs)
    elif _keep_cli_status:
        target_status = row.get("status") or SESSION_STATUS_INTERRUPTED
    else:
        # 有会话行但无核心消息 (空壳/纯网页): 允许网页端状态覆盖。
        target_status = _status_for(session, msgs)

    if not row:
        meta = {"task": _title(msgs), "source": "web"}
        db.upsert(
            sid,
            status=target_status,
            lifecycle_flags=lifecycle,
            model_config=model_cfg,
            meta=meta,
            created_at=created,
            updated_at=updated,
        )
    else:
        # 已有会话（例如网页端之前同步过、CLI 又继续聊过）：
        # 保留 CLI 侧的任务标题/状态/最近活动，只追加网页端的新消息。
        meta.setdefault("task", _title(msgs))
        meta.setdefault("source", "web")

    for m in new_msgs:
        db.record_message(sid, m["role"], m["content"], created_at=updated)

    meta[_META_SYNC_KEY] = len(msgs)
    db.upsert(
        sid,
        status=target_status,
        parent_id=(row or {}).get("parent_id"),
        lifecycle_flags=lifecycle,
        model_config=model_cfg,
        meta=meta,
        updated_at=(row or {}).get("updated_at") or updated,
    )
    return len(new_msgs)


def import_ui_sessions(db: Optional[StandardSessionDB] = None) -> int:
    """把网页端 ``ui_sessions.json`` 的新消息补进会话库，返回新增消息条数。

    幂等：重复调用只补 ``ui_synced_count`` 之后的新消息。任何单条会话的失败
    只记 debug 日志，不影响 ``/switch`` / ``/sessions`` 本身。
    """
    rows = _load_ui_rows(_ui_sessions_file())
    if not rows:
        return 0
    if db is None:
        db = StandardSessionDB()

    imported = 0
    for sid, session in rows.items():
        if not sid or not isinstance(session, dict):
            continue
        msgs = _human_messages(session)
        if not msgs:
            continue
        try:
            imported += _import_one(db, str(sid), session, msgs)
        except Exception as e:  # noqa: BLE001 — 补桥失败不能拖垮命令
            logger.debug("网页会话 %s 同步失败: %s", sid, e)
    return imported


def import_ui_session(sid: str, db: Optional[StandardSessionDB] = None) -> bool:
    """定向补一个网页会话（含“刚新建、还没说话”的空会话），成功返回 True。

    批量 ``import_ui_sessions`` 故意跳过空会话，避免空壳刷屏 ``/switch`` 列表；
    但用户明确 ``/switch d32c3b70`` 时，哪怕它还没说过话，也应该能切进去，
    所以这里允许空会话落一行（标题显示为「网页会话 d32c3b70」）。
    """
    rows = _load_ui_rows(_ui_sessions_file())
    session = rows.get(sid)
    if not isinstance(session, dict):
        return False
    if db is None:
        db = StandardSessionDB()
    try:
        _import_one(db, str(sid), session, _human_messages(session), allow_empty=True)
    except Exception as e:  # noqa: BLE001
        logger.debug("网页会话 %s 定向同步失败: %s", sid, e)
        return False
    return db.get_session_row(sid) is not None
