"""回归守卫: 裸 `/switch` 在真终端里开 **TUI 选择器** (↑↓ 选 + 回车进入)。

## 用户要求 (2026-10-20)

"既然都做到这格式了的话，那为什么不可以做成一个 TUI，和我们之前的那个 TUI
设计一样，可以用上下键选择，然后直接进入的那种...然后就不需要敲某一个指定的
对话了"

接的原件是 `cli/curses_ui.curses_radiolist` (模型选择器/插件选择器同一个),
所以这里守的是**接线契约**, 不重测 curses 本身:

1. 双 TTY → 开选择器 (`searchable=True`, 光标本行落在当前会话上);
2. 选中 → 走原 `/switch <id>` 切换路径 (同一套前缀解析/历史回灌);
3. ESC 取消 → 什么都不做, **不甩一屏列表**;
4. 非双 TTY (管道/CI/我的冒烟脚本) → 回落文本列表, 行为与旧版一致;
5. 选择器起不来 (curses 报错) → 回落文本列表, 别把 `/switch` 弄成不可用。

## 顺带守住的排版 bug (同一轮真机截图发现)

旧列表用固定 `width - 52` 算任务名预算, 但前缀会变长 (带 `(疑似已断)` 的状态
标签、更早会话的"月-日"时间) —— 实测 63 格前缀 + 28 格标题 = 91 > 80,
rich 把标题折到下一行, 看着像排版坏了。现在按**每行真实前缀宽度**算预算。
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from rich.cells import cell_len

from cli.command_parser import CommandParser
from cli.handlers import session_handler as sh
from core.conversation_threads import ConversationThreadManager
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


def _ago_iso(minutes: int) -> str:
    return (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _seed(db, sid, *, status="complete", task="", rows=2, ago_min=0):
    meta = {"task": task} if task else {}
    db.upsert(sid, status=status, meta=meta)
    for i in range(rows):
        db.record_message(sid, "user" if i % 2 == 0 else "assistant", f"消息{i}")
    if ago_min:
        db._conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (_ago_iso(ago_min), sid))
        db._conn.execute("UPDATE messages SET created_at=? WHERE session_id=?",
                         (_ago_iso(ago_min), sid))
        db._conn.commit()
    return sid


@pytest.fixture
def tty(monkeypatch):
    """把 `_is_interactive()` 骗成 True —— 双 TTY 判定是唯一的交互门。"""
    monkeypatch.setattr(sh, "_is_interactive", lambda: True)


class _Recorder:
    """替身 radiolist: 记下调用参数, 返回预设下标 (或抛异常)。"""

    def __init__(self, ret=None, boom=None, match=None):
        self.ret = ret
        self.boom = boom
        self.match = match          # 按标签子串找下标 (比硬编码位置稳)
        self.calls = []
        self.labels = None

    def __call__(self, title, labels, **kwargs):
        self.calls.append((title, kwargs))
        self.labels = list(labels)
        if self.boom:
            raise self.boom
        if self.match is not None:
            for i, line in enumerate(labels):
                if self.match in line:
                    return i
            raise AssertionError(f"标签里没有 {self.match!r}: {labels}")
        return self.ret


# ── 1. 开选择器 (双 TTY) ────────────────────────────────────────────────────

def test_bare_switch_opens_picker_with_search(handler, db, tty, monkeypatch):
    """裸 `/switch` → 选择器 (不是一屏文本), 且带搜索 (库里有 9568 条)。"""
    _seed(db, "aa000001", task="任务甲")
    _seed(db, "aa000002", task="任务乙")
    rec = _Recorder(ret=-1)     # ESC
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", rec)

    handler.handle_switch(_parse("/switch"))

    assert rec.calls, "双 TTY 下裸 /switch 没有开选择器"
    _title, kwargs = rec.calls[0]
    assert kwargs.get("searchable") is True, "没开 `/` 搜索 — 几千条会话没法找"
    assert rec.labels and any("任务甲" in line for line in rec.labels)


def test_picker_starts_on_current_session(handler, mgr, db, tty, monkeypatch):
    """光标本行 = 当前会话 —— 打开就知道"我现在在哪"。"""
    _seed(db, "aa000001", task="任务甲")
    _seed(db, "aa000002", task="任务乙")
    handler.cli.session_id = "aa000002"
    rec = _Recorder(ret=-1)
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", rec)

    handler.handle_switch(_parse("/switch"))

    _title, kwargs = rec.calls[0]
    selected = kwargs["selected"]
    assert "(当前)" in rec.labels[selected], rec.labels[selected]


# ── 2. 选中 → 真的切过去 ───────────────────────────────────────────────────

def test_picker_choice_switches_session(handler, db, tty, monkeypatch):
    """↑↓ 选完回车 → 与 `/switch <id>` 同一条路径 (切会话 + 铺历史)。"""
    _seed(db, "aa000001", task="任务甲")
    _seed(db, "aa000002", task="任务乙")
    rec = _Recorder(match="aa000002")
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", rec)

    handler.handle_switch(_parse("/switch"))

    assert handler.cli.session_id == "aa000002", "选中的会话没真的切过去"
    assert rec.labels and any("aa000002" in line for line in rec.labels)


def test_picker_choice_runs_transcript_and_alias(handler, db, tty, monkeypatch, capsys):
    """选中后照样打印"已切换 + 上次对话" — 别只剩一句 已切换。"""
    _seed(db, "aa000001", task="任务甲", rows=4)
    rec = _Recorder(match="aa000001")
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", rec)

    handler.handle_switch(_parse("/switch"))
    out = capsys.readouterr().out

    assert "已切换会话" in out
    assert "上次对话" in out


# ── 3. ESC 取消 = 什么都不做 ────────────────────────────────────────────────

def test_picker_cancel_does_nothing(handler, db, tty, monkeypatch, capsys):
    """ESC → 不回退成文本列表 (那等于"取消还甩你一脸"), 当前会话也不变。"""
    _seed(db, "aa000001", task="任务甲")
    _seed(db, "aa000002", task="任务乙")
    before = handler.cli.session_id
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", _Recorder(ret=-1))

    handler.handle_switch(_parse("/switch"))
    out = capsys.readouterr().out

    assert handler.cli.session_id == before
    assert "◇ 会话 (" not in out, "取消后还在打印列表"


# ── 4. 非 TTY / curses 起不来 → 回落文本列表 ───────────────────────────────

def test_non_tty_falls_back_to_text_list(handler, db, monkeypatch, capsys):
    """管道/CI (我的冒烟脚本就是管道) 必须还是原来的文本列表。"""
    _seed(db, "aa000001", task="任务甲")
    _seed(db, "aa000002", task="任务乙")
    monkeypatch.setattr(sh, "_is_interactive", lambda: False)
    rec = _Recorder(ret=0)
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", rec)

    handler.handle_switch(_parse("/switch"))
    out = capsys.readouterr().out

    assert not rec.calls, "非 TTY 竟然开了 curses"
    assert "aa000001" in out and "aa000002" in out


def test_picker_crash_falls_back_to_text_list(handler, db, tty, monkeypatch, capsys):
    """curses 起不来 (TERM 坏/无 tty) → 回落文本列表, `/switch` 不能变砖。"""
    _seed(db, "aa000001", task="任务甲")
    _seed(db, "aa000002", task="任务乙")
    monkeypatch.setattr("cli.curses_ui.curses_radiolist",
                        _Recorder(boom=RuntimeError("curses 挂了")))

    handler.handle_switch(_parse("/switch"))
    out = capsys.readouterr().out

    assert "aa000001" in out and "aa000002" in out


# ── 5. 排版: 一行不折行 (同一轮真机截图发现的 bug) ─────────────────────────

_ITEMS = [
    {   # 今天的会话: 时间只有 "时:分"
        "id": "1b9a6925", "label": "已完成", "title": "搜索百度热搜", "turns": 1,
        "rows": 10, "last_activity": datetime.now().isoformat(timespec="seconds"),
        "stale": False, "is_child": False,
    },
    {   # 更长: 僵尸标签 + 更早的"月-日"时间 + 中文标题
        "id": "165641", "label": "进行中", "title": "任务：请调用 filesystem MCP 服务器",
        "turns": 1, "rows": 4,
        "last_activity": (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds"),
        "stale": True, "is_child": False,
    },
    {   # 子任务: 多一段 "↳子任务"
        "id": "2026-10-01_053510_标题", "label": "已完成",
        "title": "MAIN_TASK: 综合调研——派子代理抓取页面并汇总",
        "turns": 12, "rows": 441,
        "last_activity": (datetime.now() - timedelta(days=19)).isoformat(timespec="seconds"),
        "stale": False, "is_child": True,
    },
]


@pytest.mark.parametrize("width", [80, 100, 120])
def test_overview_rows_never_wrap(width):
    """每行显示宽度 ≤ 终端宽 —— 否则 rich 折行, 续行顶到第 0 列。"""
    for _it, line in sh._overview_rows(_ITEMS, "1b9a6925", width):
        assert cell_len(line) <= width, f"{cell_len(line)} > {width}: {line!r}"


@pytest.mark.parametrize("width", [80, 100, 120])
def test_overview_rows_keep_status_and_id(width):
    """截的只能是任务名 —— id/状态/轮行不能丢 (丢了就没法认/切)。"""
    rows = sh._overview_rows(_ITEMS, "1b9a6925", width)
    assert "●" in rows[0][1] and "1b9a6925" in rows[0][1]
    assert "[进行中(疑似已断)]" in rows[1][1]
    assert "↳子任务" in rows[2][1]
    assert "441 行" in rows[2][1]


def test_overview_rows_plain_for_curses():
    """选择器标签是**纯文本** (curses 不认 rich markup, 留着方括号就多余)。"""
    labels = [line for _it, line in sh._overview_rows(_ITEMS, "", 100)]
    assert labels and all("\\[" not in line for line in labels), "escape() 只该用在 rich 打印侧"
    assert any("[已完成]" in line for line in labels), "状态标签要原样可见"


# ── 6. 选择器专用标签 (真 pty 跑出来的两个缺陷) ─────────────────────────────

def test_picker_labels_have_no_second_radio_mark():
    """curses 自己画 `→ (●)`, 标签里再来个 ○ 就是两个指示灯 (真机截图里的怪相)。"""
    labels = [line for _it, line in
              sh._overview_rows(_ITEMS, "1b9a6925", 100, with_mark=False)]
    assert not any("○" in line or "●" in line for line in labels), labels
    assert any("(当前)" in line for line in labels), "当前会话要在标签里标出来"


def test_picker_labels_reserve_room_for_curses_prefix():
    """` → (●) ` 占 7 格 —— 标签必须留出来, 否则任务名被屏幕右缘切掉。"""
    width = 100
    labels = [line for _it, line in
              sh._overview_rows(_ITEMS, "1b9a6925", width - 7, with_mark=False)]
    for line in labels:
        assert cell_len(line) + 7 <= width, f"{cell_len(line)}+7 > {width}: {line!r}"


def test_picker_uses_room_for_curses_prefix(handler, db, tty, monkeypatch):
    """接线层面再守一次: 选择器拿到的标签 ≤ 终端宽 - 7。"""
    _seed(db, "aa000001", task="任务甲" * 40)
    rec = _Recorder(ret=-1)
    monkeypatch.setattr("cli.curses_ui.curses_radiolist", rec)
    monkeypatch.setattr(sh, "_term_width", lambda default=100: 80)

    handler.handle_switch(_parse("/switch"))

    assert rec.labels
    for line in rec.labels:
        assert cell_len(line) + 7 <= 80, line
