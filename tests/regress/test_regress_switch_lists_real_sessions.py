"""回归守卫: `/switch` 必须直接读**真实会话**（含在跑的任务），并能切进去继续。

## 用户反馈 (2026-10-19)

"我用 /switch 没看出效果" —— 查下来根因是：

- `/switch --list` 走 `ConversationThreadManager.list_threads()`, 它只列
  `status='active'` 的"对话线"。**生产库实测: 9368 条会话里只有 2 条是 active**
  （还都是测试留下的空壳）→ 列表看着像坏的。
- 用户真正想要的是 OpenCode 那种"**看哪些任务在跑, 然后切进去接着干**"。而
  真正在跑的任务在库里是 `status='running'`（376 条）、任务原文在 `meta.task`
  （最近 300 条里 297 条有）—— 旧实现一个都看不到。
- 列表提示一直写"用 `/switch <id 前 4 位>`", 但 `switch_to` 只做**精确**匹配,
  前缀根本切不过去（空头支票）。

## 修法

- 新增 `ConversationThreadManager.session_overview()`：读全部真实会话（含
  running/complete/interrupted/error），标题回落 `meta.task`，并把 status 翻成
  人话（`describe_session_status`）。僵尸 running（>15 分钟没动静）**标出来**而不是藏掉。
- `/switch --list|--running|--all` + 裸 `/switch` 都走这一个来源。
- 新增 `resolve_session_id()` 前缀解析：唯一命中就切, 多个命中列候选（绝不猜）。
- 切换后打印"状态 + 任务标题 + 加载了几条历史", 让用户知道切进了什么、能不能接着干。

## 与 /sessions 的区别（别搞混）

`/sessions` 读的是**另一本账** `~/.xiaolei/sessions/index.json`（只收
status=completed 的 308 条），id 格式也不同 → 那边的名字没法拿来 /switch。
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser
from core.conversation_threads import (
    ConversationThreadManager,
    describe_session_status,
)
from core.memory.session_db_standard import StandardSessionDB


def _parse(s: str):
    """一律走真解析器 —— 手搓 ParsedCommand 会与真产物不同形。"""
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


def _seed(db, sid, *, status="complete", task="", display_name="", rows=2,
          ago_min=0, parent_id=None):
    """造一条像真实会话的行 (+ N 条消息行)。

    `ago_min` 会把**会话行与消息行一起**推回过去 —— 表示"这条会话整个 40 分钟
    没有任何动静"。想只老化会话行 (模拟"长任务一直在写消息" ) 用 `_age_session_only`。
    """
    meta = {}
    if task:
        meta["task"] = task
    if display_name:
        meta["display_name"] = display_name
    db.upsert(sid, status=status, parent_id=parent_id, meta=meta)
    for i in range(rows):
        db.record_message(sid, "user" if i % 2 == 0 else "assistant", f"消息{i}")
    if ago_min:
        _age_session_only(db, sid, ago_min)
        db._conn.execute("UPDATE messages SET created_at=? WHERE session_id=?",
                         (_ago_iso(ago_min), sid))
        db._conn.commit()
    return sid


def _ago_iso(minutes):
    return (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _age_session_only(db, sid, minutes):
    """只把 sessions.updated_at 推回过去 (消息时间不动)。

    这正是 2026-10-19 修正的那类场景: `record_message` **不写** updated_at,
    所以"一直在写消息的长任务"会话行时间也是旧的 —— 判定必须看消息时间。
    """
    db._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (_ago_iso(minutes), sid))
    db._conn.commit()


# ── 核心回归: 不再只列 active ────────────────────────────────────────────────

def test_list_shows_real_task_not_only_active(handler, db, capsys):
    """`--list` 必须显示"非 active"的真实会话并带上任务原文。

    旧实现: 这个会话的 status='interrupted' → list_threads 的 `status='active'`
    过滤直接把它扔掉, 用户什么都看不到 (这正是"没看出效果")。
    """
    _seed(db, "aaaa1111", status="interrupted", task="搜索百度热搜并总结")

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    assert "aaaa1111" in out, "非 active 的真实会话没被列出来"
    assert "搜索百度热搜并总结" in out, "没显示 meta.task 里的任务原文"
    assert "未完成" in out, "状态没翻成人话"


def test_list_no_sessions_hints_how_to_create(handler, capsys):
    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out
    assert "没有可切换的会话" in out
    assert "--new" in out


# ── 在跑的任务 / 僵尸判定 ────────────────────────────────────────────────────

def test_running_task_listed_and_stale_marked(handler, db, capsys):
    """>15 分钟没动静的 running = 僵尸: **标出来**, 不是藏掉"""
    _seed(db, "bbbb2222", status="running", task="分析项目源码", ago_min=40)

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    assert "bbbb2222" in out
    assert "进行中" in out
    assert "疑似已断" in out


def test_fresh_running_not_marked_stale(handler, db, capsys):
    """刚有动静的 running 不该被误标僵尸"""
    _seed(db, "bbbb3333", status="running", task="正在跑的活", ago_min=0)

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    assert "进行中" in out
    assert "疑似已断" not in out


def test_running_flag_hides_finished(handler, db, capsys):
    _seed(db, "cccc3333", status="complete", task="已经干完的活")
    _seed(db, "dddd4444", status="running", task="还在跑的活", ago_min=0)

    handler.handle_switch(_parse("/switch --running"))
    out = capsys.readouterr().out

    assert "dddd4444" in out
    assert "cccc3333" not in out, "--running 把已完成的会话也列出来了"


# ── 空壳 / 子任务 / --all ───────────────────────────────────────────────────

def test_empty_shell_hidden_but_user_thread_shown(handler, db, capsys):
    """系统空壳(0 消息且无 display_name)藏掉; 用户 /switch --new 的空对话线要显示"""
    _seed(db, "eeee5555", status="interrupted", rows=0)

    handler.handle_switch(_parse("/switch --list"))
    assert "eeee5555" not in capsys.readouterr().out, "空壳会话混进列表了"

    handler.handle_switch(_parse("/switch --new 我的空线"))
    capsys.readouterr()
    handler.handle_switch(_parse("/switch --list"))
    assert "我的空线" in capsys.readouterr().out, "刚建的对话线在列表里找不到"


def test_all_flag_includes_children_and_empty(handler, db, capsys):
    _seed(db, "aaaa1111", status="complete", task="父任务")
    _seed(db, "ffff6666", status="complete", task="子任务", parent_id="aaaa1111")
    _seed(db, "9999aaaa", status="interrupted", rows=0)

    handler.handle_switch(_parse("/switch --list"))
    out_default = capsys.readouterr().out
    assert "ffff6666" not in out_default, "子任务默认不该混进来"
    assert "9999aaaa" not in out_default

    handler.handle_switch(_parse("/switch --all"))
    out_all = capsys.readouterr().out
    assert "ffff6666" in out_all and "子任务" in out_all
    assert "9999aaaa" in out_all


# ── 前缀切换 (列表提示承诺过的能力) ──────────────────────────────────────────

def test_prefix_switch_actually_switches(handler, db, capsys):
    """`/switch abcd` 要能切到 abcd1234 —— 旧实现只做精确匹配, 4 位切不过去"""
    _seed(db, "abcd1234", status="complete", task="老任务")

    handler.handle_switch(_parse("/switch abcd"))
    out = capsys.readouterr().out

    assert handler.cli.session_id == "abcd1234"
    assert "老任务" in out, "切换提示没告诉用户切进了哪个任务"
    assert "不存在" not in out


def test_ambiguous_prefix_lists_candidates_and_does_not_switch(handler, db, capsys):
    """前缀撞车时列候选, 绝不猜着切"""
    _seed(db, "ab111111", status="complete", task="任务一")
    _seed(db, "ab222222", status="complete", task="任务二")

    handler.handle_switch(_parse("/switch ab"))
    out = capsys.readouterr().out

    assert handler.cli.session_id == "", "前缀撞车却切了"
    assert "请再写长一点" in out
    assert "ab111111" in out and "ab222222" in out


def test_switch_loads_history_so_you_can_continue(handler, db, capsys):
    """切进去要能"继续用": 历史进 chat_history, 且提示接着说就是继续"""
    _seed(db, "beef0001", status="interrupted", task="半途而废的活", rows=4)

    handler.handle_switch(_parse("/switch beef0001"))
    out = capsys.readouterr().out

    assert handler.cli.session_id == "beef0001"
    assert len(handler.cli.chat_history) == 4, "历史没加载 → 切进去等于从零开始"
    assert handler.cli.chat_history[0]["role"] == "user"
    assert "接着说话" in out


# ── 裸 /switch ──────────────────────────────────────────────────────────────

def test_bare_switch_lists_when_multiple(handler, db, capsys):
    _seed(db, "aa000001", status="complete", task="任务甲")
    _seed(db, "aa000002", status="complete", task="任务乙")

    handler.handle_switch(_parse("/switch"))
    out = capsys.readouterr().out

    assert "aa000001" in out and "aa000002" in out
    assert "切进去继续" in out
    assert handler.cli.session_id == "", "多会话时不该自动切"


def test_bare_switch_auto_selects_single(handler, db, capsys):
    """只剩一条可切时沿用旧行为 (唯一一条自动切), 免得多敲一次"""
    _seed(db, "aa000009", status="complete", task="唯一的活", rows=2)

    handler.handle_switch(_parse("/switch"))
    capsys.readouterr()

    assert handler.cli.session_id == "aa000009"
    assert len(handler.cli.chat_history) == 2


# ── 纯函数 / 管理器层 ───────────────────────────────────────────────────────

def test_describe_session_status_labels():
    assert describe_session_status("active", "")[0] == "对话线"
    assert describe_session_status("complete", "")[0] == "已完成"
    assert describe_session_status("interrupted", "")[0] == "未完成"
    assert describe_session_status("error", "")[0] == "出错"


def test_describe_session_status_stale_boundary():
    now = datetime.now()
    fresh = (now - timedelta(minutes=1)).isoformat()
    stale = (now - timedelta(minutes=40)).isoformat()
    assert describe_session_status("running", fresh, now=now) == ("进行中", False)
    assert describe_session_status("running", stale, now=now) == ("进行中", True)
    # 非 running 一律不判僵尸
    assert describe_session_status("complete", stale, now=now) == ("已完成", False)
    # 时间戳坏了不该炸
    assert describe_session_status("running", "not-a-time", now=now)[0] == "进行中"


def test_session_overview_counts(mgr, db):
    _seed(db, "aaaa1111", status="complete", task="干的活")
    _seed(db, "bbbb2222", status="running", task="在跑的活", ago_min=0)
    _seed(db, "cccc3333", status="active", display_name="对话线", rows=0)

    ov = mgr.session_overview(limit=10)
    assert ov["total_sessions"] == 3
    assert ov["total_running"] == 2          # running + active
    assert ov["total_with_content"] == 2
    assert {it["id"] for it in ov["items"]} == {"aaaa1111", "bbbb2222", "cccc3333"}


def test_session_title_prefers_display_name_then_task(mgr, db):
    _seed(db, "aaaa1111", task="任务原文")
    _seed(db, "bbbb2222", task="任务原文", display_name="我的对话线")
    assert mgr.session_title("aaaa1111") == "任务原文"
    assert mgr.session_title("bbbb2222") == "我的对话线"
    assert mgr.session_title("不存在0000") == ""


def test_resolve_session_id_exact_and_prefix(mgr, db):
    _seed(db, "abcd1234", task="任务")
    assert mgr.resolve_session_id("abcd1234") == ("abcd1234", [])
    assert mgr.resolve_session_id("abcd") == ("abcd1234", [])
    assert mgr.resolve_session_id("zzzz") == (None, [])
    assert mgr.resolve_session_id("") == (None, [])
