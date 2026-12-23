"""TUI P2 视觉统一 — detail 头条化 + 视图 pill — 回归守卫 (2026-10-18)。

两个根因 (对照 `/Users/Admin/Desktop/小雷版Agent-TUI设计稿.html`):
  1. detail 头条重复: render_sub_detail 头行 `[label] sid[:6] goal` 与下方
     `▸ 目标 · goal` 同一目标串原样出现两次 — 设计稿§2 起点视图是"选中的
     子代理卡信息", 头条应给出 label/(sid)/状态人话, 目标信息只保留在目标行。
  2. 视图无 pill: hint 行不标当前视图 (split/detail/main), 用户在 ←→/tab
     视图循环里分不清自己在哪 (设计稿 §2 footer 分屏/详情/主对话状态胶囊)。
     fleet_view.hint() 增可选 view 参数, fleet_live 传入当前视图。

守卫: 修前红 / 修后绿。
"""
import time

from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent, AgentEventBus, EventKind)

import cli.fleet_view as fv
import cli.fleet_live as fl


def _bus_one_sub() -> AgentEventBus:
    bus = AgentEventBus()
    bus.publish(AgentEvent(0.0, "aabb11223344", "explore", "数据管线深度分析",
                           EventKind.STATE.value,
                           {"state": "running",
                            "orch": {"batch": "b1", "task_id": "d3",
                                     "agent": "explore"}}))
    bus.publish(AgentEvent(0.1, "aabb11223344", "explore", "数据管线深度分析",
                           EventKind.TOOL_START.value,
                           {"tool": "read_file", "args_summary": "读 preprocess.py",
                            "intent": "读 preprocess.py", "raw_args": "x"}))
    return bus


def _detail_render(bus) -> list:
    lines = fv.render_sub_detail(bus, "aabb11223344")
    return ["".join(t for _, t in seg) for seg in lines]


class TestDetailHeadlineNoDup:
    """1. detail 头行不再重复 goal 文本; 状态人话进头条。"""

    def test_headline_contains_label_sid_state(self):
        texts = _detail_render(_bus_one_sub())
        head = next((t for t in texts if "子代理详情" in t), None)
        assert head is not None, "detail 标题行必须在"
        body = texts[texts.index(head) + 1]
        # 头条: label + (sid6) + 状态
        assert "[explore]" in body and "(aabb11)" in body
        assert ("运行中" in body) or ("running" in body), f"头条缺状态人话: {body!r}"

    def test_goal_appears_once(self):
        texts = _detail_render(_bus_one_sub())
        goal_rows = [t for t in texts if "数据管线深度分析" in t]
        assert len(goal_rows) == 1, f"目标文本应只出现 1 次 (头条不再复读): {goal_rows!r}"
        assert any("▸ 目标" in t for t in texts)


class TestViewPill:
    """2. hint 行带当前视图 pill; 不传 view 向后兼容 (无 pill)。"""

    def test_pill_split(self):
        h = fv.hint("sub", 2, 0, view="split")
        assert "[分屏]" in h and "ENTER" in h

    def test_pill_detail(self):
        h = fv.hint("sub", 2, 0, view="detail")
        assert "[子代理详情]" in h

    def test_pill_orch_fullscreen(self):
        h = fv.hint("orch", 1, 0, view="main", area_is_orch=True) \
            if "area_is_orch" in fv.hint.__code__.co_varnames else \
            fv.hint("orch", 1, 0, view="orch")
        assert "[编排" in h

    def test_no_view_no_pill(self):
        h = fv.hint("sub", 2, 0)
        assert "[分屏]" not in h and "[子代理详情]" not in h

    def test_redraw_hint_carries_pill(self):
        """覆盖层实帧: hint 行以当前视图 pill 开头。"""
        bus = _bus_one_sub()
        g = fl.FleetLiveGuard()
        g.bus = bus
        g.open = True
        g.area, g.view, g.cursor = "sub", "split", 0
        g.expanded, g.expand_all, g.scroll = "", False, 0
        g._silence_buf, g._silence_fd = bytearray(), None
        captured = []
        g._write_term = lambda s: captured.append(s)
        fl.FleetLiveGuard._redraw(g)
        frame = captured[-1] if captured else ""
        # hint 行是 fixed[0] (内容帧后), 不是帧首 — 全帧检索 pill 是否随 hint 出现
        hint_rows = [l for l in frame.split("\n") if "ESC 收起" in l]
        assert hint_rows and all("[分屏]" in l for l in hint_rows), \
            f"hint 行应携带 pill: {[h[:80] for h in hint_rows]!r}"
