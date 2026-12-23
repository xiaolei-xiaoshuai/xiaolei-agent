"""回归守卫: 陈旧的 `running` 会话要能被认定 + 回收 (2026-10-19)。

## 根因

会话行被标 `running` 之后, 终态回写写在 try 块之后 / `except Exception` 里;
而进程被**硬杀 / 硬超时打断 / Ctrl-C** 走的是 `asyncio.CancelledError` ——
它是 `BaseException`, `except Exception` **拦不住** → 行永远停在 running。

生产库实测: 376 条 running 里相当比例是这种僵尸 (如 17:50 的四条
file-search 子代理, 到 20:54 仍是 running)。

## 二次修正 (同一轮内发现自己的初版规则有缺陷)

初版用 `sessions.updated_at` 判"15 分钟没动静" —— **错**: `record_message`
**不写** `updated_at` (它只在 upsert 时刷新), 所以"跑了半小时、一直在写消息"
的长任务会被误判成僵尸, 而且列表排序也会把它钉在中间。

修正: 最后活动时间 = `max(sessions.updated_at, 该会话最后一条消息时间)`,
排序与僵尸判定共用这一个来源 (`StandardSessionDB.session_activity`)。

## 策略

- 读者侧: **只标不藏** (列表显示"疑似已断"), 用户能看到也能自己判断
- 写者侧: `reclaim_stale_running()` 幂等回收 (带 `AND status='running'` 竞态保护),
  痕迹记进 lifecycle_flags, **不动 updated_at** (否则僵尸会假装"刚活跃过")
- 自动: 主代理新会话启动时顺手回收一次 (react_core 接线, 有守卫)
  → C10 (2026-11-18) 退役: agent 流水不再写 sessions 表, 没有 running 行可回收;
    启动自动回收随墓碑移除, `reclaim_stale_running` API 保留给手动 /switch --prune
    与老会话兼容（本文件下方 CLI 用例 + 迁移后的接线用例仍守它）。
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser
from core.conversation_threads import ConversationThreadManager
from core.memory.session_db_standard import StandardSessionDB


def _parse(s: str):
    return CommandParser().parse(s)


@pytest.fixture
def db(tmp_path):
    return StandardSessionDB(db_path=str(tmp_path / "s.db"))


@pytest.fixture
def mgr(db):
    return ConversationThreadManager(db=db)


@pytest.fixture
def handler(mgr):
    from cli.handlers.session_handler import SessionHandler

    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "test_user"
    cli.thread_manager = mgr
    return SessionHandler(cli)


def _ago(minutes: int) -> str:
    return (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _make(db, sid, status="running", *, task="干活的", age_min=0, age_msgs=True, rows=2):
    """造一条会话; age_min>0 时把时间推回过去 (age_msgs=True 连消息一起推)。"""
    db.upsert(sid, status=status, meta={"task": task})
    for i in range(rows):
        db.record_message(sid, "user" if i % 2 == 0 else "assistant", f"消息{i}")
    if age_min:
        db._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (_ago(age_min), sid))
        if age_msgs:
            db._conn.execute("UPDATE messages SET created_at=? WHERE session_id=?",
                             (_ago(age_min), sid))
        db._conn.commit()
    return sid


# ── 认定 ────────────────────────────────────────────────────────────────────

def test_stale_running_is_detected_and_reclaimed(db):
    _make(db, "aaaa1111", age_min=40)

    assert db.stale_running_sessions(15) == ["aaaa1111"]
    assert db.reclaim_stale_running(15) == 1
    assert db.get_session_row("aaaa1111")["status"] == "interrupted"


def test_fresh_running_not_reclaimed(db):
    _make(db, "bbbb2222", age_min=0)
    assert db.stale_running_sessions(15) == []
    assert db.reclaim_stale_running(15) == 0
    assert db.get_session_row("bbbb2222")["status"] == "running"


def test_running_with_fresh_messages_is_not_stale(db):
    """**本轮修的那个坑**: 会话行的 updated_at 是 40 分钟前, 但消息刚写过。

    `record_message` 不写 updated_at —— 只看它会把"一直在干活的长任务"误判成僵尸。
    """
    _make(db, "cccc3333", age_min=40, age_msgs=False)     # 只老化会话行
    db.record_message("cccc3333", "assistant", "刚写的一条消息")   # 活动是新鲜的

    assert db.stale_running_sessions(15) == [], "长任务被误判成僵尸了"
    assert db.reclaim_stale_running(15) == 0
    assert db.get_session_row("cccc3333")["status"] == "running"


def test_old_finished_sessions_untouched(db):
    _make(db, "dddd4444", status="complete", age_min=500)
    _make(db, "eeee5555", status="interrupted", age_min=500)
    _make(db, "ffff6666", status="error", age_min=500)

    assert db.reclaim_stale_running(15) == 0
    for sid, want in (("dddd4444", "complete"), ("eeee5555", "interrupted"), ("ffff6666", "error")):
        assert db.get_session_row(sid)["status"] == want


# ── 回收的安全性质 ──────────────────────────────────────────────────────────

def test_reclaim_is_idempotent(db):
    _make(db, "aaaa1111", age_min=40)
    assert db.reclaim_stale_running(15) == 1
    assert db.reclaim_stale_running(15) == 0, "第二次回收不该再动 (已经不是 running)"


def test_reclaim_does_not_bump_updated_at(db):
    """回收不能刷 updated_at —— 否则僵尸在列表里假装"刚活跃过", 又跳到最前面。"""
    _make(db, "aaaa1111", age_min=40)
    before = db.get_session_row("aaaa1111")["updated_at"]
    db.reclaim_stale_running(15)
    assert db.get_session_row("aaaa1111")["updated_at"] == before


def _age(db, sid, minutes):
    """把会话行与它的消息一起推回过去 (模拟"这么久没有动静")。"""
    db._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (_ago(minutes), sid))
    db._conn.execute("UPDATE messages SET created_at=? WHERE session_id=?", (_ago(minutes), sid))
    db._conn.commit()


def test_reclaim_preserves_archive_flag(db):
    """回收要 read-modify-write lifecycle_flags, 不能把归档标记弄丢。"""
    _make(db, "aaaa1111", age_min=40)
    db.lifecycle("aaaa1111", archive=True)
    _age(db, "aaaa1111", 40)      # lifecycle() 会 upsert (刷 updated_at) → 重新老化
    db.reclaim_stale_running(15)

    assert db.get_lifecycle_flags("aaaa1111").get("archive") is True, "归档标记被回收弄丢了"
    assert db.get_session_row("aaaa1111")["status"] == "interrupted"


def test_reclaim_records_reason(db):
    _make(db, "aaaa1111", age_min=40)
    db.reclaim_stale_running(15)
    assert db.get_lifecycle_flags("aaaa1111").get("reclaimed_stale_running_at")


def test_reclaim_only_touches_stale_ones(db):
    _make(db, "aaaa1111", age_min=40)      # 僵尸
    _make(db, "bbbb2222", age_min=0)       # 真在跑
    assert db.reclaim_stale_running(15) == 1
    assert db.get_session_row("aaaa1111")["status"] == "interrupted"
    assert db.get_session_row("bbbb2222")["status"] == "running"


# ── CLI 侧 ──────────────────────────────────────────────────────────────────

def test_switch_prune_via_real_parser(handler, db, capsys):
    _make(db, "aaaa1111", age_min=40)
    handler.handle_switch(_parse("/switch --prune"))
    out = capsys.readouterr().out

    assert "回收" in out and "1" in out
    assert db.get_session_row("aaaa1111")["status"] == "interrupted"


def test_switch_prune_nothing_to_do(handler, db, capsys):
    _make(db, "bbbb2222", age_min=0)
    handler.handle_switch(_parse("/switch --prune"))
    out = capsys.readouterr().out

    assert "没有需要回收" in out
    assert db.get_session_row("bbbb2222")["status"] == "running"


def test_list_hints_prune_when_stale_exists(handler, db, capsys):
    _make(db, "aaaa1111", age_min=40, task="早就断了的活")
    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    assert "疑似已断" in out
    assert "--prune" in out, "看到僵尸却没告诉用户怎么收拾"


def test_manager_reclaim_stale_wrapper(mgr, db):
    _make(db, "aaaa1111", age_min=40)
    assert mgr.reclaim_stale() == 1
    assert db.get_session_row("aaaa1111")["status"] == "interrupted"


def test_overview_uses_message_time_for_ordering_and_staleness(mgr, db):
    """长任务: 会话行时间旧 (40 分钟前), 但刚写了消息 → 不陈旧, 且排在前面。"""
    _make(db, "old11111", status="complete", age_min=300, task="老会话")
    _make(db, "run11111", age_min=40, age_msgs=False, task="长任务")
    db.record_message("run11111", "assistant", "刚开始的新动作")

    ov = mgr.session_overview(limit=10)
    assert ov["stale_running"] == 0
    assert ov["items"][0]["id"] == "run11111", "刚有活动的长任务没排在最前"
    assert ov["items"][0]["stale"] is False


# ── 接线守卫: 新会话启动时自动回收 ──────────────────────────────────────────

# ── 安全闸: 测试环境绝不自动写生产库 (2026-10-19 事故) ─────────────────────

def test_reclaim_refuses_production_db_in_test_mode(monkeypatch, tmp_path):
    """测试环境 + 生产库路径 → 自动回收必须直接放弃 (返回 0, 一行都不改)。

    真实事故: conftest 的写保护是替换 `builtins.open`, sqlite3 写走 C 层 ->
    绕过去。跑完一轮测试后生产库有 371 行被自动回收。这里用假"生产库"复现
    同一条判定, 不去碰真库。
    """
    import core.memory.session_db_standard as sdb

    fake_prod = tmp_path / "prod.db"
    monkeypatch.setattr(sdb, "SESSION_DB_PATH", str(fake_prod))
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")     # conftest 本来就设了, 显式钉住
    assert sdb.writes_production_db_in_test(str(fake_prod)) is True

    db = sdb.StandardSessionDB(str(fake_prod))
    _make(db, "aaaa1111", age_min=40)

    assert db.reclaim_stale_running(15) == 0
    assert db.get_session_row("aaaa1111")["status"] == "running", "测试把生产库改了"


def test_reclaim_works_outside_test_mode(monkeypatch, tmp_path):
    """非测试环境 (用户真敲 /switch --prune) 同一个路径要能正常回收 —— 闸不能焊死。"""
    import core.memory.session_db_standard as sdb

    fake_prod = tmp_path / "prod2.db"
    monkeypatch.setattr(sdb, "SESSION_DB_PATH", str(fake_prod))
    monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)
    assert sdb.writes_production_db_in_test(str(fake_prod)) is False

    db = sdb.StandardSessionDB(str(fake_prod))
    _make(db, "bbbb2222", age_min=40)

    assert db.reclaim_stale_running(15) == 1
    assert db.get_session_row("bbbb2222")["status"] == "interrupted"


def test_tmp_db_is_never_treated_as_production(monkeypatch, tmp_path):
    """测试正常用的 tmp 库必须照常回收 (闸只拦"正好是生产库那条路径")。"""
    import core.memory.session_db_standard as sdb

    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")
    assert sdb.writes_production_db_in_test(str(tmp_path / "other.db")) is False


def test_c10_react_core_no_active_reclaim_api_kept():
    """原 test_react_core_reclaims_on_session_start（C10 迁移, 2026-11-18）：
    旧断言是 react_core 源码含活跃 `reclaim_stale_running()` 调用（主代理守卫之下）——
    C10 停写 sessions 表后无 running 行可回收, 启动自动回收退役（react_core 墓碑）。
    迁移后守两面: ① 去注释后的 react_core 无活跃 reclaim_stale_running() 调用;
    ② API 保留（StandardSessionDB.reclaim_stale_running 可调用）—— 老会话兼容读面
    + 手动 /switch --prune（本文件上方 CLI 用例守行为）。"""
    from pathlib import Path

    src = Path("core/multi_agent_v2/agents/react_core.py").read_text(encoding="utf-8")
    code = "\n".join(
        ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
    assert "reclaim_stale_running()" not in code, \
        "C10: agent 流水无 running 行可回收, 启动自动回收必须退役（墓碑回滚注释除外）"
    assert callable(StandardSessionDB.reclaim_stale_running), \
        "API 保留给老会话兼容读面（手动 /switch --prune 回收）"
