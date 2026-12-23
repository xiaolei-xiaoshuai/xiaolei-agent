"""StreamView 活动线不被日志撕行 — 通用落定回归守卫 (2026-10-28)。

真机根因 (2026-10-28 20:03 `python cli.py /task …`):
    ⠋ ● general read_file · 101s2026-10-28 20:05:11,645 | WARNING | LLM 慢调用 …
                        ^^^^^ 活动线 (\r 原地刷新, 无 \n) 被日志直接接在尾巴上

那条 `MCP filesystem 'filesystem' 只放行 ['/tmp'] …` WARNING 是**有用安全提示**
(不该像 429 那样折叠进 △), 但它不在 `_INFRA_KEYS` 里, 经 console handler 直接
打到 stdout, 撞在正挂着的活动线上 → 撕成一行。同一条复制路径也存在于
`SimpleLogger._write` (走 print, 不经过 logging.root)。

修法 (用户拍板"通用落定"): 任何写屏日志前置动作 = 先 `settle_for_print()` 把活动线
落定成历史行 (未挂 park 时 no-op, 幂等), 日志内容照常显示。不改折叠口径、不改
日志文案、不动 `_INFRA_KEYS`。

守卫面:
  1. `settle_for_print()`: park 中 → 落定成带 \n 的历史行; 反复调只落一次。
  2. 未 park / 无活跃视图 → no-op, 零输出, 不抛。
  3. console handler 路径 (`_ConsoleSettleFilter`) → 日志必新起一行。
  4. `SimpleLogger._write` 路径 → 先落定再 print。
  5. MCP 白名单 WARNING **不被折叠** (安全提示不能吞)。
  6. 落定过程炸了也不许影响日志本身 (旁路红线)。
"""
import asyncio
import io
import logging
import time

import pytest

from core.multi_agent_v2.agents.subagent.events import AgentEvent, EventKind

MCP_WARN = (
    "MCP filesystem 'filesystem' 只放行 ['/tmp'], 当前工作区 "
    "/Volumes/应用及项目扩展/小雷版agent 不在其中 → 它的路径类工具会返回 "
    "Access denied。内置 read_file / execute_shell / search_files 不受这个限制"
)


class FakeBus:
    """最小 bus 面 — 只供 StreamView 注入。"""

    def __init__(self):
        self.subs = []

    def subscribe(self, cb):
        self.subs.append(cb)

    def unsubscribe(self, cb):  # noqa: ARG002
        pass

    def agents(self, running_only=False):  # noqa: ARG002
        return []


def _ev(kind, sid, label="", task="", **data):
    return AgentEvent(kind=EventKind(kind), agent_sid=sid, agent_label=label,
                      agent_task=task, ts=time.time(), data=data)


def _mk_view():
    from cli.stream_view import StreamView

    buf = io.StringIO()
    return StreamView(out=buf, bus=FakeBus(), now=lambda: 1700000000.0), buf


def _park(view):
    """把视图推进"前台窗口 + 活动线正挂着" (走真事件路径, 不直接改内部字段)。"""
    view._spinner_busy = lambda: False          # 测试注入: spinner 不忙
    view._on_bus_event(_ev("tool_start", "main"))
    view._on_bus_event(_ev("state", "sid1", "general",
                           "总结 stream_view.py", state="running"))
    view._on_bus_event(_ev("tool_start", "sid1", "general", "总结 stream_view.py",
                           tool="read_file", intent="读 stream_view.py"))
    assert view._parked, "前置: 前台窗口内子代理 tool_start 应 park 活动线"


# ── 1. settle_for_print 语义 ──────────────────────────────────────

def test_settle_for_print_turns_live_line_into_history_line():
    async def run():
        view, buf = _mk_view()
        async with view as v:
            _park(v)
            before = buf.getvalue()
            assert not before.endswith("\n"), "活动线本来就是无换行的 \\r 行"
            v.settle_for_print()
            out = buf.getvalue()
            assert out.endswith("\x1b[K\n")
            assert "读 stream_view.py" in out[len(before):]
            assert v._parked is False
    asyncio.run(run())


def test_settle_for_print_is_noop_when_not_parked():
    async def run():
        view, buf = _mk_view()
        async with view as v:
            v.settle_for_print()          # 从未 park
            assert buf.getvalue() == ""
            v.settle_for_print()
            assert buf.getvalue() == ""
    asyncio.run(run())


def test_settle_for_print_is_idempotent():
    async def run():
        view, buf = _mk_view()
        async with view as v:
            _park(v)
            v.settle_for_print()
            n = buf.getvalue().count("\x1b[K\n")
            v.settle_for_print()
            v.settle_for_print()
            assert n == 1
            assert buf.getvalue().count("\x1b[K\n") == 1
    asyncio.run(run())


def test_tick_restores_live_line_after_external_settle():
    """外部落定后, tick 必须把活动线放回底部 (否则 100s 无事件时像卡死)。"""
    async def run():
        view, buf = _mk_view()
        async with view as v:
            _park(v)
            v.settle_for_print()
            assert v._parked is False
            await asyncio.sleep(1.15)
            assert v._parked is True, "tick 未把活动线放回"
            assert not buf.getvalue().endswith("\n"), "活动线仍是 \\r 行"
    asyncio.run(run())


# ── 2. console handler 通道 (真渲染器 + 真 logging) ────────────────

def test_console_handler_settles_live_line_before_warning(monkeypatch):
    """真机那句 WARNING 打进来时, 活动线必须先落定 —— 断言日志前一字符是 \\n。"""
    import cli.logging_system as ls
    from cli import stream_view as sv

    async def run():
        view, buf = _mk_view()
        async with view as v:
            _park(v)
            monkeypatch.setattr(sv, "_ACTIVE_VIEW", v)
            handler = logging.StreamHandler(buf)
            handler.setLevel(logging.WARNING)
            handler.setFormatter(logging.Formatter("%(levelname)s | %(message)s"))
            handler.addFilter(ls._ConsoleSettleFilter())
            log = logging.getLogger("regress.torn.line")
            old_handlers, old_prop = log.handlers[:], log.propagate
            try:
                log.handlers = [handler]
                log.setLevel(logging.WARNING)
                log.propagate = False
                log.warning(MCP_WARN)
            finally:
                log.handlers, log.propagate = old_handlers, old_prop
            out = buf.getvalue()
            idx = out.index("WARNING |")          # 日志行起点 (formatter 前缀)
            assert out[idx - 1] == "\n", "日志不许接在活动线尾巴上"
            prev_line = out[:idx].splitlines()[-1]
            assert "读 stream_view.py" in prev_line, "紧邻日志的上一行应是落定的活动线"
            assert out.count("\x1b[K\n") == 1, "整批只落定一次"
    asyncio.run(run())


def test_negative_control_without_filter_line_is_torn():
    """负向对照 (证明上面那条断言不是空转): 不挂落定 filter → 日志直接粘在活动线尾巴上。

    真机原文长这样: `⠋ ● general read_file · 101s2026-10-28 20:05:11,645 | WARNING | …`
    """
    async def run():
        view, buf = _mk_view()
        async with view as v:
            _park(v)
            handler = logging.StreamHandler(buf)
            handler.setLevel(logging.WARNING)
            handler.setFormatter(logging.Formatter("%(levelname)s | %(message)s"))
            log = logging.getLogger("regress.torn.control")
            old_handlers, old_prop = log.handlers[:], log.propagate
            try:
                log.handlers = [handler]
                log.setLevel(logging.WARNING)
                log.propagate = False
                log.warning(MCP_WARN)
            finally:
                log.handlers, log.propagate = old_handlers, old_prop
            out = buf.getvalue()
            idx = out.index("WARNING |")
            assert out[idx - 1] != "\n", "负向对照: 没落定就该撕行"
    asyncio.run(run())


def test_init_logger_installs_settle_filter_on_console_handler():
    """生产接线守卫: `init_logger` 的 console handler 必须挂落定 filter。

    否则上面那条 E2E 只是"filter 能用", 而真机根本没装上 —— 正是这次的核心
    修复点 (console_handler.addFilter(_ConsoleSettleFilter()))。
    """
    import cli.logging_system as ls

    saved = logging.root.handlers[:]
    logger = ls.get_logger()
    saved_console = getattr(logger, "_log_to_console", True)
    try:
        ls.init_logger(log_to_console=True)
        console = [h for h in logging.root.handlers
                   if type(h) is logging.StreamHandler]
        assert console, "console handler 应已安装"
        assert any(isinstance(f, ls._ConsoleSettleFilter)
                   for h in console for f in h.filters), "落定 filter 未接上"
    finally:
        for h in logging.root.handlers[:]:
            logging.root.removeHandler(h)
        for h in saved:
            logging.root.addHandler(h)
        logger.set_log_to_console(saved_console)


def test_mcp_whitelist_warning_is_not_folded_into_infra(monkeypatch):
    """安全提示不许被 △ 折叠吞掉: `_InfraNoiseFilter` 放行, 落定 filter 也放行。"""
    import cli.logging_system as ls
    from cli import stream_view as sv

    settled = []

    class _V:
        def settle_for_print(self):
            settled.append(1)

        def note_infra(self, msg):  # noqa: ARG002
            raise AssertionError("MCP 白名单 WARNING 是有用提示, 不该进 △ 折叠")

    monkeypatch.setattr(sv, "active_stream_view", lambda: _V())
    rec = logging.LogRecord("t", logging.WARNING, __file__, 1, MCP_WARN, None, None)
    assert ls._InfraNoiseFilter().filter(rec) is True, "不许折叠安全提示"
    assert ls._ConsoleSettleFilter().filter(rec) is True, "放行但先落定"
    assert settled == [1]


# ── 3. SimpleLogger 通道 (print, 不经 logging.root) ──────────────

def test_simplelogger_warning_settles_before_print(monkeypatch, capsys):
    import cli.logging_system as ls
    from cli import stream_view as sv

    settled = []

    class _V:
        def settle_for_print(self):
            settled.append(1)

        def note_infra(self, msg):  # noqa: ARG002
            raise AssertionError("非基建 WARNING 不该折叠")

    monkeypatch.setattr(sv, "active_stream_view", lambda: _V())
    logger = ls.get_logger()
    logger.set_log_to_console(True)
    logger.set_level(ls.LogLevel.INFO)
    logger.warning("子代理执行失败，降级到 WorkAgent")
    assert settled == [1], "print 前必须落定活动线"
    assert "WorkAgent" in capsys.readouterr().out, "日志本身照常显示"


# ── 4. 无视图 / 炸了 ────────────────────────────────────────────

def test_no_active_view_keeps_old_behavior(monkeypatch, capsys):
    import cli.logging_system as ls
    from cli import stream_view as sv

    monkeypatch.setattr(sv, "active_stream_view", lambda: None)
    assert ls._settle_active_line() is None
    logger = ls.get_logger()
    logger.set_log_to_console(True)
    logger.set_level(ls.LogLevel.INFO)
    logger.warning("无关告警")
    assert "无关告警" in capsys.readouterr().out


def test_settle_failure_never_breaks_logging(monkeypatch, capsys):
    import cli.logging_system as ls
    from cli import stream_view as sv

    class _Boom:
        def settle_for_print(self):
            raise RuntimeError("boom")

        def note_infra(self, msg):  # noqa: ARG002
            return None

    monkeypatch.setattr(sv, "active_stream_view", lambda: _Boom())
    logger = ls.get_logger()
    logger.set_log_to_console(True)
    logger.set_level(ls.LogLevel.INFO)
    logger.warning("落定炸了也要照常显示")
    assert "照常显示" in capsys.readouterr().out
