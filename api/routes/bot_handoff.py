# api/routes/bot_handoff.py
"""bot 间交接 8 态状态机 + per-bot 忙排队（OMB coordinate_bots 对照, xlb MVP, 2026-12-12 用户拍板）。

OMB coordinator.ts L24 八态: source → queued → running → waiting → resume → completed/failed/cancelled
xlb 语义映射:
- source   : 交接记录已建（任务书到手, 尚未取到 B 的执行槽）
- queued   : 目标 bot B 正忙（另一条交接在跑）, 本条按 per-bot FIFO 排队
- running  : B 的子代理已派出去、在跑
- waiting  : 子代理跑完, 结果抽取 / 待回流发起方
- resume   : 结果定向私回发起方（coordinate_bots 工具输出 / @ 回复正文）
- completed/failed/cancelled: 终态

「busy bots queue」: 同一目标 bot 的并发交接**串行**执行（FIFO）, 第二条起排队等待,
等位时记录进 queued、回复带 wait chip（「⏳ B 正忙, 排队 Ns 后接上这份」）。
OMB 语义「Results resume you automatically; do not poll or wait」= 发起方无需轮询,
本条回流由 acquire 等待完成那一刻自动进行（发起方被阻塞到拿到结果）。

红线（AGENTS.md provider_health 节）:
- **不用模块级 asyncio.Queue/Semaphore/Event**（绑 loop, 二次 asyncio.run → RuntimeError）。
  忙排队 = threading.Lock + deque + **在 async 上下文内创建的 per-waiter asyncio.Event**
  （Event 只在协程里 new, 天然绑当时运行的 loop）。
- 记录落盘 state_dir()/bot_handoffs/<id>.json（XIAOLEI_STATE_DIR 可覆盖 → 测试 hermetic）,
  永不写生产 ~/.xiaolei/（测试口径）。

环境:
- XIAOLEI_HANDOFF_QUEUE_WAIT: 排队等待上限秒, 默认 900; <=0 = 无限等（对齐 OMB「忙完自动接」）
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import uuid
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------- 八态 + 转移表（单一来源, 非法转移拒绝并留痕） ----------

S_SOURCE = "source"
S_QUEUED = "queued"
S_RUNNING = "running"
S_WAITING = "waiting"
S_RESUME = "resume"
S_COMPLETED = "completed"
S_FAILED = "failed"
S_CANCELLED = "cancelled"

HANDOFF_STATES = (
    S_SOURCE, S_QUEUED, S_RUNNING, S_WAITING,
    S_RESUME, S_COMPLETED, S_FAILED, S_CANCELLED,
)
TERMINAL_STATES = frozenset({S_COMPLETED, S_FAILED, S_CANCELLED})

_VALID_TRANSITIONS: Dict[str, frozenset] = {
    S_SOURCE: frozenset({S_QUEUED, S_RUNNING, S_FAILED, S_CANCELLED}),
    S_QUEUED: frozenset({S_RUNNING, S_FAILED, S_CANCELLED}),
    S_RUNNING: frozenset({S_WAITING, S_FAILED, S_CANCELLED}),
    S_WAITING: frozenset({S_RESUME, S_FAILED}),
    S_RESUME: frozenset({S_COMPLETED, S_FAILED}),
    S_COMPLETED: frozenset(),
    S_FAILED: frozenset(),
    S_CANCELLED: frozenset(),
}

# ---------- 记录（内存 LRU + 磁盘持久, 磁盘为重启后真相源） ----------

_MEMORY: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_MEMORY_CAP = 256


def _handoff_dir() -> Path:
    from core.paths import state_dir
    d = Path(state_dir()) / "bot_handoffs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _path_for(hid: str) -> Path:
    return _handoff_dir() / f"{hid}.json"


def _persist(rec: Dict[str, Any]) -> None:
    try:
        p = _path_for(rec["id"])
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(p)
    except Exception as e:  # 落盘失败不阻断交接（记录仍在内存）
        logger.warning("bot_handoff 记录落盘失败 %s: %s", rec.get("id"), e)


def _remember(rec: Dict[str, Any]) -> None:
    _MEMORY[rec["id"]] = rec
    _MEMORY.move_to_end(rec["id"])
    while len(_MEMORY) > _MEMORY_CAP:
        _MEMORY.popitem(last=False)


def new_handoff(
    initiator_sid: str,
    target_bot_id: str,
    target_bot_name: str,
    kind: str,
    brief: str,
    reply: str = "resume",
) -> Dict[str, Any]:
    """建一条交接记录（state=source）并落盘。返回活记录 dict（transition 原地改它）。"""
    rec: Dict[str, Any] = {
        "id": uuid.uuid4().hex[:12],
        "initiator_sid": str(initiator_sid or ""),
        "target_bot_id": str(target_bot_id or ""),
        "target_bot_name": str(target_bot_name or ""),
        "kind": str(kind or "work"),
        "reply": str(reply or "resume"),
        "brief": str(brief or "")[:500],
        "state": S_SOURCE,
        "created_at": time.time(),
        "updated_at": time.time(),
        "session_id": "",
        "provenance": "",
        "error": "",
        "queued_wait_s": 0.0,
        "result_ref": "",
    }
    _remember(rec)
    _persist(rec)
    return rec


def transition(rec: Dict[str, Any], new_state: str, **fields: Any) -> bool:
    """按转移表推进一步。非法转移拒绝（返回 False, 记录不变, 留 WARNING）。"""
    cur = rec.get("state", S_SOURCE)
    if new_state not in HANDOFF_STATES:
        logger.warning("bot_handoff 未知状态 %r（记录 %s）", new_state, rec.get("id"))
        return False
    if new_state not in _VALID_TRANSITIONS.get(cur, frozenset()):
        logger.warning("bot_handoff 非法转移 %s → %s（记录 %s）, 拒绝",
                       cur, new_state, rec.get("id"))
        return False
    rec["state"] = new_state
    rec["updated_at"] = time.time()
    for k, v in fields.items():
        if k in rec:
            rec[k] = v
    _remember(rec)
    _persist(rec)
    return True


def get_handoff(hid: str) -> Optional[Dict[str, Any]]:
    """取记录: 内存优先, 否则读盘（重启后仍在）。"""
    if not hid:
        return None
    r = _MEMORY.get(hid)
    if r is not None:
        return r
    from core.paths import state_dir
    p = Path(state_dir()) / "bot_handoffs" / f"{hid}.json"
    if p.exists():
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
            _remember(r)
            return r
        except Exception:
            return None
    return None


def list_handoffs(bot_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    """按 updated_at 倒序列出交接记录（磁盘为真相源, 重启后仍可查）。"""
    try:
        d = _handoff_dir()
    except Exception:
        return []
    if not d.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    for p in d.glob("*.json"):
        try:
            r = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if bot_id and r.get("target_bot_id") != bot_id:
            continue
        rows.append(r)
    rows.sort(key=lambda r: r.get("updated_at") or 0, reverse=True)
    return rows[: max(1, int(limit))]


def cancel_handoff(hid: str) -> Dict[str, Any]:
    """取消一条交接。MVP 只支持取消**排队中**（queued）的；
    running 等自然跑完（子代理软打断是另一套机制, 不在此口）; 终态幂等 ok。"""
    rec = get_handoff(hid)
    if rec is None:
        return {"ok": False, "state": "", "error": "交接记录不存在"}
    st = rec.get("state", "")
    if st in TERMINAL_STATES:
        return {"ok": True, "state": st, "error": ""}
    if st != S_QUEUED:
        return {"ok": False, "state": st,
                "error": f"{st} 态不可取消（MVP: 只取消排队中的; 运行中请等自然结束）"}
    with _lock:
        w = _HID_WAITER.get(hid)
        if w is not None and not w.cancelled:
            w.cancelled = True
            w.event.set()  # 唤醒等待方, 其 acquire 返回 queue_cancelled
    ok = transition(rec, S_CANCELLED, provenance="cancelled",
                    error="发起方取消了这条排队中的交接")
    return {"ok": ok, "state": rec.get("state", st),
            "error": "" if ok else "状态转移被拒（记录可能已终态）"}


# ---------- per-bot 忙排队（threading.Lock + deque + in-async per-waiter Event） ----------


class _Waiter:
    __slots__ = ("event", "cancelled", "granted", "handoff_id")

    def __init__(self, handoff_id: str):
        # 只在 async 上下文内创建（acquire_bot_slot 是 async）→ 绑当时 loop, 合红线
        self.event = asyncio.Event()
        self.cancelled = False
        self.granted = False
        self.handoff_id = handoff_id


_lock = threading.Lock()
_ACTIVE: Dict[str, bool] = {}          # bot_id → 执行槽是否被占
_WAITERS: Dict[str, "Deque[_Waiter]"] = {}   # bot_id → FIFO 等位队
_HID_WAITER: Dict[str, _Waiter] = {}   # handoff_id → 等位器（cancel 用）


def _queue_wait_cap() -> float:
    try:
        return float(os.environ.get("XIAOLEI_HANDOFF_QUEUE_WAIT", "900"))
    except (TypeError, ValueError):
        return 900.0


def _discard_waiter(bot_id: str, w: _Waiter, hid: str) -> None:
    """（持锁调用）摘除一个放弃等位的等待者。"""
    _HID_WAITER.pop(hid, None)
    dq = _WAITERS.get(bot_id)
    if dq is not None:
        try:
            dq.remove(w)
        except ValueError:
            pass


async def acquire_bot_slot(
    bot_id: str, handoff_id: str = "", wait_s: Optional[float] = None,
) -> Tuple[str, float]:
    """取 B 的执行槽（同一 bot 串行）。返回 (status, waited_s):
    - ("immediate", 0.0)     槽空闲, 直接拿到
    - ("queued_waited", x)  排过队拿到
    - ("queue_timeout", x)  等位超上限, 没拿到（调用方不得 release）
    - ("queue_cancelled", x) 等位中被 cancel_handoff 取消, 没拿到（调用方不得 release）
    拿到槽（前两种）的调用方必须 try/finally release_bot_slot(bot_id)。
    """
    cap = _queue_wait_cap() if wait_s is None else float(wait_s)
    w = _Waiter(handoff_id)
    with _lock:
        if not _ACTIVE.get(bot_id, False) and not _WAITERS.get(bot_id):
            _ACTIVE[bot_id] = True
            return "immediate", 0.0
        _WAITERS.setdefault(bot_id, deque()).append(w)
        if handoff_id:
            _HID_WAITER[handoff_id] = w
    t0 = time.monotonic()
    while True:
        with _lock:
            if w.cancelled:
                _HID_WAITER.pop(handoff_id, None)
                return "queue_cancelled", time.monotonic() - t0
        remain = None if cap <= 0 else cap - (time.monotonic() - t0)
        if remain is not None and remain <= 0:
            with _lock:
                _discard_waiter(bot_id, w, handoff_id)
            return "queue_timeout", time.monotonic() - t0
        try:
            await asyncio.wait_for(w.event.wait(), remain)
        except asyncio.TimeoutError:
            with _lock:
                if w.cancelled:
                    return "queue_cancelled", time.monotonic() - t0
                if w.granted:
                    # 截止瞬间恰好被放行: 槽已是我们的, 认下（防 slot 泄漏）
                    return "queued_waited", time.monotonic() - t0
                _discard_waiter(bot_id, w, handoff_id)
            return "queue_timeout", time.monotonic() - t0
        # event 被 set: 放行（holding slot）或被取消
        with _lock:
            if w.cancelled:
                return "queue_cancelled", time.monotonic() - t0
            _HID_WAITER.pop(handoff_id, None)
            return "queued_waited", time.monotonic() - t0


def release_bot_slot(bot_id: str) -> None:
    """B 的子代理跑完: 放槽, 队首等待者立即接手（跳过被取消/放弃的等位器）。"""
    with _lock:
        _ACTIVE[bot_id] = False
        dq = _WAITERS.get(bot_id)
        if not dq:
            _WAITERS.pop(bot_id, None)
            return
        while dq:
            nxt = dq.popleft()
            _HID_WAITER.pop(nxt.handoff_id, None)
            if nxt.cancelled:
                continue
            nxt.granted = True
            _ACTIVE[bot_id] = True
            nxt.event.set()
            return
        # 队里全是被取消的 → 槽归空, 下一个直接取


def bot_slot_free(bot_id: str) -> bool:
    """（锁内快照）B 现在空闲 = 无人在跑且无人排队。只用于观测/测试, 不作取槽依据。"""
    with _lock:
        return not _ACTIVE.get(bot_id, False) and not _WAITERS.get(bot_id)
