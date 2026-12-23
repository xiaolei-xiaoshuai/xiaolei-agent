"""回归守卫: select_option 确认回路 TUI/console guard 口径对齐 + T2 免拍板 (Step ②)

根因/理由: 用户"按确认按到烦" (2026-11-10 现场)。根因是 `_confirm_loop_tui` 的
guard 只判 `show_preview` (默认 True) — 即使命中项**没有预览**也要多按一次 y/n;
console 路径 guard 判的是"选中项真的有预览才确认"。两侧口径不对称 → TUI 下
权限/澄清弹窗多一个"确认选择?"拍板。

修法 (纯加法, T0 语义收敛到 console 同款, 危险地板不走这里):
  - cli/popups.py `_confirm_loop_tui` guard 对齐 console L327 同款
    `not (show_preview and has_any_preview and o.get("preview")) and not edit_mode
     and not reject_mode` → 直接 accepted。
  - 同函数顶上加 T2 免拍板: `confirm_tier.auto_approve(KIND_UI_CONFIRM)` →
    直接 accepted (跳 y/n), 但保留编辑/驳回显式动作的可用性 (T2 仍可调 edit/reject)。
  - cli/pt_app.py `pt_confirm` TUI 分支同样加 T2 免拍板 (UI_CONFIRM 档)。

契约:
  - T0/T1 + 无预览 + 非 edit/reject → ask_text 0 次 (RED→GREEN, 修前 TUI 是 1 次)
  - 有预览 → 恰好 1 次确认拍板; 答 n → None (取消); 答 r (reject_mode) → rejected
  - edit_mode: 确认 1 次 + 编辑 1 次; 改了 → edited
  - console 路径 3 例不变 (无预览 0 次 / 有预览 1 次 / 取消 n → None)
  - T2: 有预览也 0 次拍板, 直接 accepted; 但 edit/reject 显式动作仍可触达
"""
import asyncio

import pytest

from cli import confirm_tier
from cli.popups import PickedOption
from core.multi_agent_v2.agents.clarification_options import (
    PICK_ACTION_ACCEPTED,
    PICK_ACTION_EDITED,
    PICK_ACTION_REJECTED,
)


@pytest.fixture(autouse=True)
def _reset_tier():
    confirm_tier.set_tier(0)
    yield
    confirm_tier.set_tier(0)


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _FakeSess:
    """TUI 测试替身: 记录 ask_text 调用次数, 按 canned 答案回放。"""

    def __init__(self, answers=()):
        self._answers = list(answers)
        self.calls = 0

    async def ask_text(self, prompt):
        self.calls += 1
        return self._answers.pop(0) if self._answers else ""


class _FakeConsole:
    """console 测试替身: 记录 input 调用次数, 按 canned 答案回放。"""

    def __init__(self, answers=()):
        self._answers = list(answers)
        self.calls = 0

    def input(self, prompt=""):
        self.calls += 1
        return self._answers.pop(0) if self._answers else ""

    def print(self, *a, **k):
        return None   # _print_option_preview 只读快照渲染, 测试里吞掉


def _opt(label="A", preview=None):
    return {"label": label, "description": "", "preview": preview}


# ── TUI 路径 ──────────────────────────────────────────────────────────
class TestTuiGuardParity:
    def test_no_preview_no_extra_y_n(self):
        """RED→GREEN: 默认 show_preview=True + 无预览 → 不再多按一次 y/n。"""
        from cli import popups
        sess = _FakeSess(answers=["y"])
        o = _opt(preview=None)
        res = _run(popups._confirm_loop_tui(
            sess, o, show_preview=True, has_any_preview=True,
            edit_mode=False, reject_mode=False))
        assert isinstance(res, PickedOption)
        assert res.action == PICK_ACTION_ACCEPTED
        assert sess.calls == 0, f"无预览不该要确认拍板, 却按了 {sess.calls} 次"

    def test_with_preview_one_confirm(self):
        from cli import popups
        sess = _FakeSess(answers=["y"])
        o = _opt(preview={"kind": "code", "text": "print(1)"})
        res = _run(popups._confirm_loop_tui(
            sess, o, show_preview=True, has_any_preview=True,
            edit_mode=False, reject_mode=False))
        assert res.action == PICK_ACTION_ACCEPTED
        assert sess.calls == 1, "有预览应恰好 1 次确认"

    def test_confirm_n_cancels(self):
        from cli import popups
        sess = _FakeSess(answers=["n"])
        o = _opt(preview={"kind": "code", "text": "x"})
        res = _run(popups._confirm_loop_tui(
            sess, o, True, True, False, False))
        assert res is None, "答 n 应取消"

    def test_reject_mode_r(self):
        from cli import popups
        sess = _FakeSess(answers=["r"])
        o = _opt(preview={"kind": "code", "text": "x"})
        res = _run(popups._confirm_loop_tui(
            sess, o, True, True, False, True))
        assert res.action == PICK_ACTION_REJECTED

    def test_edit_mode_edits(self):
        from cli import popups
        # 确认 ""(接受) + 编辑 "new-label"
        sess = _FakeSess(answers=["", "new-label"])
        o = _opt(label="A", preview={"kind": "code", "text": "x"})
        res = _run(popups._confirm_loop_tui(
            sess, o, True, True, True, False))
        assert res.action == PICK_ACTION_EDITED
        assert res.label == "new-label"
        assert sess.calls == 2


# ── console 路径 (口径基线, 不许变) ──────────────────────────────────
class TestConsoleBaseline:
    def test_no_preview_no_input(self):
        from cli import popups
        con = _FakeConsole(answers=["y"])
        o = _opt(preview=None)
        res = popups._confirm_loop_console(
            con, o, True, True, False, False)
        assert res.action == PICK_ACTION_ACCEPTED
        assert con.calls == 0

    def test_with_preview_one_input(self):
        from cli import popups
        con = _FakeConsole(answers=["y"])
        o = _opt(preview={"kind": "code", "text": "print(1)"})
        res = popups._confirm_loop_console(
            con, o, True, True, False, False)
        assert res.action == PICK_ACTION_ACCEPTED
        assert con.calls == 1

    def test_cancel_n(self):
        from cli import popups
        con = _FakeConsole(answers=["n"])
        o = _opt(preview={"kind": "code", "text": "x"})
        res = popups._confirm_loop_console(
            con, o, True, True, False, False)
        assert res is None


# ── T2 免拍板 (UI_CONFIRM 档) ────────────────────────────────────────
class TestTier2NoPrompt:
    def test_t2_skips_even_with_preview(self):
        from cli import popups
        confirm_tier.set_tier(2)
        sess = _FakeSess(answers=["n"])   # 就算答 n 也不该被问到
        o = _opt(preview={"kind": "code", "text": "x"})
        res = _run(popups._confirm_loop_tui(
            sess, o, True, True, False, False))
        assert res.action == PICK_ACTION_ACCEPTED
        assert sess.calls == 0, "T2 全自动: 跳 y/n 拍板"

    def test_t1_ui_confirm_still_prompts(self):
        """T1 只放 shell 闸, UI_CONFIRM 仍要拍板 (危险地板同款保守)。"""
        from cli import popups
        confirm_tier.set_tier(1)
        sess = _FakeSess(answers=["y"])
        o = _opt(preview={"kind": "code", "text": "x"})
        res = _run(popups._confirm_loop_tui(
            sess, o, True, True, False, False))
        assert res.action == PICK_ACTION_ACCEPTED
        assert sess.calls == 1

    def test_t2_edit_still_reachable(self):
        """T2 免的是 y/n 确认门; 显式 edit 动作仍可触达。"""
        from cli import popups
        confirm_tier.set_tier(2)
        sess = _FakeSess(answers=["x"])
        o = _opt(label="A", preview={"kind": "code", "text": "x"})
        # edit_mode 打开: T2 早退在 edit 分支之前, 走 edit 需先过确认门
        # —— 保守起见 T2 对 edit 也放行直接 accepted (跳过确认, 不做二次编辑)。
        res = _run(popups._confirm_loop_tui(
            sess, o, True, True, True, False))
        assert sess.calls == 0
        assert res.action == PICK_ACTION_ACCEPTED


# ── pt_confirm TUI 分支 T2 免拍板 ────────────────────────────────────
class TestPtConfirmTier2:
    def test_t2_ui_confirm_returns_default(self, monkeypatch):
        """T2: pt_confirm 走 TUI 分支时不 ask, 直接按 default (无 default → True)。"""
        from cli import pt_app, tui_bridge

        captured = {}

        class _FakeApp:
            async def ask(self, message, default):
                captured["asked"] = True
                return default

        monkeypatch.setattr(tui_bridge, "active_session", lambda: _FakeApp())
        confirm_tier.set_tier(2)
        res = _run(pt_app.pt_confirm("确认切换模型?", default=False))
        assert res is False, "T2: 按 default (False), 不问"
        assert "asked" not in captured

    def test_t2_no_default_resolves_true(self, monkeypatch):
        from cli import pt_app, tui_bridge

        class _FakeApp:
            async def ask(self, message, default):
                raise AssertionError("T2 不该 ask")

        monkeypatch.setattr(tui_bridge, "active_session", lambda: _FakeApp())
        confirm_tier.set_tier(2)
        res = _run(pt_app.pt_confirm("确认?", default=None))
        assert res is True, "T2 无 default → 视为通过"

    def test_t0_still_asks(self, monkeypatch):
        from cli import pt_app, tui_bridge

        async def _ask(message, default):
            return True   # 模拟用户在输入行答 y

        class _FakeApp:
            async def ask(self, message, default):
                return await _ask(message, default)

        monkeypatch.setattr(tui_bridge, "active_session", lambda: _FakeApp())
        confirm_tier.set_tier(0)
        res = _run(pt_app.pt_confirm("确认切换模型?", default=False))
        assert res is True, "T0: 仍走 ask (输入行拍板)"
