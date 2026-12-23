"""回归守卫: 非交互续接 (argv `-c` / REPL 文本) 的作答通道 (2026-12-19)。

## 背景

P0-B 给**交互弹窗**重驱接了作答通道 (chat_handler._gc_continuation_instruction:
「用户已回答: 「…」→ 直接按此结论行动，不要重问、不要再列选项」), 但非交互续接
(`xiaolei -c "继续上次: 选方案 B"` / REPL 说「继续上次: 选方案 B」) 没有该通道:
用户带指示续接时, 指示只作为任务匹配 hint, 不进重驱任务文本 → 内层若在交接点
停过 (等待确认/作答), 会原样重问一遍 (cf934e6e 坑 5 的非交互形)。

## 修法

`task_continuation.continuation_user_reply_constraint(user_text)` — 续接文本携带
实质指示 (非空 / 非纯口令 / 非编号 / 非 list) 时, 追加约束段进重驱任务文本;
纯口令 ("继续" / "继续上次") → ""。接线两点:
- `resolve_cli_continuation` 的 3 处 found=True 返回 (编号/chooser 场景 hint 为纯,
  约束段自然为 "", 统一拼接不分支)
- `maybe_attach_continuation` 的 found=True 返回

跨文件不变式: 约束尾句与 chat_handler 弹窗通道共用「不要重问、不要再列选项」
(core 不 import cli → 用源码结构断言, 同 11-30 的守卫口径)。
"""

import inspect
import json

import pytest

from core.memory import conversation_ledger as _cl_mod
from core.memory import task_continuation as tc

POPUP_PHRASE = "不要重问、不要再列选项"


@pytest.fixture(autouse=True)
def _hermetic_ledger(tmp_path, monkeypatch):
    """与 test_regress_continuation_scoped_to_session 同口径:
    封掉账本源 (HISTORY_ROOT → tmp), goals 走 conftest 的 XIAOLEI_STATE_DIR temp。"""
    monkeypatch.setattr(_cl_mod, "HISTORY_ROOT", tmp_path / "history")


TASK_A = "'/Volumes/应用及项目扩展/deerflow' 分析这个项目"
TASK_B = "'/Volumes/应用及项目扩展/Creator' 你来分析一下这个项目"


def _write_goal(saved_at: str, task: str, exit_reason: str = "middleware_kill_plan") -> None:
    d = tc._goals_dir()
    d.mkdir(parents=True, exist_ok=True)
    g = {"task": task, "exit_reason": exit_reason,
         "rounds_done": 1, "max_rounds": 10, "saved_at": saved_at,
         "files_written": [], "progress_note": ""}
    p = d / f"{abs(hash(task)) % 10**16:016x}.json"
    p.write_text(json.dumps(g, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def one_goal():
    _write_goal("2026-12-19T09:00:00", TASK_A)


@pytest.fixture
def two_goals(one_goal):
    _write_goal("2026-12-19T09:30:00", TASK_B)


# ── 1) 纯函数语义 ──────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "", None, "继续", "继续上次", "接着做", "2", "继续 上次",
])
def test_helper_empty_for_pure_commands(text):
    """空文本 / 纯续接口令 / 显式编号 → 不追加约束段 (避免空壳指示误导重驱)。"""
    assert tc.continuation_user_reply_constraint(text) == ""


def test_helper_extracts_instruction_from_shell():
    """「继续上次: 选方案 B」→ 剥掉壳, 约束段带指示本体 + 不变式尾句。"""
    c = tc.continuation_user_reply_constraint("继续上次: 选方案 B")
    assert c.startswith("\n\n")
    assert "选方案 B" in c
    assert POPUP_PHRASE in c
    assert "「继续上次" not in c  # 壳剥干净, 指示本体不带续接壳


def test_helper_plain_instruction_kept():
    c = tc.continuation_user_reply_constraint("把报告写完, 别再列选项")
    assert "把报告写完" in c and POPUP_PHRASE in c


def test_helper_truncates_to_300_chars():
    long_instr = "X" * 400
    c = tc.continuation_user_reply_constraint(long_instr)
    assert "X" * 300 in c and "X" * 301 not in c


# ── 2) argv `-c` 面 ────────────────────────────────────────────────────

def test_argv_specific_hint_gets_constraint(one_goal):
    """`-c "<具体任务>"` 匹配断点 → 重驱文本 = 任务 + 续接块 + 约束段。"""
    cmd, found = tc.resolve_cli_continuation([TASK_A])
    assert found is True
    assert "<任务接续>" in cmd
    assert POPUP_PHRASE in cmd
    assert TASK_A in cmd


def test_argv_pure_hint_no_constraint(two_goals):
    """纯口令 + 多个未完成 + 无 chooser (非交互) → found=False, 打印菜单走编号,
    不追加约束段。"""
    cmd, found = tc.resolve_cli_continuation(["继续"])
    assert found is False
    assert POPUP_PHRASE not in cmd


def test_argv_numeric_no_constraint(two_goals):
    """编号命中 → 走菜单第 N 个, hint 是编号不是指示 → 不追加约束段。"""
    cmd, found = tc.resolve_cli_continuation(["2"])
    assert found is True
    assert "<任务接续>" in cmd
    assert POPUP_PHRASE not in cmd


def test_argv_list_still_list_only(two_goals):
    """`-c list` 口径不变: 只列不接, 不挂块不挂约束。"""
    cmd, found = tc.resolve_cli_continuation(["list"])
    assert found is False
    assert "<任务接续>" not in cmd and POPUP_PHRASE not in cmd


# ── 3) REPL 文本面 ────────────────────────────────────────────────────

def test_repl_instruction_gets_constraint(one_goal):
    """REPL 说「继续上次: 选方案 B」(hint=TASK_A 锁定本会话断点) → 挂块 + 约束段。"""
    new_text, attached, marker = tc.maybe_attach_continuation(
        "继续上次: 选方案 B", task_hint=TASK_A)
    assert attached is True and marker is True
    assert "<任务接续>" in new_text
    assert POPUP_PHRASE in new_text
    assert "选方案 B" in new_text


def test_repl_pure_command_no_constraint(one_goal):
    """REPL 纯口令「继续上次」→ 挂块但不追加约束段 (没指示可传)。"""
    new_text, attached, marker = tc.maybe_attach_continuation(
        "继续上次", task_hint=TASK_A)
    assert attached is True
    assert POPUP_PHRASE not in new_text


def test_repl_idempotent_no_double_attach(one_goal):
    """文本已挂过 <任务接续> → 原样返回 (幂等), 不二次追加。"""
    first, attached, _ = tc.maybe_attach_continuation("继续上次", task_hint=TASK_A)
    assert attached is True
    again, attached2, _ = tc.maybe_attach_continuation(first, task_hint=TASK_A)
    assert again == first and attached2 is False


# ── 4) 跨文件不变式: 与弹窗通道同一措辞 (源码结构守卫, core 不 import cli) ─

def test_constraint_tail_phrase_aligned_with_popup_channel(one_goal):
    """P0-B 弹窗通道 (chat_handler._gc_continuation_instruction) 与非交互通道
    共用不变式「不要重问、不要再列选项」— 两边源码必须同时在场, 防单侧漂移。"""
    from cli.handlers import chat_handler
    assert POPUP_PHRASE in inspect.getsource(tc.continuation_user_reply_constraint)
    assert POPUP_PHRASE in inspect.getsource(chat_handler._gc_continuation_instruction)
