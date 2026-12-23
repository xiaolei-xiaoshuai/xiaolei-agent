"""回归守卫: 切进旧会话必须把历史**铺到屏幕上** (2026-10-20)。

## 用户原话

> 你觉得这个是成功了的吗？感觉怎么这么怪啊？它怎么不像 OpenCode 一样把之前的
> 这些对话全都显现出来啊。

## 当时的实况

- `/switch 1b9a6925` 打印 `已切换会话` + `加载历史: 2 条对话消息 (共 1 轮 / 10 行)`
- 屏幕上**一条对话都没有** → 用户以为切换没生效

原因: 那个会话 10 行里 8 行是工具流水 (`fetch_url`/`execute_python`/`write_file`...),
真正"人话"只有 2 条。`load_thread_messages` 是**喂模型**的 (只留 user/assistant,
工具流水是噪音), 但屏幕展示借用了它 → 用户什么也看不到。

## 修法

1. 新增 `session_transcript()`: **给人看**的压缩流水 (user/assistant/工具各一行,
   `⚙ fetch_url ✓` 这种), 与喂模型的 sanitize 版本分工不同
2. 切换后把最近 10 条铺出来, 并把"共 10 行 → 回灌 2 条对话"的差额解释清楚
3. 列表行按终端宽度截断 (窄终端 rich 会在第 80 列折行、续行顶到第 0 列, 视觉上
   像被冲散); 今天的时间只留"时:分"
"""

from unittest.mock import MagicMock

import pytest
from rich.cells import cell_len

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler
from core.conversation_threads import ConversationThreadManager, session_transcript
from core.memory.session_db_standard import StandardSessionDB

LONG_TITLE = "你来分析这个项目 📋 其他 Agent 已有成果: 一堆很长很长的任务描述用来撑爆窄终端"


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


def _seed_realistic(db, sid="hist0001"):
    """造一个和真实库同形状的会话: 1 条人话 + 2 条工具 + 1 条回答 (+结果行副本)。"""
    db.upsert(sid, status="interrupted", meta={"task": "搜索百度热搜"})
    db.record_message(sid, "user", "搜索百度热搜")
    db.record_message(sid, "tool", "[fetch_url] ok",
                      tool_data={"tool_name": "fetch_url", "success": True,
                                 "args": "url=https://top.baidu.com/board"})
    db.record_message(sid, "tool", "[write_file] 骨架未填充",
                      tool_data={"tool_name": "write_file", "success": False,
                                 "args": "path=/tmp/report.html"})
    db.record_message(sid, "assistant", "任务已完成：报告已生成并打开")
    # 结果行副本 (真实库里的双胞胎行)
    db.record_message(sid, "assistant", "任务已完成：报告已生成并打开",
                      tool_data={"result_row": True})
    return sid


# ── 1) session_transcript: 给人看的流水 ─────────────────────────────────────

def test_transcript_keeps_tools_and_dedups_result_row(db):
    sid = _seed_realistic(db)

    items = session_transcript(sid, limit=10, db=db)

    assert [i["role"] for i in items] == ["user", "tool", "tool", "assistant"], \
        f"流水的角色/顺序不对: {[i['role'] for i in items]}"
    assert "fetch_url ✓" in items[1]["text"]
    assert "top.baidu.com" in items[1]["text"]
    assert "write_file ✗" in items[2]["text"], "失败的工具要标 ✗"
    assert items[3]["text"].startswith("任务已完成"), "最后那条人话被吃了"


def test_transcript_is_single_line(db):
    sid = _seed_realistic(db)
    db.record_message(sid, "user", "第一行\n第二行\n第三行")

    items = session_transcript(sid, limit=20, db=db)

    assert all("\n" not in i["text"] for i in items), "多行内容没压成一行"


def test_transcript_limit_keeps_the_newest(db):
    sid = "many0001"
    db.upsert(sid, status="complete", meta={"task": "长会话"})
    for i in range(30):
        db.record_message(sid, "user", f"第{i}句")

    items = session_transcript(sid, limit=5, db=db)

    assert len(items) == 5
    assert items[-1]["text"] == "第29句", "取的不是最新几条"
    assert items[0]["text"] == "第25句"


def test_transcript_unknown_session_is_empty(db):
    assert session_transcript("nope", db=db) == []


# ── 2) /switch: 屏幕上要看得到历史 + 差额解释 ───────────────────────────────

def test_switch_prints_history_on_screen(handler, db, cli, capsys):
    sid = _seed_realistic(db)

    handler.handle_switch(_parse(f"/switch {sid}"))
    out = capsys.readouterr().out

    assert "上次对话" in out, "切进去没铺历史 (用户以为没生效)"
    assert "搜索百度热搜" in out, "用户那句没显示"
    assert "任务已完成" in out, "助手回答没显示"
    assert "fetch_url" in out, "工具流水没显示 (看不到上次干到哪一步)"
    assert "⚙" in out


def test_switch_explains_rows_vs_messages(handler, db, capsys):
    """5 行里只有 2 条人话 —— 必须说清差额, 否则用户以为丢消息了。"""
    sid = _seed_realistic(db)

    handler.handle_switch(_parse(f"/switch {sid}"))
    out = capsys.readouterr().out

    assert "共 5 行" in out
    assert "回灌 2 条对话" in out
    assert "工具流水/占位行 3 条不进模型" in out


def test_switch_shows_real_last_message_time_not_touch_time(handler, db, capsys):
    """切进去的瞬间会 `_touch_thread` (last_active_ts=now), 不能拿它冒充"最后活跃"。

    用户视角: 一个昨天就结束的任务, 切进去显示"最后活跃: 现在" = 骗人。
    """
    from datetime import datetime, timedelta

    sid = "oldmsg01"
    db.upsert(sid, status="complete", meta={"task": "昨天的活"})
    db.record_message(sid, "user", "昨天的活")
    old = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
    db._conn.execute("UPDATE messages SET created_at=? WHERE session_id=?", (old, sid))
    db._conn.commit()

    handler.handle_switch(_parse(f"/switch {sid}"))
    out = capsys.readouterr().out

    assert "最后一条消息" in out, "还在打被 touch 刷新的假时间"
    assert old[:19] in out, f"没显示真实最后消息时间 {old}"


# ── 3) 窄终端不折行 (列表不被冲散) ─────────────────────────────────────────

def test_list_lines_fit_narrow_terminal(handler, db, monkeypatch, capsys):
    monkeypatch.setenv("COLUMNS", "80")
    for i in range(3):
        sid = f"narrow{i:02d}"
        db.upsert(sid, status="interrupted", meta={"task": LONG_TITLE})
        db.record_message(sid, "user", LONG_TITLE)

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    too_wide = [ln for ln in out.splitlines() if cell_len(ln) > 80]
    assert not too_wide, f"有 {len(too_wide)} 行超过 80 格 (会被 rich 折行冲散): {too_wide[:2]}"


def test_list_time_is_compact_for_today(handler, db, capsys):
    from datetime import datetime

    sid = "today001"
    db.upsert(sid, status="complete", meta={"task": "今天的活"})
    db.record_message(sid, "user", "今天的活")

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    hhmm = datetime.now().strftime("%H:%M")
    assert hhmm in out, "今天的时间应该只留 时:分"
    assert datetime.now().strftime("%Y-%m-%d") not in out.replace(hhmm, ""), \
        "今天的条目还在打完整年份"
