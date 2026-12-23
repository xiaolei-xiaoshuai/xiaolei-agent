# tests/regress/test_regress_read_agent_history_files_read.py
"""回归: read_agent_history 的 partial 行展示 files_read 字段。

根因: 子代理中途被 kill/超时时, spawn.py 的 partial 块带 files_read
(已读文件清单), 但 read_agent_history 的 <partial> 展示行只印 rounds_done/
phase/error, 主代理看不到断点续接所需的文件清单。修复: tool_registry.py
的 partial 行在 files_read 非空时追加 "files_read=N"。

守卫目标 (hermetic: tmp SQLite + 假 session manager, 无 LLM / 无网络):
  1) partial 含 files_read 非空 → partial 行出现 "files_read=N"
  2) partial 含 files_read 为空列表 → partial 行不出现 "files_read="
  3) partial 无 files_read 键 → partial 行不出现 "files_read="
"""
import asyncio

import pytest

import core.memory.session_db_standard as sdb_mod
import core.multi_agent_v2.tools.tool_registry as tr_mod


@pytest.fixture()
def db(monkeypatch, tmp_path):
    """C8 迁移（未删用例）：read_agent_history 已翻 JSONL-first。账本 root 指到
    不存在的 tmp 子目录 → 账本恒空 → 本文件的 SQLite 路径断言照旧生效
    （hermetic，不读生产 ~/.xiaolei/history）。"""
    import core.memory.conversation_ledger as cl
    monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "no_ledger")
    monkeypatch.setattr(sdb_mod, "SESSION_DB_PATH", str(tmp_path / "read_hist.db"))
    return sdb_mod.StandardSessionDB()


class _FakeSess:
    def __init__(self, state="running", phase="acting", partial=None):
        self.state = state
        self.phase = phase
        self.metadata = {"partial": partial} if partial else {}


class _FakeMgr:
    def __init__(self, sessions=None):
        self._sessions = sessions or {}

    def get(self, sid):
        return self._sessions.get(sid)


def _patch_mgr(monkeypatch, sessions=None):
    import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeMgr(sessions))


def _seed(db, sid, n):
    for i in range(n):
        if i % 3 == 0:
            db.record_message(sid, "user", f"流水{i:02d}")
        elif i % 3 == 1:
            db.record_message(sid, "assistant", f"流水{i:02d}")
        else:
            db.record_message(sid, "tool", f"[read_file] 流水{i:02d}",
                              {"tool_name": "read_file", "success": True})


def _run(**args):
    return asyncio.run(tr_mod._handle_read_agent_history(args))


def test_partial_with_files_read_shows_count(db, monkeypatch):
    """1) partial.files_read 非空 → partial 行含 'files_read=N'。"""
    sid = "filesread001"
    _seed(db, sid, 3)
    db.upsert(sid, "error", parent_id="parent-1")
    files = ["src/a.py", "src/b.py", "README.md"]
    _patch_mgr(monkeypatch, {sid: _FakeSess(
        state="error", phase="acting",
        partial={"rounds_done": 2, "phase": "acting",
                 "error": "timeout", "files_read": files},
    )})

    out = _run(session_id=sid)
    assert out["ok"] is True, out
    text = out.get("result") or out.get("text") or str(out)
    assert "files_read=3" in text


def test_partial_empty_files_read_no_field(db, monkeypatch):
    """2) partial.files_read=[] → partial 行不含 'files_read='。"""
    sid = "filesread002"
    _seed(db, sid, 3)
    db.upsert(sid, "error", parent_id="parent-1")
    _patch_mgr(monkeypatch, {sid: _FakeSess(
        state="error", phase="acting",
        partial={"rounds_done": 1, "phase": "acting",
                 "error": "boom", "files_read": []},
    )})

    out = _run(session_id=sid)
    assert out["ok"] is True, out
    text = out.get("result") or out.get("text") or str(out)
    assert "files_read=" not in text


def test_partial_no_files_read_key_no_field(db, monkeypatch):
    """3) partial 无 files_read 键 → partial 行不含 'files_read='。"""
    sid = "filesread003"
    _seed(db, sid, 3)
    db.upsert(sid, "error", parent_id="parent-1")
    _patch_mgr(monkeypatch, {sid: _FakeSess(
        state="error", phase="acting",
        partial={"rounds_done": 1, "phase": "acting", "error": "x"},
    )})

    out = _run(session_id=sid)
    assert out["ok"] is True, out
    text = out.get("result") or out.get("text") or str(out)
    assert "files_read=" not in text
