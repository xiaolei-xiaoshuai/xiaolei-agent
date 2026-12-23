"""回归守卫：/goal 与 /loop 并列 + 顶层 /add 退役为 /goal add（2026-11-22）。

背景沿革：
- 2026-11-22 早：/loop（任务+验收条件、跑到条件全满足）改名 /goal（条件达成型，
  对标 Claude Code），顶层 /add 退役为 /goal add 子命令。
- 2026-11-22 晚（本守卫更新）：用户新增"事件/触发式外循环"需求，恢复独立顶层
  /loop（周期性+自愈，watch=True），与 /goal（一次性自检，watch=False）并列。
  两者共用 CommandType.LOOP 与 handle_loop，由 ParsedCommand._is_loop_cmd 区分。

本守卫坐实六件事（全部 hermetic，纯 CommandParser 解析 + MagicMock，不碰生产目录/外网）：
1. /goal 已注册且命中 LOOP 类（parse("/goal status") → action="status"）
2. COMMAND_MAP 与 COMMAND_HELP 均含 /goal 与 /loop（两者并列）
3. /loop 被识别为命令且打 _is_loop_cmd 标记（/goal 不打）
4. 顶层 /add 已退役：parse("/add …") 不再是命令；MAP/HELP 均无 /add
5. /goal add 解析命中 LOOP 类，追加文本原样作 action
6. handle_loop 把 "add …" 前缀路由进 handle_add（追加任务/条件走原 handle_add 逻辑）
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cli.command_parser import CommandParser, CommandType
from cli.handlers import loop_handler as lh


@pytest.fixture
def parser() -> CommandParser:
    return CommandParser()


def test_goal_registered_and_dispatches(parser: CommandParser) -> None:
    p = parser.parse("/goal status")
    assert p.is_command is True
    assert p.command_type == CommandType.LOOP
    assert p.action == "status"


def test_goal_start_form_parsed(parser: CommandParser) -> None:
    # 任务/条件全文作 action（自然语言型），/goal 「任务」「条件」不被切碎
    p = parser.parse('/goal 「写 x」/「y」')
    assert p.is_command is True
    assert p.command_type == CommandType.LOOP
    assert "写 x" in p.action


def test_goal_and_loop_both_registered(parser: CommandParser) -> None:
    # 2026-11-22：/loop 恢复为独立顶层命令，与 /goal 并列（watch 型 vs 自检型）
    assert "/goal" in parser.COMMAND_MAP
    assert "/loop" in parser.COMMAND_MAP
    assert "/goal" in parser.COMMAND_HELP
    assert "/loop" in parser.COMMAND_HELP


def test_loop_input_is_command_with_marker(parser: CommandParser) -> None:
    p = parser.parse("/loop status")
    assert p.is_command is True
    assert p.command_type == CommandType.LOOP
    assert p.action == "status"
    assert getattr(p, "_is_loop_cmd", False) is True
    # /goal 不打 _is_loop_cmd 标记
    g = parser.parse("/goal status")
    assert getattr(g, "_is_loop_cmd", False) is False


def test_top_level_add_removed(parser: CommandParser) -> None:
    # 顶层 /add 退役（2026-11-22）：不再是命令，追加只走 /goal add
    p = parser.parse("/add 写完报告 / 文件存在")
    assert p.is_command is False
    assert "/add" in p.remaining
    assert "/add" not in parser.COMMAND_MAP
    assert "/add" not in parser.COMMAND_HELP


def test_goal_add_form_parsed(parser: CommandParser) -> None:
    # /goal add 命中 LOOP 类；"add …" 整段作 action（追加文本原样透传）
    p = parser.parse('/goal add 「写报告」/「文件存在」')
    assert p.is_command is True
    assert p.command_type == CommandType.LOOP
    assert p.action.startswith("add ")


def test_goal_add_routes_to_add_handler() -> None:
    # handle_loop 把 "add …" 前缀路由进 handle_add：追加任务+条件，不新建循环
    cli = MagicMock()
    cli.user_id = "u-goaladd"
    cli.session_id = "s-goaladd"
    fake_lm = MagicMock()
    fake_lm.loop_id = "loop_goaladd"
    # 全部任务/条件已终态 → 走 persist 分支，不触发重驱动（不碰真 LLM）
    fake_lm.tasks = [{"desc": "t", "done": True}]
    fake_lm.conditions = [{"desc": "c", "satisfied": True}]
    cli.loop_manager = fake_lm

    asyncio.run(lh.handle_loop(SimpleNamespace(action="add 「写报告」/「文件存在」"), cli))

    fake_lm.add_task.assert_called_once_with("写报告")
    fake_lm.add_condition.assert_called_once_with("文件存在")
    # 追加路由不得新建 LoopManager / 不得 start_loop
    fake_lm.start_loop.assert_not_called()


# ── F9c-lite：/goal status 列出全部 loop + loop_id 显式选 ──────────────

def _fake_cli(user_id: str = "u-status") -> MagicMock:
    cli = MagicMock()
    cli.user_id = user_id
    cli.session_id = "s-status"
    cli.loop_manager = None
    return cli


def test_show_loop_status_lists_all_loops(capsys, monkeypatch):
    """多循环时 status 列出全部，不只显示 latest（跨进程串门修复）。"""
    entries = [
        {"loop_id": "loop_aaa_1111", "iteration": 3, "max_iterations": 10,
         "done": False, "exit_reason": None, "saved_at": "t1"},
        {"loop_id": "loop_bbb_2222", "iteration": 5, "max_iterations": 10,
         "done": True, "exit_reason": "all_done", "saved_at": "t2"},
    ]
    monkeypatch.setattr(lh, "list_loops", lambda uid: entries)
    cli = _fake_cli()
    lh._show_loop_status(cli)
    out = capsys.readouterr().out
    assert "共 2 个" in out, out
    assert "aaa" in out, out
    assert "bbb" in out, out


def test_show_loop_status_prefix_detail(capsys, monkeypatch):
    """指定 loop_id 前缀且唯一时，展开该循环详情。"""
    entries = [
        {"loop_id": "loop_aaa_1111", "iteration": 3, "max_iterations": 10,
         "done": False, "exit_reason": None, "saved_at": "t1"},
        {"loop_id": "loop_bbb_2222", "iteration": 5, "max_iterations": 10,
         "done": True, "exit_reason": "all_done", "saved_at": "t2"},
    ]
    monkeypatch.setattr(lh, "list_loops", lambda uid: entries)
    state = {
        "loop_id": "loop_bbb_2222", "session_id": "s-b", "iteration": 5,
        "max_iterations": 10,
        "tasks": [{"desc": "t1", "done": True}],
        "conditions": [{"desc": "c1", "satisfied": True}],
        "exit_reason": "all_done", "done": True,
    }
    monkeypatch.setattr(lh, "load_loop_state", lambda lid, uid: state if lid == "loop_bbb_2222" else None)
    cli = _fake_cli()
    lh._show_loop_status(cli, loop_id_prefix="loop_bbb")
    out = capsys.readouterr().out
    assert "外层循环详情" in out, out
    assert "all_done" in out, out
    assert "1/1" in out, out


def test_show_loop_status_prefix_ambiguous(capsys, monkeypatch):
    """前缀命中多个 → 提示更精确，不展开任一。"""
    entries = [
        {"loop_id": "loop_aaa_1111", "iteration": 1, "max_iterations": 10,
         "done": False, "exit_reason": None, "saved_at": "t1"},
        {"loop_id": "loop_aaa_2222", "iteration": 2, "max_iterations": 10,
         "done": False, "exit_reason": None, "saved_at": "t2"},
    ]
    monkeypatch.setattr(lh, "list_loops", lambda uid: entries)
    cli = _fake_cli()
    lh._show_loop_status(cli, loop_id_prefix="loop_aaa")
    out = capsys.readouterr().out
    assert "命中" in out or "多个" in out, out


def test_show_loop_status_no_loop(capsys, monkeypatch):
    monkeypatch.setattr(lh, "list_loops", lambda uid: [])
    cli = _fake_cli()
    lh._show_loop_status(cli)
    out = capsys.readouterr().out
    assert "没有运行中的外层循环" in out, out


def test_resolve_loop_manager_by_prefix_unique(monkeypatch):
    entries = [
        {"loop_id": "loop_aaa_1111", "session_id": "s-a", "iteration": 1,
         "tasks": [], "conditions": [], "exit_reason": None, "done": False,
         "max_iterations": 10, "saved_at": "t1"},
        {"loop_id": "loop_bbb_2222", "session_id": "s-b", "iteration": 5,
         "tasks": [], "conditions": [], "exit_reason": "all_done", "done": True,
         "max_iterations": 10, "saved_at": "t2"},
    ]
    monkeypatch.setattr(lh, "list_loops", lambda uid: entries)
    state_b = {"loop_id": "loop_bbb_2222", "session_id": "s-b", "iteration": 5,
               "tasks": [], "conditions": [], "exit_reason": "all_done", "done": True,
               "max_iterations": 10}
    monkeypatch.setattr(lh, "load_loop_state", lambda lid, uid: state_b if lid == "loop_bbb_2222" else None)
    cli = _fake_cli()
    lm = lh._resolve_loop_manager(cli, loop_id_prefix="loop_bbb")
    assert lm is not None
    assert lm.loop_id == "loop_bbb_2222"
    assert lm.done is True


def test_handle_loop_status_routes_prefix(monkeypatch):
    """/goal status <prefix> 把前缀传给 _show_loop_status。"""
    called = {}

    def fake_show(cli, loop_id_prefix=""):
        called["prefix"] = loop_id_prefix

    monkeypatch.setattr(lh, "_show_loop_status", fake_show)
    cli = _fake_cli()
    asyncio.run(lh.handle_loop(SimpleNamespace(action="status loop_bbb_2222"), cli))
    assert called["prefix"] == "loop_bbb_2222", called


def test_handle_loop_status_plain(monkeypatch):
    called = {}

    def fake_show(cli, loop_id_prefix=""):
        called["prefix"] = loop_id_prefix

    monkeypatch.setattr(lh, "_show_loop_status", fake_show)
    cli = _fake_cli()
    asyncio.run(lh.handle_loop(SimpleNamespace(action="status"), cli))
    assert called["prefix"] == "", called


# ── F9a：/goal add 解析「…」保护优先，斜杠只在配对边界切 ───────────────

def test_parse_add_action_slash_inside_brackets_not_split():
    # 任务文本里的「/tmp/...」斜杠不得切分任务/条件；「…」段优先
    task, cond = lh._parse_add_action(
        '「在 /tmp/goal_add_demo 再写 note.txt」/「文件存在」')
    assert task == "在 /tmp/goal_add_demo 再写 note.txt", task
    assert cond == "文件存在", cond


def test_parse_add_action_single_bracket_segment():
    task, cond = lh._parse_add_action("「写报告」")
    assert task == "写报告", task
    assert cond == "", cond


def test_parse_add_action_no_wrap_slash_preserved():
    # 无包裹段时保留旧斜杠切分语义（左任务/右条件）
    task, cond = lh._parse_add_action("write report / file exists")
    assert task == "write report", task
    assert cond == "file exists", cond


def test_parse_add_action_mixed_brackets_then_slash():
    # 两段「」后再出现斜杠只在配对边界切
    task, cond = lh._parse_add_action(
        '「创建 report.md」/「检查 report.md 存在」/多余段')
    assert task == "创建 report.md", task
    assert cond == "检查 report.md 存在", cond
