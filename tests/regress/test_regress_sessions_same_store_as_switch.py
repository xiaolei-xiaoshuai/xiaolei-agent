"""回归守卫: `/sessions` 与 `/switch` 读**同一本账** (2026-10-19)。

## 用户反馈 + 诉求

写完"`/switch` 直接读真实会话"后, 用户追问"`/switch` 和 `/sessions` 有什么区别",
并明确要: **"把 Switch 和 Session 直接结合起来…看到一个地方就能切进去继续"**。

## 统一前后

| | 统一前 | 统一后 |
|---|---|---|
| `/switch` | sessions 表 (9368 条, 只显示 active 的 2 条) | sessions 表 (全部, 含在跑) |
| `/sessions` | `sessions/index.json` 老账本 (454 条, 只显示 completed 的 308 条) | **同一张表** |

老账本的致命问题: `session_id` 形如 `2026-10-19_183841_subagent_help`, 而表里的 id
是 8 位 hex —— **在 /sessions 里看到的名字拿去 /switch 根本切不过去**, 用户自然
觉得这两个命令"各说各话"。统一后: /sessions 里看到的 id 直接可以 `/switch` 过去。

老索引里仍有一批会话不在表里 (生产库实测 454 条里 137 条), 所以保留一个**只读**
出口 `/sessions --index` (明确标注"切不进去"), 不做静默的可见性回退。
"""

from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler
from core.conversation_threads import ConversationThreadManager
from core.memory.session_db_standard import StandardSessionDB


def _parse(s: str):
    return CommandParser().parse(s)


@pytest.fixture
def db(tmp_path):
    return StandardSessionDB(db_path=str(tmp_path / "s.db"))


@pytest.fixture
def cli(db):
    c = MagicMock()
    c.session_id = ""
    c.chat_history = []
    c.user_id = "test_user"
    c.thread_manager = ConversationThreadManager(db=db)
    return c


@pytest.fixture
def handler(cli):
    return SessionHandler(cli)


def _seed(db, sid, *, status="complete", task="任务", rows=2, display_name="", parent_id=None):
    meta = {"task": task}
    if display_name:
        meta["display_name"] = display_name
    # parent_id 必须在**创建时**给: upsert 的 ON CONFLICT 不会更新 parent_id
    db.upsert(sid, status=status, parent_id=parent_id, meta=meta)
    for i in range(rows):
        db.record_message(sid, "user" if i % 2 == 0 else "assistant", f"消息{i}")
    return sid


# ── 核心: 同一个来源 ─────────────────────────────────────────────────────────

def test_sessions_shows_session_that_old_index_would_hide(handler, db, capsys):
    """核心回归: `/sessions` 必须能看到**非 completed** 的真实会话。

    统一前 /sessions 只收 `status == "completed"` (老实现写死了 `if status ==
    "completed"`), 所以这条 interrupted 的会话在列表里根本不出现。
    """
    _seed(db, "sess1234", status="interrupted", task="半途而废的活")

    handler.handle_sessions(_parse("/sessions"))
    out = capsys.readouterr().out

    assert "sess1234" in out
    assert "半途而废的活" in out
    assert "未完成" in out


def test_sessions_and_switch_agree_on_the_same_session(handler, cli, db, capsys):
    """两个命令必须看到**同一条**会话 (同一来源), 且 /sessions 里的 id 能切过去。"""
    _seed(db, "both0001", status="running", task="同一条会话")

    handler.handle_sessions(_parse("/sessions --running"))
    out_sessions = capsys.readouterr().out
    assert "both0001" in out_sessions

    handler.handle_switch(_parse("/switch --running"))
    out_switch = capsys.readouterr().out
    assert "both0001" in out_switch

    # 关键: 从 /sessions 抄下来的 id 直接能切 (老账本时代这是不可能的)
    handler.handle_switch(_parse("/switch both0001"))
    capsys.readouterr()
    assert cli.session_id == "both0001"


# ── 过滤 / 开关 ──────────────────────────────────────────────────────────────

def test_sessions_keyword_filter_matches_task_text(handler, db, capsys):
    _seed(db, "kw1aaaaa", task="修复登录崩溃")
    _seed(db, "kw2bbbbb", task="写一份周报")

    handler.handle_sessions(_parse("/sessions 修复"))
    out = capsys.readouterr().out

    assert "kw1aaaaa" in out
    assert "kw2bbbbb" not in out


def test_keyword_search_looks_beyond_the_first_page(handler, db, capsys):
    """命中排在最近 15 条**之后**也必须搜得到。

    初版 bug: "先取最近 15 条, 再在 CLI 层过滤" → 第 16 条之后的命中报
    "没有匹配", 但那条会话明明在库里 (用户视角: 搜索坏了)。
    """
    from datetime import datetime, timedelta

    _seed(db, "target99", task="老会话 修电梯")
    for i in range(20):
        _seed(db, f"noise{i:03d}", task=f"新会话 {i}")
    old = (datetime.now() - timedelta(days=3)).isoformat(timespec="seconds")
    db._conn.execute("UPDATE sessions SET updated_at=? WHERE id='target99'", (old,))
    db._conn.execute("UPDATE messages SET created_at=? WHERE session_id='target99'", (old,))
    db._conn.commit()

    handler.handle_sessions(_parse("/sessions 电梯"))
    out = capsys.readouterr().out

    assert "target99" in out, "命中在 15 条之后就被漏掉了 (过滤发生在截断之后)"
    assert "匹配 1 条" in out, "没说清总共匹配几条"


def test_sessions_keyword_no_hit_says_so(handler, db, capsys):
    _seed(db, "kw1aaaaa", task="修复登录崩溃")
    handler.handle_sessions(_parse("/sessions 完全没有的词"))
    out = capsys.readouterr().out

    assert "没有匹配" in out
    assert "/recall" in out, "该指路语义检索"


def test_sessions_running_flag(handler, db, capsys):
    _seed(db, "run11111", status="running", task="在跑的")
    _seed(db, "done1111", status="complete", task="跑完的")

    handler.handle_sessions(_parse("/sessions --running"))
    out = capsys.readouterr().out

    assert "run11111" in out
    assert "done1111" not in out


def test_sessions_all_includes_children(handler, db, capsys):
    _seed(db, "parent01", task="父任务")
    _seed(db, "child001", task="子任务", rows=1, parent_id="parent01")

    handler.handle_sessions(_parse("/sessions"))
    assert "child001" not in capsys.readouterr().out

    handler.handle_sessions(_parse("/sessions --all"))
    assert "child001" in capsys.readouterr().out


# ── 老账本: 只读出口, 不提供切换 ─────────────────────────────────────────────

def test_sessions_index_flag_lists_legacy_and_says_not_switchable(handler, monkeypatch, tmp_path, capsys):
    import json

    import core.memory.session_manager as sm

    legacy = {
        "2026-10-16_235024_echo_hello": {
            "session_id": "2026-10-16_235024_echo_hello",
            "task": "打个招呼",
            "status": "completed",
            "created_at": "2026-10-16T23:50:24",
        }
    }
    root = tmp_path / "sessions"
    root.mkdir()
    (root / "index.json").write_text(json.dumps(legacy), encoding="utf-8")
    monkeypatch.setattr(sm, "session_root", lambda: root)

    handler.handle_sessions(_parse("/sessions --index"))
    out = capsys.readouterr().out

    assert "2026-10-16_235024_echo_hello" in out
    assert "切不进去" in out, "老账本的 id 不可切换, 必须说清楚"


def test_sessions_index_flag_missing_file_is_not_a_crash(handler, monkeypatch, tmp_path, capsys):
    import core.memory.session_manager as sm

    monkeypatch.setattr(sm, "session_root", lambda: tmp_path / "nope")
    handler.handle_sessions(_parse("/sessions --index"))
    assert "没有老索引" in capsys.readouterr().out


# ── 裸 MagicMock cli 也不能炸 (管理器回落单例的护栏) ────────────────────────

def test_bare_magicmock_cli_does_not_explode(monkeypatch, capsys):
    """测试里 cli 常是裸 MagicMock: `cli.thread_manager` 会自动变成 MagicMock,

    直接用它调真 API 会炸。`_resolve_thread_manager` 只认真的管理器, 其余回落单例。
    """
    from cli.handlers import session_handler as sh

    calls = {}

    class _FakeMgr:
        def session_overview(self, **kw):
            calls.update(kw)
            return {"items": [], "total_sessions": 0, "total_running": 0,
                    "total_with_content": 0, "stale_running": 0, "status_counts": {}}

    monkeypatch.setattr(sh, "_resolve_thread_manager", lambda cli: _FakeMgr())

    cli = MagicMock()
    cli.session_id = ""
    SessionHandler(cli).handle_sessions(_parse("/sessions"))
    assert calls, "没走到会话列表 (管理器解析有问题)"