"""回归守卫: Shift+Tab 档位循环在「输入行有内容时」不再被挡 (2026-11-23 用户现场)

根因/理由: 用户反馈 "Shift+Tab 不能随时切换 —— 执行任务时切不了, 输入行有东西时
也切不了"。旧 `_tier_cycle_gate` (pt_app.py:946) 三重门槛: 无面板 + 无待答确认 +
**输入行必须为空** (`not self._input_buffer.text.strip()`)。第三条在用户刚输入
几个字想切模式时直接挡死, 体验断档。

修复: 放宽「输入行必须为空」这条 — 输入行有内容时也允许 Shift+Tab 切档位。
保留「无面板」「无待答确认」两条门槛 (吞键风险: 弹窗/确认里的 Tab/方向键
必须原样交给面板/确认处理, 不能被档位循环吃掉)。

契约:
  - Shift+Tab (`s-tab` / `tab`) 绑定仍挂 `Condition(self._tier_gate)`
  - `PTInputSession._tier_gate` 返回 True ⟺ 无面板 AND 无待答确认 (不再看输入行)
  - 输入行有文本时 s-tab 仍生效 (本守卫核心断言)
  - 面板打开 / 待答确认时 s-tab 不生效 (反面对照, 旧语义不变)
  - 档位真值表本身不动 (confirm_tier.cycle 0→1→2→0 行为不变)
"""
import asyncio
import pytest

from cli import confirm_tier
from cli.pt_app import PTInputSession


@pytest.fixture(autouse=True)
def _reset_tier():
    confirm_tier.set_tier(0)
    yield
    confirm_tier.set_tier(0)


def _make_session() -> PTInputSession:
    """最小化 PTInputSession: 不真起 Application, 只造对象设字段。"""
    s = PTInputSession.__new__(PTInputSession)
    class _Buf:
        def __init__(self, text=""):
            self.text = text
    s._input_buffer = _Buf("")
    s._show_command_panel = False
    s._show_model_panel = False
    s._show_fleet_view = False
    s._show_pick_panel = False
    s._show_custom_panel = False
    s._show_thinking_view = False
    s._rule_window = None
    s._ask_future = None
    return s


class TestTierCycleGateRelaxed:
    """Shift+Tab 档位循环在输入行有内容时不再被挡。"""

    def test_s_tab_allowed_when_input_nonempty(self):
        """输入行有文本 → s-tab 绑定 filter 仍 True (档位可切)。"""
        s = _make_session()
        s._input_buffer.text = "我要切换模式"
        assert s._tier_gate() is True, "输入行非空时档位循环仍应放行"

    def test_s_tab_blocked_when_panel_open(self):
        """面板开 → s-tab 绑定 filter 仍 False (吞键风险, 旧语义保留)。"""
        s = _make_session()
        s._show_command_panel = True
        assert s._tier_gate() is False, "面板开时 s-tab 必须交给面板处理"

    def test_s_tab_blocked_when_thinking_view_open(self):
        """thinking_view 开 → s-tab 仍 False (thinking view 也是面板)。"""
        s = _make_session()
        s._show_thinking_view = True
        assert s._tier_gate() is False

    def test_s_tab_blocked_when_ask_pending(self):
        """待答确认 → s-tab 绑定 filter 仍 False (吞键风险, 旧语义保留)。"""
        loop = asyncio.new_event_loop()
        fut = loop.create_future()
        s = _make_session()
        s._ask_future = fut
        assert s._tier_gate() is False, "待答确认时 s-tab 必须交给确认弹窗处理"

    def test_s_tab_allowed_when_all_idle_even_with_input(self):
        """无面板 + 无确认 + 输入行有字 → 全通 (核心放宽点)。"""
        s = _make_session()
        s._input_buffer.text = "  "
        assert s._tier_gate() is True

    def test_input_nonempty_tier_actually_cycles(self):
        """输入行有字 + 无面板 + 无确认 → 调 _cycle_tier 后档位真的变了。"""
        s = _make_session()
        s._input_buffer.text = "输入中"
        assert s._tier_gate() is True
        assert confirm_tier.get_tier() == 0
        confirm_tier.cycle()
        assert confirm_tier.get_tier() == 1, "Shift+Tab 在输入行有字时应真的切档"
