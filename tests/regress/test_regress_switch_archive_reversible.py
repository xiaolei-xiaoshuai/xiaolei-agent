"""回归守卫: `/switch --archive` 必须可逆（归档有去无回 = 真 bug）。

## 根因 (2026-10-19)

- `ConversationThreadManager` 只有 `archive_thread()`，**没有反操作**；
  `StandardSessionDB.lifecycle()` 的实现是**单向闩锁**（`if archive: flags[...] = True`），
  于是 `lifecycle(sid, archive=False)` 是个**静默空操作** —— "取消归档"没法表达。
- 当时想复原一条被归档的对话线，只能 `upsert` 手工清 flags（真 CLI 冒烟时踩到）。

## 修法

- `lifecycle()` 的 flag 参数改成**三态** `Optional[bool]`：`None` = 不动（= 旧的默认
  "不指定"语义，逐字等价），`True` = 置位，`False` = 清除。
  ⚠️ 这里最容易踩的坑：**不能**把默认值直接改成"False 就清除" —— 那样
  `lifecycle(sid, end=True)` 会顺手清掉已有的 archive 标记。
- `unarchive_thread()` = 清标记 + 状态复位 active；CLI 加 `/switch --unarchive <id>`。
- `handle_switch` 的子命令判断从**子串** `"archive" in raw` 改成**按第一个 token 判动词**
  （`_split_verb`）：否则 `--unarchive x` 含 `archive` 会落进归档分支，
  而且 `/switch xlist`（目标带 list）会打列表而不是切换。
"""

import pytest
from unittest.mock import MagicMock

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler, _split_verb
from core.conversation_threads import ConversationThreadManager
from core.memory.session_db_standard import StandardSessionDB


@pytest.fixture
def mgr(tmp_path):
    """hermetic: DB 落 tmp_path, 绝不碰 ~/.xiaolei"""
    return ConversationThreadManager(db=StandardSessionDB(db_path=str(tmp_path / "s.db")))


@pytest.fixture
def handler(mgr):
    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "test_user"
    cli.thread_manager = mgr
    return SessionHandler(cli)


def _parse(s: str):
    return CommandParser().parse(s)


# ── DB 层: 三态语义 ──────────────────────────────────────────────────────────

def test_lifecycle_false_clears_flag(mgr):
    """`archive=False` 必须**真的清掉**标记 (旧实现是静默空操作)"""
    db = mgr._db
    t = mgr.create_thread(name="可逆")

    db.lifecycle(t.thread_id, archive=True)
    assert db.get_lifecycle_flags(t.thread_id).get("archive") is True

    db.lifecycle(t.thread_id, archive=False)
    assert not db.get_lifecycle_flags(t.thread_id).get("archive"), (
        "archive=False 没清掉标记 —— lifecycle 又变回单向闩锁了?")


def test_lifecycle_none_does_not_clobber_other_flags(mgr):
    """三态的关键: **不指定**的 flag 不能被顺手清掉。

    (这正是"把默认值直接改成 False=清除"会踩的坑: `lifecycle(sid, end=True)`
    会把已有的 archive 标记一起清掉。)
    """
    db = mgr._db
    t = mgr.create_thread(name="别误清")

    db.lifecycle(t.thread_id, archive=True)
    db.lifecycle(t.thread_id, end=True)          # 只动 end, 不许碰 archive

    flags = db.get_lifecycle_flags(t.thread_id)
    assert flags.get("archive") is True, "不指定的 flag 被顺手清掉了"
    assert flags.get("end") is True


# ── 管理器层: 归档 → 取消归档 ────────────────────────────────────────────────

def test_archive_hides_and_unarchive_brings_back(mgr):
    """归档后不在列表里；取消归档后回到列表 (这就是"可逆"的定义)"""
    t = mgr.create_thread(name="往返")

    assert any(x.thread_id == t.thread_id for x in mgr.list_threads())
    mgr.archive_thread(t.thread_id)
    assert not any(x.thread_id == t.thread_id for x in mgr.list_threads()), "归档了还在列表"
    assert mgr.get_thread(t.thread_id).status == "archived"

    assert mgr.unarchive_thread(t.thread_id) is True
    assert any(x.thread_id == t.thread_id for x in mgr.list_threads()), "取消归档后没回到列表"
    assert mgr.get_thread(t.thread_id).status == "active"


def test_unarchive_unknown_thread_returns_false(mgr):
    assert mgr.unarchive_thread("deadbeef") is False


# ── 真解析器 + handler: 动词分派 ─────────────────────────────────────────────

def test_unarchive_via_real_parser_restores_thread(handler, mgr, capsys):
    """`/switch --unarchive <id>` 走真解析器 → 回到列表 (别落进归档分支)"""
    t = mgr.create_thread(name="待取消归档")
    mgr.archive_thread(t.thread_id)
    assert not any(x.thread_id == t.thread_id for x in mgr.list_threads())

    handler.handle_switch(_parse(f"/switch --unarchive {t.thread_id}"))
    out = capsys.readouterr().out

    assert "用法" not in out
    assert any(x.thread_id == t.thread_id for x in mgr.list_threads()), (
        "取消归档没生效 —— --unarchive 是不是又被 'archive' 子串吃了?")


def test_archive_still_works_via_real_parser(handler, mgr, capsys):
    """回归: `/switch --archive <id>` 仍然真的归档"""
    t = mgr.create_thread(name="还是能归档")

    handler.handle_switch(_parse(f"/switch --archive {t.thread_id}"))
    capsys.readouterr()

    assert not any(x.thread_id == t.thread_id for x in mgr.list_threads())


def test_unarchive_without_id_prints_usage(handler, capsys):
    handler.handle_switch(_parse("/switch --unarchive"))
    assert "用法" in capsys.readouterr().out


# ── _split_verb: 子串判断的两个坑 ────────────────────────────────────────────

def test_split_verb_keeps_payload():
    assert _split_verb("--new 我的对话线") == ("new", "我的对话线")
    assert _split_verb("--delete abc123") == ("delete", "abc123")
    assert _split_verb("--unarchive abc123") == ("unarchive", "abc123")
    assert _split_verb("abc123") == ("abc123", "")
    assert _split_verb("") == ("", "")


def test_split_verb_distinguishes_archive_from_unarchive():
    """`--unarchive` 不能等同于 `--archive` (子串判断的老坑)"""
    assert _split_verb("--unarchive x")[0] != "archive"


def test_target_containing_list_is_not_swallowed_by_list_branch(handler, mgr, capsys):
    """目标里带 `list` 时不能再被"列表"分支吃掉 (老写法 `"list" in raw` 会)

    真 id 是 8 位 hex、不含 list, 所以钉**走的是哪条路**: 含 "list" 的 token 必须
    被当成**切换目标**处理 (找不到就报"不存在"), 而不是当成"打列表"。
    """
    mgr.create_thread(name="带 list 的名字")

    handler.handle_switch(_parse("/switch listing123"))
    out = capsys.readouterr().out

    # (2026-10-19 迁移) 原断言是 "对话线列表" not in out —— 列表来源改成真实会话后
    # 标题文字变了 (钉文字会误伤), 且前缀解析落地后"不存在的目标"不再调 switch_to。
    # 改成语义: 走的是**切换路径**(报不存在), 不是**列表路径**(那个会打"切进去继续"页脚)。
    assert "不存在" in out, "没当目标处理 —— 被'列表'分支吃了?"
    assert "切进去继续" not in out, "打的是列表, 不是切换"
    assert _split_verb("listing123")[0] == "listing123"
