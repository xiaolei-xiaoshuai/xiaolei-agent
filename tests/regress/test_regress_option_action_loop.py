"""P0-3 方案选完的回路 (确认/编辑/驳回 → PickedOption) — 回归守卫 (2026-11-10)。

守卫对象:
  - core/.../clarification_options.py PickedOption
    ① 老调用契约: str(PickedOption) == label (f"补充信息：{sel}" 零改)
    ② as_followup: accepted / edited / rejected 三种措辞
  - cli/popups.py select_option
    ③ 默认 (edit_mode/reject_mode 关) → action=accepted, 行为同 P0-1
    ④ reject_mode + 答 r → PickedOption(action=rejected, original_label=label)
    ⑤ edit_mode + 改 label → PickedOption(action=edited, label=新文本,
       original_label=改前)
    ⑥ edit_mode + 空输入 → 回 accepted (不改 label)
  - cli/handlers/chat_handler.py
    ⑦ 澄清弹窗消费点用 as_followup() 拼 "补充信息：" (驳回走驳回措辞)

红线:
  - 老调用 (不传 edit/reject) 行为与 P0-3 前等价 — 返回值 .label 即老 label
  - 驳回/编辑只改 label 文本, 不动 preview (方案文档 P0-3 节原话)
"""
from unittest import mock

import pytest

# ── ①② PickedOption 数据类 ──────────────────────────────────────────────────


def test_picked_option_str_gives_label():
    """老调用契约: str(sel) == label, 拼 "补充信息：{sel}" 逐字等价 P0-3 前。"""
    from core.multi_agent_v2.agents.clarification_options import (
        PickedOption, PICK_ACTION_ACCEPTED)

    p = PickedOption(label="2. 直接改代码", description="d",
                     action=PICK_ACTION_ACCEPTED)
    assert str(p) == "2. 直接改代码"
    assert f"补充信息：{p}" == "补充信息：2. 直接改代码"
    assert p.is_accepted and not p.is_edited and not p.is_rejected


def test_picked_option_followup_wording():
    """as_followup: 三种 action 各有措辞 (LLM 侧据此换方案/用改后文本)。"""
    from core.multi_agent_v2.agents.clarification_options import (
        PickedOption, PICK_ACTION_ACCEPTED, PICK_ACTION_EDITED,
        PICK_ACTION_REJECTED)

    acc = PickedOption(label="1. 方案A", action=PICK_ACTION_ACCEPTED)
    assert acc.as_followup() == "1. 方案A"

    ed = PickedOption(label="1. 方案A (只改第 10 行)",
                      action=PICK_ACTION_EDITED, original_label="1. 方案A")
    assert "用户修改" in ed.as_followup()
    assert "只改第 10 行" in ed.as_followup()

    rej = PickedOption(label="1. 方案A", action=PICK_ACTION_REJECTED,
                       original_label="1. 方案A")
    assert "驳回" in rej.as_followup()


# ── ③ 默认行为 = accepted ──────────────────────────────────────────────────


def test_select_default_returns_accepted(monkeypatch):
    """不传 edit/reject → 确认回路答 y/空 → PickedOption(accepted), .label 原样。"""
    import asyncio
    import cli.colors
    import cli.popups as popups

    console = _answer_console(["1", "y"])
    with mock.patch("cli.colors._console", console):
        ret = asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"]))
    assert ret.label == "1. 甲"
    assert ret.is_accepted
    assert str(ret) == "1. 甲"


def _answer_console(answers):
    class _C:
        def print(self, *a, **kw):
            pass

        def input(self, prompt="", *a, **kw):
            if not answers:
                raise EOFError
            return answers.pop(0)

    return _C()


# ── ④ reject_mode: r → rejected ─────────────────────────────────────────────


def test_select_reject_mode_r_returns_rejected(monkeypatch):
    import asyncio
    import cli.colors
    import cli.popups as popups

    console = _answer_console(["1", "r"])
    with mock.patch("cli.colors._console", console):
        ret = asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"],
                                               reject_mode=True))
    assert ret.is_rejected
    assert ret.label == "1. 甲"
    assert ret.original_label == "1. 甲"


def test_select_no_reject_mode_r_ignored(monkeypatch):
    """reject_mode 关 → 答 r 不当驳回 (只加速不改语义, 老行为 y 才确认)。"""
    import asyncio
    import cli.colors
    import cli.popups as popups

    # r 不在老确认回路 (y/n) 里 — 视为非 y 即取消? 不: 老回路只有 y/n,
    # 其它 (含 r) 走确认成功 (非 n 即确认)。保持这个口径: r → accepted
    console = _answer_console(["1", "r"])
    with mock.patch("cli.colors._console", console):
        ret = asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"],
                                               reject_mode=False))
    assert ret.is_accepted, "reject_mode 关时 r 不是新语义, 不能误驳回"


# ── ⑤⑥ edit_mode ────────────────────────────────────────────────────────────


def test_select_edit_mode_edits_label(monkeypatch):
    import asyncio
    import cli.colors
    import cli.popups as popups

    # 选 1 → 确认 y → 编辑改成 "1. 甲 (限量)"
    console = _answer_console(["1", "y", "1. 甲 (限量)"])
    with mock.patch("cli.colors._console", console):
        ret = asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"],
                                               edit_mode=True))
    assert ret.is_edited
    assert ret.label == "1. 甲 (限量)"
    assert ret.original_label == "1. 甲"


def test_select_edit_mode_empty_keeps_accepted(monkeypatch):
    """编辑框空输入 → 回 accepted, label 不变。"""
    import asyncio
    import cli.colors
    import cli.popups as popups

    console = _answer_console(["1", "y", ""])
    with mock.patch("cli.colors._console", console):
        ret = asyncio.run(popups.select_option("选", ["1. 甲", "2. 乙"],
                                               edit_mode=True))
    assert ret.is_accepted
    assert ret.label == "1. 甲"


# ── ⑦ chat_handler 消费点 ────────────────────────────────────────────────────


async def test_chat_handler_uses_followup_wording(monkeypatch):
    """澄清弹窗消费 "补充信息：{sel.as_followup()}" — 驳回走驳回措辞。"""
    import cli.handlers.chat_handler as ch
    from cli.handlers.chat_handler import ChatHandler
    from core.multi_agent_v2.agents.clarification_options import PickedOption

    executed = []

    class _Agent:
        def __init__(self, *a, **kw):
            self.user_id = ""

        async def execute(self, task):
            executed.append(task.description)
            return _FakeResult_reject()

    class _FakeResult_reject:
        success = True
        output = "需要您的确认：\n1. 甲\n2. 乙"
        error = None
        metadata = {
            "clarification_options": [
                {"label": "1. 甲", "description": ""},
                {"label": "2. 乙", "description": ""},
            ],
            "clarification_question": "选",
        }

    calls = []

    async def fake_select(question, options, *, header="", **kw):
        calls.append((question, options, kw))
        return PickedOption(label="1. 甲", action="rejected",
                            original_label="1. 甲")

    cli = mock.Mock()
    cli.chat_history = []
    cli.session_id = "p3rej"
    h = ChatHandler(cli)
    monkeypatch.setattr(ch, "select_option", fake_select)
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _Agent)

    await h.handle_smart_request("优化模块")

    assert len(executed) == 2
    followup = executed[1]
    assert "补充信息：" in followup
    assert "驳回" in followup, f"驳回措辞必须进 followup, got: {followup}"
    # 消费点开了 reject_mode
    assert calls[0][2].get("reject_mode") is True


async def test_chat_handler_edit_followup_wording(monkeypatch):
    import cli.handlers.chat_handler as ch
    from cli.handlers.chat_handler import ChatHandler
    from core.multi_agent_v2.agents.clarification_options import PickedOption

    executed = []

    class _Agent:
        def __init__(self, *a, **kw):
            self.user_id = ""

        async def execute(self, task):
            executed.append(task.description)
            return _FakeResult_ed()

    class _FakeResult_ed:
        success = True
        output = "需要您的确认：\n1. 甲\n2. 乙"
        error = None
        metadata = {
            "clarification_options": [
                {"label": "1. 甲", "description": ""},
                {"label": "2. 乙", "description": ""},
            ],
            "clarification_question": "选",
        }

    async def fake_select(question, options, *, header="", **kw):
        return PickedOption(label="1. 甲 (只改 10 行)",
                            action="edited", original_label="1. 甲")

    cli = mock.Mock()
    cli.chat_history = []
    cli.session_id = "p3ed"
    h = ChatHandler(cli)
    monkeypatch.setattr(ch, "select_option", fake_select)
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _Agent)

    await h.handle_smart_request("优化模块")

    assert len(executed) == 2
    followup = executed[1]
    assert "用户修改" in followup
    assert "只改 10 行" in followup
