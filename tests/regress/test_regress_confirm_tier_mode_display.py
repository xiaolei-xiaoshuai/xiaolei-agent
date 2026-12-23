"""回归守卫 — Shift+Tab 循环切档位 (规划/调试/自动) 不刷日志 + 干净底栏 (2026-11-11 / 2026-11-22 迁移)

用户现场原话 (2026-11-11): 「感觉还是有点太难看了, 这个玩意。我想能不能用一个更好的方法,
就是直接切换到下面这个位置。然后不显示的那种, 就是不显示到上面。」
截图: 连按 Shift+Tab 切档, 日志区 (上方) 堆成一坨
`⚡ 确认档位 → T0/T1/T2 … (本会话有效 · 危险地板仍弹 · /confirm 可手切)` 红字块。

修法 (2026-11-22 最终口径):
  - PTInputSession._cycle_tier: 跑 confirm_tier.cycle() + poke_chrome(),
    对日志区**零写入**; 循环 T0 规划模式 → T1 调试模式 → T2 自动模式 → T0
  - confirm_tier.tier_label() 改名: T0=规划模式 (原计划模式, 即 /plan 效果) /
    T1=调试模式 (原构建模式) / T2=自动模式 (不变)
  - 底栏 `_mode()` 直接返回 confirm_tier 档位名, 不再 "think" 前缀混排;
    思考状态由独立 thinking_status (`思考: ON`) 段承载
  - `/confirm` 手切的 TUI 分支同样 poke_chrome(), 不再 note() 打日志区
  - `/plan` 保留为独立命令, plan_mode on → 底栏 `_mode()` 返回 "规划模式"

真值表 / 危险地板 / 启动参数 (--confirm-tier, strict/lite/auto) 语义**一字不动**
(仍由 test_regress_confirm_tier_state.py 打表守卫)。

断言面:
  1. 连切 3 次: 档位 0→1→2→0 (规划→调试→自动→规划), 日志缓冲干净
  2. 切档后 chrome 快照 mode 段**立即**变 (poke 生效, 不等 0.5s tick)
  3. 三档全渲染, 段内只有当前档位名
  4. handle_confirm 的 TUI 分支: note 零调用 + poke_chrome 一调用
  5. poke_chrome 容错: 无采集器 no-op / 采集器炸了不抛
  6. _cycle_tier 源码含 confirm_tier.cycle() 不含 note( 调用
"""

import inspect
import textwrap

import pytest

# ── 共用 fake ───────────────────────────────────────────────────────────────

class _FakeCli:
    def __init__(self):
        class _Parser:
            COMMAND_MAP = {"/help": None}
            COMMAND_HELP = {"/help": "show help"}
            think_mode = True
            plan_mode = False

            def toggle_plan(self) -> bool:
                self.plan_mode = not self.plan_mode
                return self.plan_mode

        self.command_parser = _Parser()
        self.session_id = "abcdef123456"
        self.chat_mode = False
        self.debug_mode = False
        self.current_mcp_server = None


class _FakeEvent:
    def __init__(self):
        self.invalidates = 0
        self.app = self

    def invalidate(self):
        self.invalidates += 1


def _collector_for(cli=None):
    """ChromeCollector + 慢数据源打桩 (只验「活动段进快照」, 不跑 git 子进程)。"""
    from cli.tui_chrome import ChromeCollector

    c = ChromeCollector(cli or _FakeCli())
    c._git = lambda: ("main", "")
    c._title_file = lambda: ""
    c._model = lambda: "agnes-3.0-flash"
    c._ctx = lambda: "0"
    return c


@pytest.fixture(autouse=True)
def _reset_tier():
    from cli import confirm_tier
    confirm_tier.set_tier(0)
    yield
    confirm_tier.set_tier(0)


# ── 1. 切档不碰日志区 ────────────────────────────────────────────────────────

def test_cycle_tier_does_not_touch_log():
    """连切 3 次: 档位 0→1→2→0 (规划→调试→自动→规划), 日志缓冲必须干净。"""
    from cli.pt_app import PTInputSession
    from cli import confirm_tier
    from cli.tui_bridge import LogBuffer

    s = PTInputSession(_FakeCli(), persistent=True)
    s._log_buffer = LogBuffer()
    for _ in range(3):
        s._cycle_tier(_FakeEvent())
    assert confirm_tier.get_tier() == 0, "0→1→2→0 循环必须走完一圈"
    text = s._log_buffer.text()
    for banned in ("确认档位", "规划模式", "调试模式", "自动模式"):
        assert banned not in text, f"切档位不许再往日志区写 {banned!r}: {text!r}"


def test_cycle_tier_invalidate_still_called():
    """显示面没丢: 键位事件路径照旧请求 invalidate (app 下一帧重画)。"""
    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)
    ev = _FakeEvent()
    s._cycle_tier(ev)
    assert ev.invalidates == 1
    s._cycle_tier(None)  # 无事件 (测试直调) 不许炸
    assert ev.invalidates == 1, "None 事件只做状态机 + poke, 不 invalidate"


# ── 2. poke 底栏: 切档后立即反映 (不等 0.5s tick) ─────────────────────────

def test_cycle_tier_pokes_chrome_snapshot():
    from cli.pt_app import PTInputSession
    from cli import confirm_tier

    fake_cli = _FakeCli()
    s = PTInputSession(fake_cli, persistent=True)
    s._chrome = _collector_for(fake_cli)
    # 默认态: T0 规划模式
    s._cycle_tier(None)
    assert confirm_tier.get_tier() == 1
    assert s._chrome.snapshot().mode == "调试模式"
    s._cycle_tier(None)
    assert confirm_tier.get_tier() == 2
    assert s._chrome.snapshot().mode == "自动模式"
    s._cycle_tier(None)
    assert confirm_tier.get_tier() == 0
    assert s._chrome.snapshot().mode == "规划模式"


def test_status_lines_render_all_three_modes():
    """三档全渲染, 段内只显当前档位名。"""
    from cli import confirm_tier, tui_chrome

    for tier, name, others in (
        (0, "规划模式", ("调试模式", "自动模式")),
        (1, "调试模式", ("规划模式", "自动模式")),
        (2, "自动模式", ("规划模式", "调试模式")),
    ):
        confirm_tier.set_tier(tier)
        assert confirm_tier.tier_label() == name
        lines = tui_chrome.status_lines(
            160, tui_chrome.ChromeInfo(mode="默认",
                                       confirm_tier=confirm_tier.tier_label()))
        flat = " ".join(t for ln in lines for _, t in ln)
        assert name in flat, f"T{tier} 段必须显示 {name!r}"
        for o in others:
            assert o not in flat, f"段内只许当前档, 不许混 {o!r}"
        confirm_tier.set_tier(0)


def test_mode_returns_tier_label_not_think():
    """_mode() 主模式标签 = confirm_tier 档位名, 不显示 "think" 前缀混排。"""
    from cli.tui_chrome import ChromeCollector
    from cli import confirm_tier

    fake_cli = _FakeCli()
    c = ChromeCollector(fake_cli)
    for tier, expected in (
        (0, "规划模式"),
        (1, "调试模式"),
        (2, "自动模式"),
    ):
        confirm_tier.set_tier(tier)
        c._info = None
        assert c._mode() == expected, f"T{tier} 档位名应作为主模式显示"
        confirm_tier.set_tier(0)
    # /plan 开 → 规划模式 优先级最高
    fake_cli.command_parser.plan_mode = True
    c._info = None
    assert c._mode() == "规划模式"
    fake_cli.command_parser.plan_mode = False


# ── 3. /confirm 手切的 TUI 分支: poke 代替 note ─────────────────────────────

def test_confirm_handler_tui_pokes_not_notes(monkeypatch):
    from cli import tui_bridge
    from cli.handlers.session_handler import SessionHandler
    from cli.command_parser import ParsedCommand

    calls = {"note": 0, "poke": 0}

    class _FakeSess:
        def note(self, text):
            calls["note"] += 1

        def poke_chrome(self):
            calls["poke"] += 1

    sess = _FakeSess()
    monkeypatch.setattr(tui_bridge, "active_session", lambda: sess)
    pc = ParsedCommand()
    pc.action = "1"
    with _quiet_stdout():
        SessionHandler(_FakeCli()).handle_confirm(pc)
    from cli import confirm_tier
    assert confirm_tier.get_tier() == 1
    assert calls["note"] == 0, "TUI 分支不许再 note() 打日志区"
    assert calls["poke"] == 1, "必须 poke 采集器立即刷底栏"


def test_confirm_handler_view_tier_table_uses_mode_names():
    """无参 /confirm 的档位说明表已改新模式式命名 (规划/调试/自动)。"""
    from cli.handlers.session_handler import SessionHandler
    import io
    import contextlib

    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        SessionHandler(_FakeCli()).handle_confirm(None)
    out = captured.getvalue()
    for line_kw in ("规划模式 (T0)", "调试模式 (T1)", "自动模式 (T2)",
                    "Shift+Tab 循环切档位"):
        assert line_kw in out, f"/confirm 说明表必须含 {line_kw!r}"


# ── 4. 静态兜底: 切档路径源码不含日志写入 ───────────────────────────────────

def test_cycle_tier_source_has_no_log_write():
    """AST 级检查: _cycle_tier 方法体里没有任何 `note(...)` 属性调用。"""
    import ast as _ast
    from cli.pt_app import PTInputSession
    src = textwrap.dedent(inspect.getsource(PTInputSession._cycle_tier))
    tree = _ast.parse(src)
    note_calls = [n for n in _ast.walk(tree)
                  if isinstance(n, _ast.Call)
                  and isinstance(n.func, _ast.Attribute)
                  and n.func.attr == "note"]
    assert not note_calls, "切档位对日志区必须零写入"
    assert "confirm_tier.cycle()" in src, "状态机调用不许丢"
    assert "poke_chrome()" in src, "底栏 poke 不许丢"


def _quiet_stdout():
    """print_success/print_info 走 rich 控制台 — 测试里吞掉, 别刷测试输出。"""
    import contextlib
    import io
    return contextlib.redirect_stdout(io.StringIO())
