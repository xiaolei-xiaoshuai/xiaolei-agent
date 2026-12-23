# tests/regress/test_regress_session_hide_flag.py
"""回归守卫: 会话「隐藏」旗 hidden（2026-11-25 UI 软隐藏, 数据保留）。

背景: 用户在网页版/Electron 版「删除」会话, 但数据不许丢——ui_sessions.json 记录、
conversation_ledger、ui_tool_steps/{sid}.jsonl 必须原样保留, 只是从 UI 列表消失,
别的 agent（CLI / orchestrator / task-continuation）之后仍能查过去任务。

契约（本文件锁死）:
1. create 默认 hidden=False（内存 + 落盘）;
2. patch {hidden:True} 走既有 POST /sessions/{sid}/patch, flag 落盘（_persist_sessions 的
   {**s} 原子替换后存活）;
3. list_sessions / get_session 仍返回 hidden 会话（带 flag）——过滤只在前端壳, 非 UI 消费者契约不变;
4. patch {hidden:False} 恢复;
5. 老 ui_sessions.json（无 hidden 键）_restore_sessions 迁移 → 缺省 False, 不崩;
6. patch_session 不碰 ledger / ui_tool_steps（结构 + 行为双守卫）。

风格: 直接调 sync 路由函数 + monkeypatch _sessions_file/_ui_tool_steps_file 到 tmp_path, 不碰生产。
"""

import json

from api.routes import session_adapter


def _make_session() -> str:
    """造一个会话, 返回 sid（调用方负责 finally 清理）。"""
    out = session_adapter.create_session(session_adapter.SessionReq())
    return out["id"]


def _cleanup(sid: str) -> None:
    session_adapter._sessions.pop(sid, None)
    session_adapter._queues.pop(sid, None)


def test_create_defaults_hidden_false(monkeypatch, tmp_path):
    """create_session 出生即带 hidden=False（内存 + 落盘行）。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    sid = _make_session()
    try:
        assert session_adapter._sessions[sid]["hidden"] is False
        rows = json.loads((tmp_path / "ui_sessions.json").read_text(encoding="utf-8"))
        assert rows[sid]["hidden"] is False, "create 落盘行必须带 hidden 键"
    finally:
        _cleanup(sid)


def test_hide_persists_flag(monkeypatch, tmp_path):
    """patch {hidden:True} → 内存 + ui_sessions.json 该行 hidden==True。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    sid = _make_session()
    try:
        out = session_adapter.patch_session(sid, session_adapter.PatchReq(hidden=True))
        assert out["hidden"] is True
        assert session_adapter._sessions[sid]["hidden"] is True
        rows = json.loads((tmp_path / "ui_sessions.json").read_text(encoding="utf-8"))
        assert rows[sid]["hidden"] is True, "patch 后 _persist_sessions 必须把 flag 带进落盘"
        # 隐藏不改 status / updated（避免误标"最近写入"）
        assert rows[sid]["status"] == "idle"
    finally:
        _cleanup(sid)


def test_get_sessions_still_returns_hidden(monkeypatch, tmp_path):
    """硬规则: hidden 会话在 list_sessions / get_session 里仍在（带 flag）——非 UI 消费者照查。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    sid = _make_session()
    try:
        session_adapter.patch_session(sid, session_adapter.PatchReq(hidden=True))
        listing = {row["id"]: row for row in session_adapter.list_sessions()}
        assert sid in listing, "隐藏会话不许从 GET /api/sessions 消失"
        assert listing[sid]["hidden"] is True
        single = session_adapter.get_session(sid)
        assert single["hidden"] is True, "get_session 单取必须带 flag"
    finally:
        _cleanup(sid)


def test_restore_from_hidden(monkeypatch, tmp_path):
    """patch {hidden:False} 恢复 → 内存 + 落盘。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    sid = _make_session()
    try:
        session_adapter.patch_session(sid, session_adapter.PatchReq(hidden=True))
        out = session_adapter.patch_session(sid, session_adapter.PatchReq(hidden=False))
        assert out["hidden"] is False
        rows = json.loads((tmp_path / "ui_sessions.json").read_text(encoding="utf-8"))
        assert rows[sid]["hidden"] is False
        assert sid in {row["id"] for row in session_adapter.list_sessions()}
    finally:
        _cleanup(sid)


def test_persist_keeps_hidden_flag(monkeypatch, tmp_path):
    """专项: 内存已置位 → _persist_sessions() 的 tmp 原子替换后 flag 存活（{**s} 保键）。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    sid = _make_session()
    try:
        session_adapter._sessions[sid]["hidden"] = True  # 模拟内存置位（绕过 patch 路径）
        session_adapter._persist_sessions()
        rows = json.loads((tmp_path / "ui_sessions.json").read_text(encoding="utf-8"))
        assert rows[sid]["hidden"] is True
        assert rows[sid]["status"] == "idle", "status 强制 idle 不得连累 hidden"
    finally:
        _cleanup(sid)


def test_old_file_without_hidden_migrates(monkeypatch, tmp_path):
    """旧 ui_sessions.json（本特性前写的, 无 hidden 键）→ restore 不崩且缺省 False（老数据默认可见）。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    legacy_sid = "legacy01"
    (tmp_path / "ui_sessions.json").write_text(json.dumps({
        legacy_sid: {
            "messages": [], "model": "m", "auto_approve": True,
            "status": "idle", "created": 0.0, "updated": 0.0, "title": "", "bot": "",
        }
    }), encoding="utf-8")
    session_adapter._sessions.clear()
    session_adapter._restore_sessions()
    assert legacy_sid in session_adapter._sessions, "restore 必须找回老会话"
    assert session_adapter._sessions[legacy_sid].get("hidden", False) is False
    session_adapter._sessions.pop(legacy_sid, None)


def test_patch_session_does_not_touch_ledger_or_tool_steps(monkeypatch, tmp_path):
    """红线双守卫: patch 隐藏只许碰 _persist_sessions, 不许删/改 ledger 与 ui_tool_steps。

    ① 结构: patch_session 函数体源码里不得出现 ledger / 工具步写入符号;
    ② 行为: 追加过工具步的会话 patch 隐藏后, jsonl 仍在且内容不变。
    """
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    monkeypatch.setattr(
        session_adapter, "_ui_tool_steps_file",
        lambda sid: tmp_path / "ui_tool_steps" / f"{sid}.jsonl",
    )
    sid = _make_session()
    try:
        step = {"seq": 1, "tool": "execute_shell", "ok": True}
        session_adapter._append_tool_step(sid, step)
        steps_file = tmp_path / "ui_tool_steps" / f"{sid}.jsonl"
        before = steps_file.read_text(encoding="utf-8")
        assert before, "前置: 工具步必须已落盘"

        session_adapter.patch_session(sid, session_adapter.PatchReq(hidden=True))
        assert session_adapter._sessions[sid]["hidden"] is True
        assert steps_file.exists(), "隐藏会话不得删除 ui_tool_steps"
        assert steps_file.read_text(encoding="utf-8") == before, "隐藏不得改写 ui_tool_steps 内容"

        # ① 结构守卫: patch_session 体不得引用账本 / 工具步写入
        src = open(session_adapter.__file__, encoding="utf-8").read()
        block = src[src.index("def patch_session"):src.index("@router.get(\"/providers/health\")")]
        for forbidden in ("conversation_ledger", "_append_tool_step", "_ui_tool_steps_file", "os.remove", ".unlink"):
            assert forbidden not in block, f"patch_session 体不许出现 {forbidden!r}（隐藏≠删除）"
    finally:
        _cleanup(sid)


def test_list_get_flag_always_present(monkeypatch, tmp_path):
    """老会话内存记录缺 hidden 键时, list/get 两路仍恒带 flag（setdefault 归一）。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    sid = _make_session()
    try:
        del session_adapter._sessions[sid]["hidden"]  # 模拟本特性前建的会话
        listing = {row["id"]: row for row in session_adapter.list_sessions()}
        assert listing[sid]["hidden"] is False, "list_sessions 缺键必须归一 False"
        assert session_adapter.get_session(sid)["hidden"] is False, "get_session 缺键必须归一 False"
    finally:
        _cleanup(sid)
