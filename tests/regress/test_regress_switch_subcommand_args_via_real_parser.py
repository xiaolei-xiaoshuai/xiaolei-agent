"""回归守卫: `/switch` 子命令的参数必须经**真解析器**打进来。

## 根因 (2026-10-19 用 `python cli.py "/switch ..."` 冒烟跑出来的)

`CommandParser` 把**第一个 token** 放进 `action`, 其余全放进 `remaining`:

```
/switch --delete abc   →  action='--delete',  remaining='abc'
/switch --new 我的线    →  action='--new',     remaining='我的线'
```

而 `handle_switch` 原先只拼 `action + params` → **载荷被整条吞掉**, 于是
`--new <名字>` / `--delete <id>` / `--archive <id>` 在真 CLI 下全部退化成
"用法: /switch --delete <对话线ID>"（id 根本没传进去）。

## 为什么原有的 e2e 测试没抓到

`tests/test_switch_command_e2e.py` 是**手搓** `ParsedCommand` 的:

```python
parsed.action = "--delete xxx"      # 整串塞进 action
```

这跟真解析器的产物 (action='--delete', remaining='xxx') **不同形**, 所以一直绿。

→ 本文件一律走 `CommandParser().parse()` 真解析, **不许手搓**。这也是这次
"真 CLI 冒烟"给出的通用教训：命令层测试的手搓输入, 要跟真解析器对齐。
"""

import pytest
from unittest.mock import MagicMock

from cli.command_parser import CommandParser
from cli.handlers.session_handler import SessionHandler, _joined_command_args
from core.conversation_threads import ConversationThreadManager
from core.memory.session_db_standard import StandardSessionDB


@pytest.fixture
def mock_cli(tmp_path):
    """hermetic: DB 落 tmp_path, 绝不碰 ~/.xiaolei"""
    db = StandardSessionDB(db_path=str(tmp_path / "session_standard.db"))
    cli = MagicMock()
    cli.session_id = ""
    cli.chat_history = []
    cli.user_id = "test_user"
    cli.running = True
    cli.thread_manager = ConversationThreadManager(db=db)
    return cli


@pytest.fixture
def handler(mock_cli):
    return SessionHandler(mock_cli)


def _parse(s: str):
    """唯一入口: 真解析器 (手搓 ParsedCommand 是上次漏掉 bug 的原因)"""
    return CommandParser().parse(s)


# ── 前提守卫: 真解析器的形状 ──────────────────────────────────────────────────

def test_parser_puts_payload_in_remaining():
    """钉住前提: `--flag` 的载荷落在 remaining —— 这条若变, 下面的修复要重审"""
    c = _parse("/switch --delete abc123")
    assert c.action == "--delete"
    assert c.remaining == "abc123"

    c2 = _parse("/switch --new 我的对话线")
    assert c2.action == "--new"
    assert c2.remaining == "我的对话线"


def test_joined_args_keeps_action_remaining_params():
    """参数字符串必须三段都带 (action + remaining + params.values())"""
    for s in ("/switch --delete abc123", "/switch --new 我的对话线", "/switch --archive x y"):
        c = _parse(s)
        joined = _joined_command_args(c)
        for piece in [c.action, c.remaining]:
            if piece:
                assert piece in joined, f"{s!r} 的 {piece!r} 被丢了"


# ── 三个子命令在真解析器下必须真的生效 ───────────────────────────────────────

def test_new_applies_name_from_real_parser(handler, mock_cli, capsys):
    """`/switch --new 冒烟测试线` → 对话线名字必须真的叫这个"""
    handler.handle_switch(_parse("/switch --new 冒烟测试线"))
    capsys.readouterr()

    assert mock_cli.session_id, "没切到新对话线"
    created = mock_cli.thread_manager.get_thread(mock_cli.session_id)
    assert created is not None
    assert created.display_name == "冒烟测试线", (
        f"名字丢了, 建成默认名 {created.display_name!r} —— remaining 又没拼回去?")


def test_delete_really_deletes_from_real_parser(handler, mock_cli, capsys):
    """`/switch --delete <id>` → 真的删掉, 而不是吐"用法提示\""""
    t = mock_cli.thread_manager.create_thread(name="待删")
    mock_cli.thread_manager._db.record_message(t.thread_id, "user", "一句话")
    mock_cli.thread_manager._db.record_message(t.thread_id, "assistant", "回一句")

    handler.handle_switch(_parse(f"/switch --delete {t.thread_id}"))
    out = capsys.readouterr().out

    assert "用法" not in out, "id 没传进 handler, 退化成用法提示"
    assert mock_cli.thread_manager.get_thread(t.thread_id) is None, "对话线还在, 没删掉"


def test_delete_leaves_no_orphan_messages(handler, mock_cli, capsys):
    """`/switch --delete` 必须连消息一起删 (否则库里留一堆再没人能读到的孤儿行)。

    根因: `delete_thread(cascade_messages=...)` 的实参原先直传 `db.delete()`,
    而那个形参是 `cascade_**children**` → 一条消息都没删过 (真跑实测删完仍剩 14 行)。
    """
    db = mock_cli.thread_manager._db
    t = mock_cli.thread_manager.create_thread(name="待删2")
    for i in range(5):
        db.record_message(t.thread_id, "user", f"第{i}句")

    assert db.count_messages(t.thread_id) == 5

    handler.handle_switch(_parse(f"/switch --delete {t.thread_id}"))
    capsys.readouterr()

    assert db.count_messages(t.thread_id) == 0, "消息行成了孤儿, 没跟着删"


def test_archive_really_archives_from_real_parser(handler, mock_cli, capsys):
    """`/switch --archive <id>` → 真的归档"""
    t = mock_cli.thread_manager.create_thread(name="待归档")

    handler.handle_switch(_parse(f"/switch --archive {t.thread_id}"))
    out = capsys.readouterr().out

    assert "用法" not in out, "id 没传进 handler, 退化成用法提示"
    archived = mock_cli.thread_manager.get_thread(t.thread_id)
    assert archived is not None
    assert archived.status == "archived"


def test_delete_clears_current_session_id(handler, mock_cli, capsys):
    """删掉**当前**对话线时要把 session_id 清空 (否则继续落账到已删会话)"""
    t = mock_cli.thread_manager.create_thread(name="当前线")
    mock_cli.session_id = t.thread_id

    handler.handle_switch(_parse(f"/switch --delete {t.thread_id}"))
    capsys.readouterr()

    assert mock_cli.session_id == ""
    assert mock_cli.chat_history == []


# ── 原本就好的两条, 不能被这次修改弄坏 ───────────────────────────────────────

def test_list_still_works(handler, mock_cli, capsys):
    """`--list` 仍能列出会话。

    (2026-10-19 迁移) 断言从"输出里有『对话线列表』字样"改成**语义**: 自己建的
    对话线要出现在列表里。原因: 列表来源已从"只列 active 的对话线"改成"列真实
    会话 (含在跑的任务)", 标题文字随之变化 —— 钉文字会让"改文案"误伤守卫。
    """
    mock_cli.thread_manager.create_thread(name="甲")
    handler.handle_switch(_parse("/switch --list"))
    out = capsys.readouterr().out
    assert "甲" in out, "自己建的对话线没出现在列表里"
    assert "切进去继续" in out


def test_direct_switch_still_works(handler, mock_cli, capsys):
    t = mock_cli.thread_manager.create_thread(name="乙")
    handler.handle_switch(_parse(f"/switch {t.thread_id}"))
    capsys.readouterr()
    assert mock_cli.session_id == t.thread_id
