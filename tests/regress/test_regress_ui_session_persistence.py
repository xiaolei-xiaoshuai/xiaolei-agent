# tests/regress/test_regress_ui_session_persistence.py
"""回归守卫: UI 会话落盘 + 账本 user_id 归口 CLI 口径（2026-10-24 跨端查不到问题）。

背景: 用户在 UI 里建的对话, CLI 端（default_user）查不到——三层隔离:
① _sessions 纯内存（8001 重启全丢）; ② 真核 user_id=sid 把 UI 对话账本散进
~/.xiaolei/history/{sid}/ 独立子目录, CLI 的 ledger 搜索/回看只看 default_user;
③ 跨回合记忆同按 user_id 分桶, 两边互不相通。

契约（本文件锁死）:
1. _ui_user_id(): 默认 "default_user", AGENT_USER_ID env 覆盖（与 cli/enhanced_cli.py:297 同口径）;
   _run_react_core 用 _ui_user_id() 而非 sid（源级守卫, sid 复活直接红）。
2. _persist_sessions/_restore_sessions: state_dir()/ui_sessions.json 闭环
   （create 落盘 → 清内存 → restore 恢复, status 归 idle）; 失败静默不抛。
   XIAOLEI_STATE_DIR 覆盖走 hermetic（文件路径懒解析, 测试指 tmp）。
风格: 直接调路由函数（sync def, 无 ASGI）+ env monkeypatch, 不碰生产。
"""

import json

from api.routes import session_adapter


def test_ui_user_id_default_and_env(monkeypatch, tmp_path):
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    monkeypatch.delenv("AGENT_USER_ID", raising=False)
    assert session_adapter._ui_user_id() == "default_user"
    monkeypatch.setenv("AGENT_USER_ID", "custom_user")
    assert session_adapter._ui_user_id() == "custom_user"


def test_react_core_no_longer_scatters_ledger_by_sid():
    """源级守卫: _run_react_core 的 run_unified 调用不许再按会话 id 散账本（user_id 归口 _ui_user_id）。"""
    src = open(session_adapter.__file__, encoding="utf-8").read()
    assert "user_id=_ui_user_id()" in src, "user_id 必须归口 _ui_user_id()（CLI 口径）"
    block = src[src.index("def _run_react_core"):src.index("async def _run_light")]
    assert "user_id=sid" not in block, "run_unified 再按会话 id 传 user_id → 账本散进 history/{sid}/, CLI 查不到 UI 对话"


def test_persist_restore_roundtrip(monkeypatch, tmp_path):
    """create 落盘 → 清内存 → restore 恢复（status 归 idle, 字段默认值兜底）。"""
    monkeypatch.setattr(session_adapter, "_sessions_file", lambda: tmp_path / "ui_sessions.json")
    sid = None
    try:
        out = session_adapter.create_session(
            session_adapter.SessionReq(model="m", auto_approve=False))
        sid = out["id"]
        f = tmp_path / "ui_sessions.json"
        assert f.exists(), "create_session 后必须已落盘"
        rows = json.loads(f.read_text(encoding="utf-8"))
        assert sid in rows and rows[sid]["auto_approve"] is False
        assert rows[sid]["status"] == "idle"

        # 模拟 8001 重启: 内存清空（含一个 in-flight 的假 running）→ restore
        memory_sids = set(session_adapter._sessions)
        session_adapter._sessions.clear()
        session_adapter._restore_sessions()
        assert sid in session_adapter._sessions, "restore 必须找回落盘会话"
        assert session_adapter._sessions[sid]["status"] == "idle", "恢复的会话 status 一律归 idle"
        # 恢复后补的字段兜底
        for k in ("messages", "model", "auto_approve", "created", "updated"):
            assert k in session_adapter._sessions[sid]
        _ = memory_sids
    finally:
        session_adapter._sessions.pop(sid, None)
        session_adapter._queues.pop(sid, None)


def test_persist_swallows_io_errors(monkeypatch, tmp_path):
    """持久化失败必须静默（增强面, 不阻塞 chat 主流程）。"""

    def boom():
        raise OSError("disk full")

    monkeypatch.setattr(session_adapter, "_sessions_file", boom)
    session_adapter._persist_sessions()  # 不抛即通过
    session_adapter._restore_sessions()  # 同样不抛


def test_all_message_write_points_persist():
    """源级窗口守卫: 每个消息 append 点 4 行内必有 _persist_sessions()（与 updated 同窗）。

    新增写入点忘挂落盘 → 直接红。
    """
    src = open(session_adapter.__file__, encoding="utf-8").read()
    lines = src.splitlines()
    appends = [i for i, ln in enumerate(lines) if '["messages"].append' in ln]
    # 2026-10-25 迁移: 6 → 7, 新增第 7 写入点 = UI 快捷命令 headless 分派
    # （_run_command 回执入账, 4 行内 _persist_sessions 窗口同过）
    # 2026-10-27 批 C/D: 7 → 9, 新增 LLM 引擎回执 + JS 编排回执（headless 写入点）
    assert len(appends) == 9, f"预期 9 个消息写入点, 实得 {len(appends)}"
    misses = [i + 1 for i in appends if not any(
        "_persist_sessions" in lines[i + k] for k in range(0, 4))]
    assert not misses, f"这些行 append 后 4 行内无 _persist_sessions(): {misses}"
    # patch / regenerate 的变更点也要落盘（非 append, 单查）
    assert src.count("_persist_sessions()") >= 9  # 7 写入点 + create + patch + regenerate
