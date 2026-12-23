"""回归守卫 — 确认弹窗面板化 (Step ③, 2026-11-11)。

用户拍板 (2026-11-10 现场): Y/N 确认"按烦了" → 全部 Y/N 拍板改成选择面板:
  - pt_app.ask() 从"输入行 y/n 文本回路"换成「是/否」两项选择面板
    (键位复用面板既有 ↑/↓/j/k/ENTER/ESC; ESC/app 关闭 = 取消 → None;
     default 用初始光标表达: default=False → 光标起在「否」)。
  - popups._confirm_loop_tui 的文本确认回路换同款面板: items 按
    reject_mode/edit_mode 动态加「⌫ 驳回」「✎ 编辑 label」; 选中「编辑」
    才接 ask_text (文本输入仍走输入行)。
  - 新增 pt_app.pick_async: 事件循环线程原生的通用选择器
    (pick_blocking 是 worker 线程版走 call_soon_threadsafe, 二者孪生)。
  - 假会话口径: 有 pick_async 走面板; 只有 ask_text → 老文本回路保留;
    两者都没有 → 直接 accepted (P0-3 前语义)。
  - 语义变更 (commit 注明): 旧文本回路里 ESC/空输入 = 误按"accepted",
    面板口径 ESC/取消 = None (取消), 只有显式选「✓ 是」才 accepted。

契约 (真值表):
  - ask(): 「是」→ True, 「否」→ False, ESC/app 关闭 → None
  - 确认回路: 「✓ 是」→ accepted, 「✗ 否」/ESC → None,
    「⌫ 驳回」→ rejected, 「✎ 编辑」+ 输入 → edited / 空输入 → accepted
  - T2: 面板都不开, 直接 accepted (危险地板不走这里, 见 Step ① 守卫)
  - 真 app 键位驱动 (default 光标 / ↑↓ / ESC) 在
    test_regress_tui_fixed_input.py 的 test_ask_panel_* 用例里守
"""
import asyncio

import pytest

from cli import confirm_tier
from cli.popups import PickedOption, _confirm_loop_tui, select_option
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


class _FakeCli:
    class _Parser:
        COMMAND_MAP = {"/help": None, "/model": None}
        COMMAND_HELP = {"/help": "show help", "/model": "switch model"}

    command_parser = _Parser()
    session_id = "abcdef123456"
    chat_mode = False
    debug_mode = False
    current_mcp_server = None


class _PanelSess:
    """带面板能力的假会话: pick_blocking (worker 线程版, 内联桩) +
    pick_async (循环版, 记录调用按 canned 值回放) + ask_text (文本桩)。"""

    def __init__(self, pick_result=0, confirm_results=(), text_answers=()):
        self.pick_result = pick_result
        self.confirm_results = list(confirm_results)
        self.text_answers = list(text_answers)
        self.confirm_calls = []
        self.ask_text_calls = []

    def on_loop_thread(self):
        return False   # maybe_offload 判定 → 同步调用内联执行, 不走线程

    def pick_blocking(self, title, items, selected=0, cancel_value=-1, **kw):
        return self.pick_result

    async def pick_async(self, title, items, selected=0, cancel_value=-1,
                         descriptions=None, **kw):
        # 2026-11-12: 方块布局起确认回路也传 descriptions= (老 fake 补 kwarg,
        # 语义不变; select_option 对没有此参的老会话有 TypeError 回落)
        self.confirm_calls.append((title, list(items), selected, descriptions))
        if self.confirm_results:
            return self.confirm_results.pop(0)
        return cancel_value

    async def ask_text(self, prompt=""):
        self.ask_text_calls.append(prompt)
        return self.text_answers.pop(0) if self.text_answers else ""


class _TextOnlySess:
    """只有 ask_text 的假会话 (pick_async 之前的旧桩形态) → 走老文本回路。"""

    def __init__(self, answers=()):
        self._answers = list(answers)
        self.calls = 0

    async def ask_text(self, prompt=""):
        self.calls += 1
        return self._answers.pop(0) if self._answers else ""


def _o(label="A", preview=None):
    return {"label": label, "description": "", "preview": preview}


# ── 1. pick_async (事件循环线程原生选择器) ─────────────────────────────
def test_pick_async_returns_selected_value(monkeypatch):
    from cli.pt_app import PTInputSession
    s = PTInputSession(_FakeCli(), persistent=True)
    seen = {}

    def _open(title, items, selected, fut, *a, **k):
        seen["args"] = (title, list(items), selected)
        fut.set_result(1)

    monkeypatch.setattr(s, "_open_pick", _open)
    assert _run(s.pick_async("确认?", ["是", "否"], selected=1)) == 1
    assert seen["args"] == ("确认?", ["是", "否"], 1)


def test_pick_async_open_failure_returns_cancel_value(monkeypatch):
    from cli.pt_app import PTInputSession
    s = PTInputSession(_FakeCli(), persistent=True)

    def _open(title, items, selected, fut, *a, **k):
        fut.set_exception(RuntimeError("面板挂了"))

    monkeypatch.setattr(s, "_open_pick", _open)
    assert _run(s.pick_async("t", ["a"], cancel_value=-7)) == -7


def test_pick_async_closed_app_returns_cancel_value(monkeypatch):
    """app 关闭后 fut 永远不 resolve — 有界轮询必须立刻退 cancel_value, 不焊死。"""
    from cli.pt_app import PTInputSession
    s = PTInputSession(_FakeCli(), persistent=True)
    s._closed = True
    monkeypatch.setattr(s, "_open_pick", lambda *a, **k: None)
    assert _run(s.pick_async("t", ["a"])) == -1


# ── 2. ask() 契约 (真 app: 键位驱动在 test_regress_tui_fixed_input) ────
def test_ask_app_closed_resolves_none():
    """app 中途关闭 → pick_async 有界轮询退 cancel → ask() 返回 None。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from cli.pt_app import PTInputSession

    s = PTInputSession(_FakeCli(), persistent=True)

    async def _runit():
        with create_pipe_input() as inp:
            s._app.input = inp
            s._app.output = DummyOutput()
            task = asyncio.create_task(s.run_persistent())
            await asyncio.sleep(0.05)
            answer_task = asyncio.create_task(s.ask("确认?", default=True))
            await asyncio.sleep(0.05)
            s.close()
            try:
                return await asyncio.wait_for(answer_task, 3)
            finally:
                task.cancel()
                try:
                    await task
                except BaseException:
                    pass

    assert asyncio.run(_runit()) is None


# ── 3. 确认回路面板: items 构成 × 选中项 → PickedOption ────────────────
def _panel(sess, o, **kw):
    defaults = dict(show_preview=True, has_any_preview=True,
                    edit_mode=False, reject_mode=False)
    defaults.update(kw)
    return _run(_confirm_loop_tui(sess, o, **defaults))


def test_confirm_panel_yes_accepts():
    sess = _PanelSess(confirm_results=[0])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}))
    assert res.action == PICK_ACTION_ACCEPTED
    assert res.label == "A"
    title, items, _sel, _descs = sess.confirm_calls[0]
    assert title == "确认「A」?"
    assert items == ["✓ 是 · 确认选择", "✗ 否 · 取消"], "基础两态"
    assert _descs == ["确认这项, 回给调用方", "取消 → 回 None"], "方块布局描述随行"


def test_confirm_panel_no_cancels():
    sess = _PanelSess(confirm_results=[1])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}))
    assert res is None, "选「否 · 取消」→ None"


def test_confirm_panel_esc_cancels():
    """ESC/app 关闭 (pick_async 退 cancel_value=-1) → None, 不是 accepted。"""
    sess = _PanelSess(confirm_results=[-1])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}))
    assert res is None


def test_confirm_panel_reject_item():
    sess = _PanelSess(confirm_results=[2])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}),
                 reject_mode=True)
    assert res.action == PICK_ACTION_REJECTED
    _t, items, _s, _descs = sess.confirm_calls[0]
    assert items == ["✓ 是 · 确认选择", "✗ 否 · 取消", "⌫ 驳回 (换方案)"]


def test_confirm_panel_edit_then_text():
    """选「✎ 编辑 label」才接文本输入; 改了 → edited, 原 label 留底。"""
    sess = _PanelSess(confirm_results=[2], text_answers=["B"])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}),
                 edit_mode=True)
    assert res.action == PICK_ACTION_EDITED
    assert res.label == "B" and res.original_label == "A"
    assert len(sess.ask_text_calls) == 1, "只有选中编辑才开文本框"
    _t, items, _s, _descs = sess.confirm_calls[0]
    assert items[-1] == "✎ 编辑 label"


def test_confirm_panel_edit_noop_accepted():
    sess = _PanelSess(confirm_results=[2], text_answers=[""])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}),
                 edit_mode=True)
    assert res.action == PICK_ACTION_ACCEPTED, "编辑框空输入 = 不改, 回 accepted"


def test_confirm_panel_all_modes_four_items():
    sess = _PanelSess(confirm_results=[3], text_answers=["C"])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}),
                 edit_mode=True, reject_mode=True)
    _t, items, _s, _descs = sess.confirm_calls[0]
    assert len(items) == 4 and items[3] == "✎ 编辑 label"
    assert _descs == ["确认这项, 回给调用方", "取消 → 回 None",
                      "LLM 侧换方案", "回车保存 = 改 label"], "描述与 items 平行"
    assert res.action == PICK_ACTION_EDITED and res.label == "C"


def test_text_only_session_falls_back_to_text_loop():
    """旧桩形态 (只有 ask_text, 没 pick_async) → 老文本回路一字不动。"""
    sess = _TextOnlySess(answers=["n"])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}))
    assert res is None, "文本回路答 n → None (老语义)"
    sess2 = _TextOnlySess(answers=["r"])
    res2 = _panel(sess2, _o(preview={"kind": "text", "text": "x"}),
                  reject_mode=True)
    assert res2.action == PICK_ACTION_REJECTED, "文本回路 r → rejected (老语义)"


def test_tier2_skips_panel_entirely():
    """T2 全自动: 面板都不开, 直接 accepted (confirm 0 次)。"""
    confirm_tier.set_tier(2)
    sess = _PanelSess(confirm_results=[0])
    res = _panel(sess, _o(preview={"kind": "text", "text": "x"}),
                 reject_mode=True, edit_mode=True)
    assert res.action == PICK_ACTION_ACCEPTED
    assert sess.confirm_calls == [], "T2 不该弹任何确认面板"


# ── 4. select_option TUI 端到端 (面板选中 → 确认面板 → PickedOption) ───
def test_select_option_tui_panel_flow(monkeypatch):
    from cli import tui_bridge
    sess = _PanelSess(pick_result=0, confirm_results=[0])
    monkeypatch.setattr(tui_bridge, "active_session", lambda: sess)
    res = _run(select_option(
        "选哪个?", [_o("A", preview={"kind": "text", "text": "x"})],
        edit_mode=True, reject_mode=True))
    assert isinstance(res, PickedOption)
    assert res.action == PICK_ACTION_ACCEPTED
    assert len(sess.confirm_calls) == 1, "确认回路恰好一次面板"
    _t, items, _s, _descs = sess.confirm_calls[0]
    assert len(items) == 4, "基础 2 + 驳回 + 编辑"


def test_select_option_tui_first_panel_esc(monkeypatch):
    """第一个选择面板 ESC → 整件事取消 (None), 不进入确认回路。"""
    from cli import tui_bridge
    sess = _PanelSess(pick_result=-1, confirm_results=[0])
    monkeypatch.setattr(tui_bridge, "active_session", lambda: sess)
    res = _run(select_option("选哪个?", [_o("A")]))
    assert res is None
    assert sess.confirm_calls == []


def test_select_option_tui_confirm_no_cancels(monkeypatch):
    from cli import tui_bridge
    sess = _PanelSess(pick_result=0, confirm_results=[1])
    monkeypatch.setattr(tui_bridge, "active_session", lambda: sess)
    res = _run(select_option(
        "选哪个?", [_o("A", preview={"kind": "text", "text": "x"})]))
    assert res is None, "确认面板选「否 · 取消」→ 整件事取消"
