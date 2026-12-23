"""回归守卫: 会话 id 在列表里必须**分得清、也切得动**。

## 怎么发现的 (2026-10-20 真机 `/sessions 百度`)

```
    ○ 2026-10- [已完成]   1 轮/   5 行  10-19 14:10  MAIN_TASK: 综合调研——派子代…
    ○ 2026-10- [已完成]   1 轮/   6 行  10-19 14:10  SUB_A: 抓 https://stub.exam…
    ○ 2026-10- [已完成]   1 轮/   5 行  10-19 13:55  MAIN_TASK: 综合调研——派子代…
```

六条会话的 id 列**一模一样**都是 `2026-10-` —— 既看不出是哪条, 也切不进去。

## 根因

生产库里有 6463 条会话 id 是 ISO 时间戳形态 (`2026-10-19T12:38:41.123456`),
列表取 `id[:8]` → 前 8 格正好是 `2026-10-` (年-月-), 一整列全撞车。
后面真正的区分度在**时间部分** `12:38:41`。

## 修法

1. `display_session_id()`: hex/uuid 取前 8 位 (本来就是前缀); ISO 形态取 `HH:MM:SS`
2. `find_session_ids(..., substring=True)`: 前缀扫不到时按**子串**兜底 ——
   否则屏幕上写着 `12:38:41`, 打进去却切不动 (它不是 id 前缀)
3. 唯一性仍由 `resolve_session_id` 把关: 多个命中就返回候选, 绝不猜
"""

from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler
from core.conversation_threads import (
    ConversationThreadManager,
    display_session_id,
)
from core.memory.session_db_standard import StandardSessionDB

ISO_ID = "2026-10-19T12:38:41.123456"
SLUG_ID = "2026-10-01_053510_解释一下量子纠缠的基本概念"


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


# ── 1) display_session_id ─────────────────────────────────────────────────

@pytest.mark.parametrize("sid,expect", [
    ("1b9a6925f502", "1b9a6925"),                 # uuid/hex → 前缀
    ("823d76ec", "823d76ec"),                     # 正好 8 位
    ("abc", "abc"),                               # 短 id 原样
    (ISO_ID, "12:38:41"),                         # ISO → 时间部分
    ("2026-10-19T12:38:41", "12:38:41"),          # ISO 无毫秒
    (SLUG_ID, "053510"),                          # slug → 时间部分
    ("2026-10-01_053518_MAIN_TASK_综合调研", "053518"),
    ("sess_test123", "sess_tes"),                 # 其它长 id → 前 8 位
    ("test_e2e", "test_e2e"),                     # 8 位测试 id 原样
])
def test_display_id(sid, expect):
    assert display_session_id(sid) == expect


def test_slug_ids_no_longer_collide():
    """真实撞车现场: 生产库里 6563 条 slug id, 前 8 格全是 `2026-10-`。"""
    ids = [f"2026-10-01_0535{s:02d}_任务{s}" for s in (10, 12, 18)]
    shown = [display_session_id(i) for i in ids]

    assert len(set(shown)) == len(ids), f"列表里还是撞车: {shown}"
    assert ids[0][:8] == ids[1][:8], "前提变了: 前 8 格本来就不同, 这测试没意义了"


def test_two_iso_ids_no_longer_collide():
    """ISO 形态同理 (6463 条)。"""
    ids = [f"2026-10-19T12:{m:02d}:41.1" for m in (38, 55, 37)]
    shown = [display_session_id(i) for i in ids]

    assert len(set(shown)) == len(ids), f"列表里还是撞车: {shown}"
    assert ids[0][:8] == ids[1][:8], "前提变了: 前 8 格本来就不同, 这测试没意义了"


# ── 2) 屏幕上那个短 id, 必须能切 ─────────────────────────────────────────

def test_resolve_by_time_part_works(db):
    db.upsert(ISO_ID, status="complete", meta={"task": "MAIN_TASK: 综合调研"})
    mgr = ConversationThreadManager(db=db)

    sid, cands = mgr.resolve_session_id("12:38:41")

    assert sid == ISO_ID, f"屏幕上显示的 12:38:41 切不动 (候选={cands})"


def test_ambiguous_time_part_lists_candidates(db):
    a = "2026-10-19T12:38:41.1"
    b = "2026-10-18T12:38:41.2"
    db.upsert(a, status="complete", meta={"task": "A"})
    db.upsert(b, status="complete", meta={"task": "B"})
    mgr = ConversationThreadManager(db=db)

    sid, cands = mgr.resolve_session_id("12:38:41")

    assert sid is None, "两条都命中却直接猜了一条"
    assert a in cands and b in cands


def test_prefix_still_wins_over_substring(db):
    """前缀语义不能被兜底改掉 (否则 /switch 823d 之类可能变歧义)。"""
    db.upsert("1b9a6925f502", status="complete", meta={"task": "真会话"})
    db.upsert("xx1b9a69fff", status="complete", meta={"task": "只是中间撞了"})
    mgr = ConversationThreadManager(db=db)

    sid, _ = mgr.resolve_session_id("1b9a")

    assert sid == "1b9a6925f502", "前缀优先规则被破坏"


# ── 3) 列表 + 切换端到端 ─────────────────────────────────────────────────

def test_list_rows_show_distinguishable_ids(handler, db, capsys):
    for m in (38, 55):
        sid = f"2026-10-19T12:{m}:41.1"
        db.upsert(sid, status="complete", meta={"task": f"任务{m}"})
        db.record_message(sid, "user", f"任务{m}")

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    assert "12:38:41" in out and "12:55:41" in out
    assert "2026-10-" not in out, "还在打撞车的前 8 格"


def test_switch_by_shown_time_part(handler, db, cli, capsys):
    db.upsert(ISO_ID, status="complete", meta={"task": "MAIN_TASK: 综合调研"})
    db.record_message(ISO_ID, "user", "MAIN_TASK: 综合调研")

    handler.handle_switch(_parse("/switch 12:38:41"))
    out = capsys.readouterr().out

    assert cli.session_id == ISO_ID, f"没切过去: {cli.session_id!r}"
    assert "已切换会话" in out


def test_slug_session_switchable_by_shown_code(handler, db, cli):
    """slug 形态 (6563 条) 显示的是 `053510`, 打这个也要能切。"""
    db.upsert(SLUG_ID, status="complete", meta={"task": "解释一下量子纠缠"})
    db.record_message(SLUG_ID, "user", "解释一下量子纠缠")

    handler.handle_switch(_parse("/switch 053510"))

    assert cli.session_id == SLUG_ID, f"没切过去: {cli.session_id!r}"


def test_list_shows_slug_codes_not_shared_prefix(handler, db, capsys):
    for s in (10, 18):
        sid = f"2026-10-01_0535{s:02d}_任务{s}"
        db.upsert(sid, status="complete", meta={"task": f"任务{s}"})
        db.record_message(sid, "user", f"任务{s}")

    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out

    assert "053510" in out and "053518" in out
    assert "2026-10-" not in out, "还在打撞车的前 8 格"
