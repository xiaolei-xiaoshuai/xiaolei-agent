"""回归守卫: 答复卡必须真的接到 CLI 屏幕上 (2026-10-26)

react_core 产出 `answer_display` / `answer_card` → WorkAgent 透传进
ActionResult.metadata → CLI `_answer_for_display()` 优先显示它。

红线:
  - 屏幕显示卡；chat_history / 记忆仍存模型原文（下一轮上下文不能被卡污染）；
  - 旧调用方没有 answer_display 时回退 output（零影响）。
"""
from core.multi_agent_v2.agents.base.models import ActionResult
from cli.handlers.chat_handler import _answer_for_display, _clip_for_screen

RAW = '用户说的是"继续上次"，我需要确认进度。'
CARD = "【结论】已完成：读长文本并写摘要（写入 1 个文件）\n【产物】/tmp/a.md\n【验证】未运行验证器"


def _result(display=None, output=RAW, success=False):
    return ActionResult(
        success=success,
        output=output,
        metadata={"answer_display": display},
    )


def test_cli_prefers_answer_display():
    assert _answer_for_display(_result(display=CARD)) == CARD


def test_cli_falls_back_to_output():
    assert _answer_for_display(_result(display=None)) == RAW
    assert _answer_for_display(_result(display="")) == RAW


def test_dict_result_supported():
    assert _answer_for_display({"output": RAW, "answer_display": CARD}) == CARD


def test_clip_keeps_short_text():
    assert _clip_for_screen("短答复") == "短答复"


def test_clip_marks_full_result_location():
    text = "行\n" * 2000
    out = _clip_for_screen(text, limit=200)
    assert "完整答复" in out
    assert len(out) < len(text)


class _FakeBus:
    def __init__(self, events):
        self._events = events

    def drain_recent(self, n, sid):
        return list(self._events)

    def stats(self):
        return {"main": {"think_s": 0.0, "tool_start": 0, "tool_end": 0,
                         "tool_dup": 0, "rounds_done": 0, "max_rounds": 0}}

    def agents(self):
        return []


def _ev(kind, tool, ts, **data):
    import types
    return types.SimpleNamespace(kind=kind, ts=ts, data={"tool": tool, **data})


def test_step_lines_pair_concurrent_same_tool(monkeypatch):
    """一轮里并发两个 read_file: 标题/结果不能错位。

    旧实现 pending 只存一个 start，后一个 start 覆盖前一个 →
    显示成 "✗ 读 merged.md · 读 a.md · 路径不存在"（标题是 a.md，结果是 merged.md）。
    """
    from core.multi_agent_v2.agents.subagent import events as ev
    import cli.handlers.chat_handler as ch
    import cli.colors as colors

    events = [
        _ev("tool_start", "read_file", 1.0, intent="读 merged.md"),
        _ev("tool_start", "read_file", 1.1, intent="读 a.md"),
        _ev("tool_end", "read_file", 1.2, ok=False,
            result_summary="路径不存在: /tmp/merged.md"),
        _ev("tool_end", "read_file", 1.3, ok=True,
            result_summary="读到内容"),
    ]
    monkeypatch.setattr(ev, "get_event_bus", lambda: _FakeBus(events))
    lines = []
    monkeypatch.setattr(colors, "print_color",
                        lambda text, *a, **k: lines.append(text))
    import core.multi_agent_v2.agents.subagent.events as _real_ev
    monkeypatch.setattr(_real_ev, "status_line", lambda bus, sid="": "status")

    ch._print_step_lines()

    text = "\n".join(lines)
    assert "✗ 读 merged.md · 路径不存在" in text
    assert "✓ 读 a.md · 读到内容" in text
    assert "✗ 读 a.md · 路径不存在" not in text


def test_parallel_batch_gets_per_tool_intents():
    """并行批里同名工具按 FIFO 取各自意图，不共用整批标题。"""
    from collections import deque
    from types import SimpleNamespace
    from core.multi_agent_v2.agents.tool_executor import _pop_step_intent

    ctx = SimpleNamespace(
        _step_intents={"read_file": deque(["读 a.md", "读 b.md"])},
        _step_intent="读 a.md · 读 b.md",
    )
    assert _pop_step_intent(ctx, "read_file") == "读 a.md"
    assert _pop_step_intent(ctx, "read_file") == "读 b.md"
    # 队列空了 → 回退整批意图（旧调用方/单工具路径）
    assert _pop_step_intent(ctx, "read_file") == "读 a.md · 读 b.md"
    assert _pop_step_intent(SimpleNamespace(), "write_file") == ""
