# 回归守卫: 裸 /orchestrate 在 TTY 弹 Pattern 选择框, 非 TTY 保持打印列表 (2026-10-07 P1+P2; 2026-11-20 精简为 2 Pattern)
#
# 根因: 裸 /orchestrate (无参数) 只打印 2 种 Pattern 列表让用户抄编号再敲一遍,
# 没有交互选择入口; 修复后 TTY 走 cli/popups.py select_option 弹窗 (与澄清选项
# 同一条弹窗路径), 选完再问任务描述, 直接复用既有 forced_pattern 强制分支;
# 非 TTY (管道/重定向/测试) 保留原打印列表, 行为逐字节不变。
# 接线位置: cli/handlers/chat_handler.py handle_orchestrate `if not full:` 分支。
#
# 守卫: ① TTY + 弹窗选中 "1. ..." + 输入任务 → _forced_pattern=="1" 且
# _run_ad_hoc 收到任务串 ② 非 TTY 不弹窗, 打印列表仅含 ①/③

import asyncio
import contextlib
import io
import sys
import unittest.mock as mock

import pytest


def _run_handler_coro(coro):
    """用独立事件循环跑协程 (隔离全局污染, 不依赖 get_event_loop)。"""
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(coro)
    finally:
        asyncio.set_event_loop(None)
        loop.close()


class _TTY:
    """isatty()=True 的伪终端对象 (写入丢弃, 仅供 rich/print 落盘)。"""

    encoding = "utf-8"

    def __init__(self):
        self.buf = []

    def isatty(self):
        return True

    def write(self, s):
        self.buf.append(s)
        return len(s)

    def flush(self):
        pass


def test_bare_orchestrate_tty_pops_pattern_and_runs(monkeypatch):
    """TTY: 弹窗选第 1 项 + 输入任务 → _forced_pattern=="1", _run_ad_hoc 收到任务。"""
    import cli.colors as colors
    import cli.handlers.chat_handler as ch
    from cli.command_parser import get_command_parser
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)

    monkeypatch.setattr(sys, "stdin", _TTY())
    monkeypatch.setattr(sys, "stdout", _TTY())

    pop_calls = []

    async def fake_select(question, options, *, header="", allow_custom=False):
        # 2026-11-15 语义迁移: select_option 新增 allow_custom (None→True 自动) 默认翻转,
        # 系统固定 2 Pattern 枚举调用点显式 allow_custom=False → fake 必须收参, 否则 TypeError。
        assert allow_custom is False, "2 Pattern 枚举是系统固定点, 必须显式关「其他」"
        pop_calls.append((question, options))
        assert len(options) == 2, "弹窗必须给 2 种 Pattern"
        return options[0]  # "1. ① 纯并行收集→汇总（最常用）"

    monkeypatch.setattr(ch, "select_option", fake_select)

    prompts = []

    class _StubConsole:
        def print(self, *args, **kwargs):
            pass

        def input(self, prompt=""):
            prompts.append(prompt)
            return "分析当前项目架构"

    monkeypatch.setattr(colors, "_console", _StubConsole())

    ran = []

    async def fake_run_ad_hoc(task):
        ran.append(task)

    monkeypatch.setattr(h, "_run_ad_hoc", fake_run_ad_hoc)

    _run_handler_coro(h.handle_orchestrate(get_command_parser().parse("/orchestrate")))

    assert len(pop_calls) == 1, "TTY 裸 /orchestrate 必须弹一次选择框"
    question, options = pop_calls[0]
    assert "Pattern" in question or "编号" in question
    # 选中 "1. ..." → 强制 Pattern 1
    assert getattr(h, "_forced_pattern", "") == "1"
    # 问了任务描述, 且 _run_ad_hoc 收到它
    assert prompts and "任务" in prompts[0]
    assert ran == ["分析当前项目架构"]


def test_bare_orchestrate_non_tty_keeps_printed_list(monkeypatch):
    """非 TTY: 不弹窗, 仍打印 2 种 Pattern 完整列表 (旧行为逐字节保留)。"""
    import cli.handlers.chat_handler as ch
    from cli.command_parser import get_command_parser
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)

    # pytest 默认 stdin 非 TTY; 再显式钉住, 防宿主环境是真终端
    class _NonTTY:
        def isatty(self):
            return False

        def write(self, s):
            return len(s)

        def flush(self):
            pass

        encoding = "utf-8"

    monkeypatch.setattr(sys, "stdin", _NonTTY())
    monkeypatch.setattr(sys, "stdout", _NonTTY())

    pop_calls = []

    async def fake_select(question, options, *, header="", allow_custom=False):
        # 2026-11-15 语义迁移: 同上, fake 必须收 allow_custom 参数
        assert allow_custom is False
        pop_calls.append(options)
        return None

    monkeypatch.setattr(ch, "select_option", fake_select)

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
        _run_handler_coro(h.handle_orchestrate(get_command_parser().parse("/orchestrate")))
    out = buf.getvalue()

    assert not pop_calls, "非 TTY 不应弹窗"
    assert "2 种 Pattern" in out
    for circ in ("①", "③"):
        assert circ in out, f"非 TTY 打印列表缺 {circ}"
    # 已删除的 pattern 圈码不应再出现
    for circ in ("②", "④", "⑤", "⑥", "⑦", "⑧", "⑨", "⑩"):
        assert circ not in out, f"非 TTY 打印列表仍含已删除的 {circ}"
    assert "用法" in out
    # 不应触发编排执行
    assert not getattr(h, "_forced_pattern", "")


def test_orchestrate_tty_cancel_returns_without_running(monkeypatch):
    """TTY 任一步取消 (弹窗 None / 任务为空) → 打印 info 行并 return, 不跑编排。"""
    import cli.colors as colors
    import cli.handlers.chat_handler as ch
    from cli.command_parser import get_command_parser
    from cli.handlers.chat_handler import ChatHandler

    cli = mock.Mock()
    cli.chat_history = []
    h = ChatHandler(cli)

    monkeypatch.setattr(sys, "stdin", _TTY())
    monkeypatch.setattr(sys, "stdout", _TTY())

    async def fake_select_cancel(question, options, *, header="", allow_custom=False):
        # 2026-11-15 语义迁移: 同上, fake 必须收 allow_custom 参数
        assert allow_custom is False
        return None  # 用户按 ESC 取消

    monkeypatch.setattr(ch, "select_option", fake_select_cancel)

    ran = []

    async def fake_run_ad_hoc(task):
        ran.append(task)

    monkeypatch.setattr(h, "_run_ad_hoc", fake_run_ad_hoc)

    printed = []

    class _StubConsole:
        def print(self, *args, **kwargs):
            printed.append(args)

        def input(self, prompt=""):
            raise AssertionError("取消后不应再问任务描述")

    monkeypatch.setattr(colors, "_console", _StubConsole())

    _run_handler_coro(h.handle_orchestrate(get_command_parser().parse("/orchestrate")))

    assert not ran, "取消后不应执行编排"
    assert not getattr(h, "_forced_pattern", "")
    assert printed, "取消路径应打印 info 行"
