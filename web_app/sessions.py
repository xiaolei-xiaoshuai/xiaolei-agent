"""web_app/sessions.py — 会话状态: 消息历史 + SSE 订阅 + 审批门, JSONL 落盘

penguin 精髓: 文件层是事实来源 (traces/*.jsonl), server 只持索引。
这里本地单机: 会话消息存 ~/.xiaolei/web_sessions/<id>.jsonl, 恢复读回。
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

DATA_DIR = Path(os.path.expanduser("~/.xiaolei/web_sessions"))


@dataclass
class Session:
    id: str
    title: str = "新会话"
    model: str = ""
    auto_approve: bool = False
    messages: List[dict] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    forked_from: str = ""
    # 运行态
    status: str = "idle"            # idle | running | compacting
    stop_requested: bool = False   # Stop 按钮 → 引擎每轮检查
    gate: Optional[Any] = None   # ApprovalGate (server 注入)
    subscribers: Set[asyncio.Queue] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def to_index_row(self) -> dict:
        return {
            "id": self.id, "title": self.title, "model": self.model,
            "status": self.status, "turns": len([m for m in self.messages if m["role"] == "user"]),
            "created_at": self.created_at, "forked_from": self.forked_from,
        }

    def persist(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        f = DATA_DIR / f"{self.id}.jsonl"
        with f.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps({"meta": {"id": self.id, "title": self.title,
                                          "model": self.model, "forked_from": self.forked_from,
                                          "created_at": self.created_at}},
                                ensure_ascii=False) + "\n")
            for m in self.messages:
                fh.write(json.dumps(m, ensure_ascii=False) + "\n")

    @classmethod
    def load(cls, sid: str) -> Optional["Session"]:
        f = DATA_DIR / f"{sid}.jsonl"
        if not f.exists():
            return None
        s = cls(id=sid)
        try:
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line:
                    continue
                obj = json.loads(line)
                if "meta" in obj:
                    meta = obj["meta"]
                    s.title = meta.get("title", "新会话")
                    s.model = meta.get("model", "")
                    s.forked_from = meta.get("forked_from", "")
                    s.created_at = meta.get("created_at", time.time())
                else:
                    s.messages.append(obj)
        except Exception:  # noqa: BLE001
            return None
        return s


class SessionStore:
    def __init__(self) -> None:
        self._sessions: Dict[str, Session] = {}

    def get_or_create(self, model: str = "", auto_approve: bool = False) -> Session:
        sid = uuid.uuid4().hex[:8]
        s = Session(id=sid, model=model, auto_approve=auto_approve)
        self._sessions[sid] = s
        s.gate = _make_gate()
        s.persist()
        return s

    def get(self, sid: str) -> Optional[Session]:
        s = self._sessions.get(sid)
        if s is None:
            s = Session.load(sid)
            if s:
                s.gate = _make_gate()
                self._sessions[sid] = s
        return s

    def all_rows(self) -> List[dict]:
        rows = []
        for s in self._sessions.values():
            rows.append(s.to_index_row())
        return sorted(rows, key=lambda r: -r["created_at"])

    def fork(self, src_id: str, at_msg_index: int = -1) -> Optional[Session]:
        src = self.get(src_id)
        if src is None:
            return None
        new_id = uuid.uuid4().hex[:8]
        s = Session(id=new_id, title=src.title, model=src.model,
                    auto_approve=src.auto_approve, forked_from=src_id)
        cutoff = at_msg_index if 0 <= at_msg_index < len(src.messages) else len(src.messages)
        s.messages = [dict(m) for m in src.messages[:cutoff]]
        s.gate = _make_gate()
        self._sessions[new_id] = s
        s.persist()
        return s

    def delete(self, sid: str) -> bool:
        s = self._sessions.pop(sid, None)
        if s:
            try:
                (DATA_DIR / f"{sid}.jsonl").unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
            return True
        return False


def _make_gate():
    from .engine import ApprovalGate
    return ApprovalGate()


STORE = SessionStore()
