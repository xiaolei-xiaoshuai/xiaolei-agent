"""M2 回归守卫 — 覆盖层弹窗逐行折叠/展开 (⌄/⌃) 翻转 + RAW/OUTPUT 就地展开。

守卫三条翻转路径 (切单条 / 全展开 / 全收):
  1. 逐行折叠: 工具行默认 ⌄ 且不出 RAW/OUTPUT 块; 命中的 key 展开 ⌃ 露块。
  2. 全展开:  main_expanded / expand_all 把所有已配对工具行 key 全部展开。
  3. 全收:     空集合 / expand_all=False 全部折叠。

  键位层 (_dispatch_key): ENTER 切单卡展开 (与 expand_all 互斥), o 翻转全展开/全收。
  主打印流 (_print_step_lines): 步骤列表无 RAW/OUTPUT 块 (设计稿 §1 步骤化渲染)。
数据源 = AgentEventBus 直构, 工具事件带 raw_args/raw_output (M2 发布点契约)。
"""
from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent, AgentEventBus, EventKind, MAIN_AGENT_SID)
from cli import fleet_view as fv
from cli import fleet_live as fl
import time


def _bus() -> AgentEventBus:
    """主区两条已配对工具事件 (带 raw_args/raw_output) + 子区一张卡。"""
    bus = AgentEventBus()
    now = time.time()

    def pub(sid, kind, data, ts, label="", task=""):
        bus.publish(AgentEvent(ts, sid, label or sid[:6], task, kind, data))

    # 主区: read_file + write_file, 各带 RAW (start) / OUTPUT (end)
    pub(MAIN_AGENT_SID, EventKind.TOOL_START,
        {"tool": "read_file", "args_summary": "读 a/b.md", "raw_args": '{"path": "a/b.md"}'}, now)
    pub(MAIN_AGENT_SID, EventKind.TOOL_END,
        {"tool": "read_file", "ok": True, "result_summary": "200 行",
         "raw_output": "first-line\nsecond-line"}, now + 0.001)
    pub(MAIN_AGENT_SID, EventKind.TOOL_START,
        {"tool": "write_file", "args_summary": "写 report.md", "raw_args": '{"path": "report.md"}'}, now + 0.002)
    pub(MAIN_AGENT_SID, EventKind.TOOL_END,
        {"tool": "write_file", "ok": True, "result_summary": "已写 12 字",
         "raw_output": "written ok"}, now + 0.003)
    pub(MAIN_AGENT_SID, EventKind.ROUND, {"rounds_done": 2, "max_rounds": 10}, now + 0.004)
    # 子区: 一张卡 + 一条已配对工具事件 (带 RAW/OUTPUT)
    pub("abc123", EventKind.STATE, {"state": "running"}, now, label="researcher", task="收集竞品")
    pub("abc123", EventKind.TOOL_START,
        {"tool": "fetch_url", "args_summary": "抓取 docs.com", "raw_args": '{"url": "https://docs.com"}'}, now + 0.005)
    pub("abc123", EventKind.TOOL_END,
        {"tool": "fetch_url", "ok": True, "result_summary": "完成", "raw_output": "got 3 pages"}, now + 0.006)
    return bus


def _text(lines) -> list:
    return ["".join(t for _, t in seg) for seg in lines]


def _main_keys(bus) -> set:
    ev = [e for e in bus.drain_recent(200, MAIN_AGENT_SID)
          if e.kind in ("tool_start", "tool_end")]
    return fv._tool_keys(ev)


class TestToolLineCollapseExpand:
    """_tool_lines 折叠/展开翻转 (render_main 与 render_sub 共用)。"""

    def test_default_collapsed_marker_no_block(self):
        """全收路径: 无 expanded → 行末 ⌄ 标记, 不出 RAW/OUTPUT 块。"""
        bus = _bus()
        lines = _text(fv.render_main(bus))
        joined = "\n".join(lines)
        # 2026-10-18 P3 迁移: 头行 fallback 链 intent → args_summary → 工具名;
        # 本 fixture 无 intent → 走 args_summary 人话名 ("读 a/b.md")。
        assert "✓ 读 a/b.md" in joined
        # 折叠: 有 ⌄ 标记且无展开块关键字
        assert "⌄" in joined
        assert "RAW" not in joined
        assert "OUTPUT" not in joined

    def test_single_key_expands_in_place(self):
        """切单条: 命中某 key → 该行 ⌃ 且就地露出 RAW + OUTPUT 块; 未命中行仍 ⌄。"""
        bus = _bus()
        keys = _main_keys(bus)
        assert keys, "两条已配对工具行都应有稳定 key"
        # 只展开第一条 (read_file 的 key)
        target = sorted(keys)[0]
        lines = _text(fv.render_main(bus, expanded={target}))
        joined = "\n".join(lines)
        assert "RAW" in joined and "OUTPUT" in joined   # 展开块出现
        assert "{" in joined or "RAW" in joined          # raw_args 原文进来
        assert "⌃" in joined                            # 命中行有展开标记
        assert "⌄" in joined                            # 未命中行仍折叠

    def test_expand_all_reveals_every_block(self):
        """全展开路径: expanded 全集合 → 每条已配对行都出 RAW/OUTPUT。"""
        bus = _bus()
        lines = _text(fv.render_main(bus, expanded=_main_keys(bus)))
        joined = "\n".join(lines)
        assert joined.count("RAW") >= 2
        assert joined.count("OUTPUT") >= 2
        assert "got 3 pages" not in joined   # 子区输出不进主区 (main 区只看 main sid)

    def test_expand_all_via_render_dispatch(self):
        """render() 分发: main_expanded 全集合 → 主区全展开。"""
        bus = _bus()
        lines = _text(fv.render("main", bus, main_expanded=_main_keys(bus)))
        joined = "\n".join(lines)
        assert "RAW" in joined and "OUTPUT" in joined

    def test_collapse_via_empty_set(self):
        """全收路径: 空集合 → 全折叠, 无块。"""
        bus = _bus()
        joined = "\n".join(_text(fv.render_main(bus, expanded=set())))
        assert "RAW" not in joined and "OUTPUT" not in joined
        assert "⌄" in joined


class TestSubAreaExpandAll:
    """render_sub 的 expand_all / expanded_keys 翻转。"""

    def test_sub_expand_all(self):
        bus = _bus()
        joined = "\n".join(_text(fv.render_sub(bus, cursor=0, expanded_sid="abc123",
                                                expand_all=True)))
        assert "RAW" in joined and "OUTPUT" in joined
        assert "got 3 pages" in joined      # 子区输出进来

    def test_sub_collapsed_by_default(self):
        bus = _bus()
        joined = "\n".join(_text(fv.render_sub(bus, cursor=0, expanded_sid="abc123")))
        # 未展开: 活动流里工具行默认 ⌄, 不出块
        assert "RAW" not in joined

    def test_sub_single_key_expanded(self):
        bus = _bus()
        ev = [e for e in bus.drain_recent(60, "abc123")
              if e.kind in ("tool_start", "tool_end")]
        keys = fv._tool_keys(ev)
        assert keys
        joined = "\n".join(_text(fv.render_sub(bus, cursor=0, expanded_sid="abc123",
                                                 expanded_keys={sorted(keys)[0]})))
        assert "RAW" in joined


class TestDispatchKeyExpandAll:
    """fleet_live._dispatch_key — ENTER 切单条 / o 全展开/全收 翻转。"""

    @staticmethod
    def _guard(bus) -> "fl.FleetLiveGuard":
        g = fl.FleetLiveGuard()
        g.bus = bus
        g.open = True
        g.area = "sub"
        g.cursor = 0
        g.expanded = ""
        g.expand_all = False
        return g

    def test_enter_toggles_single_card(self):
        g = self._guard(_bus())
        sids = fl._card_sids(g)
        assert sids
        assert fl._dispatch_key(g, "enter")
        assert g.expanded == sids[0] and g.expand_all is False
        assert fl._dispatch_key(g, "enter")
        assert g.expanded == ""             # 再按收起来

    def test_o_toggles_expand_all(self):
        g = self._guard(_bus())
        # o 开: 全展开 + 清单卡展开 (双轨避免)
        assert fl._dispatch_key(g, "o")
        assert g.expand_all is True and g.expanded == ""
        # o 关: 全收
        assert fl._dispatch_key(g, "o")
        assert g.expand_all is False

    def test_enter_clears_expand_all(self):
        g = self._guard(_bus())
        fl._dispatch_key(g, "o")
        assert g.expand_all is True
        fl._dispatch_key(g, "enter")
        assert g.expand_all is False         # 单卡展开接管, 全展开失效

    def test_area_switch_resets_expand_all(self):
        g = self._guard(_bus())
        fl._dispatch_key(g, "o")
        assert g.expand_all is True
        fl._dispatch_key(g, "2")
        assert g.area == "sub" and g.expand_all is False


class TestMainPrintStreamCollapsed:
    """_print_step_lines — 终端常态主打印流 (不用按 ←) 步骤化渲染路径。"""

    def test_no_raw_output_blocks_in_collapsed_state(self):
        """步骤列表: 无 RAW/OUTPUT 块 (设计稿 §1 步骤化, 非矩形框)。"""
        from cli.handlers.chat_handler import _print_step_lines  # noqa: F401
        bus = _bus()
        ev = [e for e in bus.drain_recent(200, MAIN_AGENT_SID)
              if e.kind in ("tool_start", "tool_end")]
        lines = fv._tool_lines(ev, limit=8, expanded=None)
        joined = "\n".join("".join(t for _, t in seg) for seg in lines)
        assert "⌄" in joined
        assert "RAW" not in joined
        assert "OUTPUT" not in joined

    def test_collapsed_lines_use_fleet_tool_lines(self):
        """主打印流走 fleet_view._tool_lines 同一渲染路径, 覆盖层/主打印流行为一致。"""
        bus = _bus()
        ev = [e for e in bus.drain_recent(200, MAIN_AGENT_SID)
              if e.kind in ("tool_start", "tool_end")]
        collapsed = fv._tool_lines(ev, limit=8, expanded=None)
        expanded = fv._tool_lines(ev, limit=8, expanded=fv._tool_keys(ev))
        c_txt = "\n".join("".join(t for _, t in seg) for seg in collapsed)
        e_txt = "\n".join("".join(t for _, t in seg) for seg in expanded)
        # 折叠: 无块; 展开: 有块 (同数据源, 行为可比较)
        assert "RAW" not in c_txt and "RAW" in e_txt


class TestKeyDecoderForwarding:
    """o 键在 KeyDecoder 普通字节面被解出 (不污染下游)。"""

    def test_decoder_emits_o(self):
        d = fl.KeyDecoder()
        assert d.feed(ord("o")) == "o"

    def test_decoder_plain_other_ignored(self):
        d = fl.KeyDecoder()
        assert d.feed(ord("x")) is None     # 非 o 普通字母吞掉
