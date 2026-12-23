"""cross-session history index (search_history tool backend).

Maintains a JSON index of past sessions + per-session conversation files so
that past dialogue can be searched without re-scanning the whole ledger on
every startup.

On-disk layout (data_dir):
    index.json          {"version": 1, "sessions": [{sid, title, updated, count}]}
    sessions/<sid>.json {"sid", "title", "created", "updated", "messages": [
                           {"role": "user|assistant|tool", "text": "..."}]}

Note: the authoritative ledger for the current session is
ConversationLedger (conversation_ledger.py); this index is the *cross-session*
summary store that search_history() (tools/tools_search_history.py) reads.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List

DEFAULT_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "data")


class HistoryIndex:
    def __init__(self, data_dir: str = None):
        base = data_dir or os.path.join(os.path.dirname(__file__), "..", "..", "data")
        self.data_dir = os.path.abspath(base)
        self.sessions_dir = os.path.join(self.data_dir, "sessions")
        os.makedirs(self.sessions_dir, exist_ok=True)
        self._path = os.path.join(self.data_dir, "index.json")

    # ------------------------------------------------------------------ index
    def load_index(self) -> Dict[str, Any]:
        if not os.path.exists(self._path):
            return {"version": 1, "sessions": []}
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                idx = json.load(f)
            idx.setdefault("sessions", [])
            return idx
        except Exception:
            return {"version": 1, "sessions": []}

    def upsert_session(self, sid: str, title: str = "") -> None:
        idx = self.load_index()
        for s in idx["sessions"]:
            if s.get("sid") == sid:
                s["title"] = title or s.get("title") or sid
                s["updated"] = time.time()
                break
        else:
            idx["sessions"].append({"sid": sid, "title": title or sid, "created": time.time(), "updated": time.time(), "count": 0})
        self._save_index(idx)

    def bump(self, sid: str, delta: int = 1) -> None:
        idx = self.load_index()
        for s in idx["sessions"]:
            if s.get("sid") == sid:
                s["updated"] = time.time()
                s["count"] = int(s.get("count", 0)) + delta
                break
        self._save_index(idx)

    def _save_index(self, idx: Dict[str, Any]) -> None:
        os.makedirs(os.path.dirname(self._path), exist_ok=True)
        with open(self._path, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False, indent=2)

    # -------------------------------------------------------------- sessions
    def session_file(self, sid: str) -> str:
        return os.path.join(self.sessions_dir, f"{sid}.json")

    def load_session(self, sid: str) -> Dict[str, Any]:
        p = self.session_file(sid)
        if not os.path.exists(p):
            return {"sid": sid, "messages": []}
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"sid": sid, "messages": []}

    def append_messages(self, sid: str, messages: List[Dict[str, Any]]) -> None:
        doc = self.load_session(sid)
        doc.setdefault("messages", []).extend(messages)
        doc["updated"] = time.time()
        p = self.session_file(sid)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
        self.upsert_session(sid, doc.get("title", ""))
        self.bump(sid, len(messages))

    def list_sessions(self, limit: int = 20) -> List[Dict[str, Any]]:
        idx = self.load_index()
        return list(reversed(idx["sessions"][-limit:]))

    # ---------------------------------------------------------------- search
    def search(self, query: str, limit: int = 10, role: str = None) -> List[Dict[str, Any]]:
        """Keyword search across all past sessions (case-insensitive, AND)."""
        q = (query or "").strip().lower()
        if not q:
            return []
        tokens = q.split()
        results: List[Dict[str, Any]] = []
        for sess in self.list_sessions(limit=200):
            sid = sess.get("sid")
            doc = self.load_session(sid)
            for m in doc.get("messages", []):
                if role and m.get("role") != role:
                    continue
                text = str(m.get("text", ""))
                low = text.lower()
                if all(t in low for t in tokens):
                    results.append({
                        "sid": sid,
                        "title": sess.get("title", ""),
                        "role": m.get("role"),
                        "text": text,
                        "updated": doc.get("updated", sess.get("updated", 0)),
                    })
        results.sort(key=lambda x: x.get("updated", 0), reverse=True)
        return results[:limit]

    def recent(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Most recent sessions with their last few messages."""
        out: List[Dict[str, Any]] = []
        for sess in self.list_sessions(limit=limit):
            sid = sess.get("sid")
            doc = self.load_session(sid)
            msgs = doc.get("messages", [])
            out.append({
                "sid": sid,
                "title": sess.get("title", ""),
                "updated": doc.get("updated", sess.get("updated", 0)),
                "last_messages": msgs[-3:],
            })
        return out

    def stats(self) -> Dict[str, Any]:
        idx = self.load_index()
        sessions = idx.get("sessions", [])
        total_msgs = 0
        for s in sessions:
            total_msgs += len(self.load_session(s.get("sid", "")).get("messages", []))
        return {
            "data_dir": self.data_dir,
            "session_count": len(sessions),
            "total_messages": total_msgs,
            "sessions": self.list_sessions(limit=50),
        }


if __name__ == "__main__":
    hi = HistoryIndex()
    demo_sid = "demo"
    hi.append_messages(demo_sid, [
        {"role": "user", "text": "帮我分析 core/memory 目录"},
        {"role": "assistant", "text": "好的，记忆子系统包含 ledger/compactor/index。"},
    ])
    print(hi.search("memory"))
    print(hi.stats())
