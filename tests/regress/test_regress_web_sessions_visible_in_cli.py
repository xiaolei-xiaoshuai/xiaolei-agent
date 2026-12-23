"""回归守卫: 网页端会话能在 CLI /switch 里看到并切进去 (2026-10-26)。

用户现场: 网页端侧栏有「你会什么 #1b31de5d」，CLI `/switch 1b31de5d` 却报
“会话不存在”。根因是两套账本：

  - 网页端默认 `auto_approve=False` 走轻引擎，会话只写
    `state_dir()/ui_sessions.json`，不写 core 会话库；
  - CLI 的 `/switch`、`/sessions` 只读 `session_standard.db`。

本守卫锁住 `core/ui_session_bridge.py` 的补桥行为：
  ① 网页消息导入会话库，标题/状态/原始时间可用；
  ② 重复导入幂等，不重复落账；
  ③ 网页继续聊 → 下次只补新增消息；
  ④ 已有核心账本（信任模式真核）的会话不被灌成双份；
  ⑤ `/switch <网页会话 id>` 真能切进去，chat_history 拿到对话；
  ⑥ 文件缺失/损坏不影响命令。
"""

import json
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler
from core import ui_session_bridge as bridge
from core.conversation_threads import ConversationThreadManager
from core.memory.session_db_standard import (
    SESSION_STATUS_COMPLETE,
    SESSION_STATUS_INTERRUPTED,
    StandardSessionDB,
)

SID = "1b31de5d"
WEB_ROWS = {
    SID: {
        "messages": [
            {"role": "user", "content": "你会什么"},
            {"role": "assistant", "content": "✅ 任务完成（共 1 轮）\n\n我能帮你做很多事情。"},
        ],
        "status": "idle",
        "created": 1793008927.019527,
        "updated": 1793009193.2209501,
    }
}


@pytest.fixture
def db(tmp_path):
    return StandardSessionDB(db_path=str(tmp_path / "session_standard.db"))


@pytest.fixture
def ui_file(tmp_path, monkeypatch):
    path = tmp_path / "ui_sessions.json"
    path.write_text(json.dumps(WEB_ROWS, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(bridge, "_ui_sessions_file", lambda: path)
    return path


def _read_msgs(db, sid=SID):
    return [(m["role"], m["content"]) for m in db.get_messages(sid, limit=100)]


def test_import_web_session_creates_core_row_and_messages(db, ui_file):
    assert bridge.import_ui_sessions(db=db) == 2

    row = db.get_session_row(SID)
    assert row is not None
    assert row["status"] == SESSION_STATUS_COMPLETE
    # 原始时间保留: 10/24 的老对话不能在 /switch 里显示成“刚刚”
    expected = datetime.fromtimestamp(1793009193.2209501).isoformat(timespec="seconds")
    assert row["updated_at"] == expected
    assert db.get_messages(SID)[0]["created_at"] == expected

    assert _read_msgs(db) == [
        ("user", "你会什么"),
        ("assistant", "✅ 任务完成（共 1 轮）\n\n我能帮你做很多事情。"),
    ]
    assert ConversationThreadManager(db=db).session_title(SID) == "你会什么"


def test_import_is_idempotent(db, ui_file):
    assert bridge.import_ui_sessions(db=db) == 2
    assert bridge.import_ui_sessions(db=db) == 0
    assert db.count_messages(SID) == 2


def test_import_only_appends_new_web_messages(db, ui_file):
    assert bridge.import_ui_sessions(db=db) == 2

    rows = json.loads(ui_file.read_text(encoding="utf-8"))
    rows[SID]["messages"] += [
        {"role": "user", "content": "再搜一下热搜"},
        {"role": "assistant", "content": "已搜到最新热搜。"},
    ]
    rows[SID]["updated"] = 1793009999
    ui_file.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    assert bridge.import_ui_sessions(db=db) == 2
    assert db.count_messages(SID) == 4
    assert _read_msgs(db)[-2:] == [
        ("user", "再搜一下热搜"),
        ("assistant", "已搜到最新热搜。"),
    ]


def test_existing_core_session_is_not_duplicated(db, ui_file):
    """信任模式真核已经把这段对话落过账 → 补桥只记位点，不灌第二份。"""
    db.upsert(SID, status=SESSION_STATUS_COMPLETE, meta={"task": "真核任务"})
    db.record_message(SID, "user", "你会什么")
    db.record_message(SID, "assistant", "✅ 任务完成（共 1 轮）\n\n我能帮你做很多事情。")

    assert bridge.import_ui_sessions(db=db) == 0
    assert db.count_messages(SID) == 2
    meta = json.loads(db.get_session_row(SID)["meta_json"])
    assert meta["ui_synced_count"] == 2
    assert meta["task"] == "真核任务"  # 不覆盖 CLI 侧已有标题


def test_import_preserves_archive_and_model_config(db, ui_file):
    """补桥只该补消息，不能把 CLI 侧的归档标记/模型配置顺手清空。"""
    db.upsert(
        SID,
        status=SESSION_STATUS_INTERRUPTED,
        lifecycle_flags={"archive": True},
        model_config={"model": "cli-model"},
        meta={"task": "旧任务"},
    )
    # 纯网页会话 (无核心消息): 允许网页端 idle → complete 状态覆盖。
    # 有核心消息时 (existing > 0) 状态归 CLI 侧, 网页 idle 不得降级 running。

    assert bridge.import_ui_sessions(db=db) == 2

    row = db.get_session_row(SID)
    assert json.loads(row["lifecycle_flags"]) == {"archive": True}
    assert json.loads(row["model_config"]) == {"model": "cli-model"}
    # 纯网页会话: 状态按网页端 idle 推 (assistant 收尾 → complete)
    assert row["status"] == SESSION_STATUS_COMPLETE
    assert db.count_messages(SID) == 2


def test_switch_to_web_session_loads_history(ui_file, db):
    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.thread_manager = ConversationThreadManager(db=db)

    SessionHandler(cli).handle_switch(CommandParser().parse(f"/switch {SID}"))

    assert cli.session_id == SID
    assert [m["role"] for m in cli.chat_history] == ["user", "assistant"]
    assert cli.chat_history[0]["content"] == "你会什么"


def test_switch_to_empty_web_session_creates_row(tmp_path, db, monkeypatch):
    """网页端刚点“新会话”还没说话：批量补桥跳过，但 /switch <id> 要能切进去。"""
    ui = tmp_path / "empty.json"
    ui.write_text(json.dumps({
        "d32c3b70": {
            "messages": [],
            "status": "idle",
            "created": 1793019400.989564,
            "updated": 1793019400.989564,
        }
    }), encoding="utf-8")
    monkeypatch.setattr(bridge, "_ui_sessions_file", lambda: ui)

    # 批量补桥不制造空壳（否则 /switch 列表会被空会话刷屏）
    assert bridge.import_ui_sessions(db=db) == 0
    assert db.get_session_row("d32c3b70") is None

    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.thread_manager = ConversationThreadManager(db=db)

    SessionHandler(cli).handle_switch(CommandParser().parse("/switch d32c3b70"))

    assert cli.session_id == "d32c3b70"
    assert cli.chat_history == []
    row = db.get_session_row("d32c3b70")
    assert row is not None
    assert db.count_messages("d32c3b70") == 0
    assert "d32c3b70" in ConversationThreadManager(db=db).session_title("d32c3b70")


def test_targeted_import_unknown_id_is_false(db, ui_file):
    assert bridge.import_ui_session("does-not-exist", db=db) is False
    assert db.get_session_row("does-not-exist") is None


def test_web_idle_status_does_not_degrade_running_cli_session(db, ui_file):
    """核心会话在 CLI 侧仍 running, 用户却在网页端同 id 发过言 (ui_sessions.json)。

    2026-10-27 现场: /switch 69229af4 显示「已完成」, 子代理区 7 个里 5 个 error,
    主进程其实还在跑 (轮次 1/15) —— 补桥把网页端的 idle 当成会话生命周期事实,
    把 CLI 侧 running 覆盖成了 complete, 用户误判任务已结束没结果。

    场景: CLI 侧已落消息但补桥从未记位点 (meta 无 ui_synced_count) →
    现有短路路径 (existing > 0 and _META_SYNC_KEY not in meta) 视为已同步,
    只补位点, 消息不重复灌, 状态按 CLI 侧保留。这里验证:
    - 状态保持 running (网页 idle 不降级)
    - 消息数不膨胀 (短路路径不灌第二份)
    - ui_synced_count 已记位点 (下次补桥只补新增)
    """
    db.upsert(
        SID,
        status="running",
        lifecycle_flags={},
        model_config={},
        meta={"task": "CLI 任务", "source": "cli"},
    )
    db.record_message(SID, "user", "你会什么")
    db.record_message(SID, "assistant", "✅ 任务完成（共 1 轮）\n\n我能帮你做很多事情。")
    # 不记 ui_synced_count 位点 → 补桥走"existing > 0 且无位点" 短路路径,
    # 视为已同步, 只补位点 (不灌消息, 不改状态)。

    assert bridge.import_ui_sessions(db=db) == 0

    row = db.get_session_row(SID)
    # 网页端 idle 不得把 CLI running 降级
    assert row["status"] == "running", (
        f"网页端 idle 把 CLI running 降级成了 {row['status']!r} — /switch 会显示"
        f"「已完成」, 用户误判任务结束没结果 (2026-10-27 69229af4 现场)"
    )
    # 消息不膨胀 (短路路径不灌第二份)
    assert db.count_messages(SID) == 2
    meta = json.loads(row["meta_json"])
    assert meta["ui_synced_count"] == 2  # 位点已补
    assert meta["task"] == "CLI 任务"  # CLI 侧任务标题不被网页端覆盖

    # 验证幂等: 第二次补桥直接无新消息 (位点已在, 网页侧仍 2 条)
    assert bridge.import_ui_sessions(db=db) == 0
    assert db.get_session_row(SID)["status"] == "running"


def test_missing_or_broken_ui_file_is_noop(tmp_path, db, monkeypatch):
    missing = tmp_path / "nope.json"
    monkeypatch.setattr(bridge, "_ui_sessions_file", lambda: missing)
    assert bridge.import_ui_sessions(db=db) == 0

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(bridge, "_ui_sessions_file", lambda: broken)
    assert bridge.import_ui_sessions(db=db) == 0
