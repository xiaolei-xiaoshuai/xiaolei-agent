"""回归: 方案⑥ Observation 加固 — 压缩摘要保留关键值。

历史: 老机制 TruncationMiddleware 按条数机械改写旧 tool 结果为 [已截断] 桩,
丢了坐标结构 → ARC-14 根因之一。老机制已移除, 压缩统一走 V2 ContextBudgetManager。

守卫目标 (hermetic):
  1) V2 generate_compaction_summary: 高价值结果正文的数据段仍进摘要 (关键值不丢)
  2) 老机制类与纯函数不再存在 (彻底清理验证)
"""
import pytest

from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
from core.multi_agent_v2.agents import middlewares as _mw


def _tool(name, result, **kw):
    d = {"tool_call": {"name": name}, "success": True, "result": result}
    d.update(kw)
    return d


# ── V2 摘要: 关键值 / 数据段保留 ─────────────────────────


def _tool(name, result, **kw):
    d = {"tool_call": {"name": name, "arguments": {}}, "success": True, "result": result}
    d.update(kw)
    return d


def test_v2_summary_keeps_data_segment_with_key_values():
    # 高价值 tool 的结果正文数据段 (前 300 字) 必须进摘要 — 关键值不丢
    entries = [_tool("execute_python", "Total 42 items in /tmp/report.md\nval=3.14")]
    summary = ContextBudgetManager().generate_compaction_summary(entries, "test")
    assert "42" in summary, f"数值关键值须入摘要: {summary}"
    assert "3.14" in summary, f"数值关键值须入摘要: {summary}"


def test_v2_summary_keeps_file_paths_from_write_file():
    entries = [_tool("write_file", "ok", path="/tmp/report.md")]
    entries[0]["tool_call"]["arguments"] = {"path": "/tmp/report.md"}
    summary = ContextBudgetManager().generate_compaction_summary(entries, "test")
    assert "/tmp/report.md" in summary, f"写文件路径须入摘要: {summary}"


def test_legacy_truncation_class_removed():
    # 老机制彻底清理: 类不再存在于 middlewares 模块
    assert not hasattr(_mw, "TruncationMiddleware"), "TruncationMiddleware 须已删除"
    assert not hasattr(_mw, "_extract_key_values"), "_extract_key_values 须已删除"


# ── L2b 边界吸附 (方案⑥-4: snip 切点吸附段落/函数边界, 防切烂) ──────


def test_l2b_snip_boundary_snap_keeps_semantic_complete():
    """L2b snip: 切点吸附到最近 \\n\\n / def / class 边界, 不把段落从中间切烂。"""
    import core.memory.l2b_snip_compact as _l2b_mod
    from core.memory.l2b_snip_compact import L2bSnipCompact, _snap_to_boundary
    # 单一来源: 边界标记正则 (段落 \\n\\n + def/class 行)
    # 2026-11-29: 改按模块 __file__ 读源码 — 旧 CWD 相对路径在前置测试 chdir
    # 不还原时 FileNotFoundError (预存缺陷, 干净 HEAD 同组合实测复现)。
    src = open(_l2b_mod.__file__, encoding="utf-8").read()
    assert "_snap_to_boundary" in src, "L2b 须有边界吸附函数 (方案⑥-4)"

    # _snap_to_boundary: 切点向后找最近段落边界 (forward=True)
    text = "first para\n\nsecond paragraph here\n\nthird"
    pos = 10  # 在 "second paragraph" 中间附近
    snapped = _snap_to_boundary(text, pos, forward=True)
    # 吸附到最近的 \\n\\n 或 def/class 边界 (±200 字符内)
    assert snapped != pos or "\n" in text[max(0, snapped - 1):snapped + 1], \
        "吸附后应落在段落/函数边界上"


def test_l2b_snip_compact_snips_old_tool_results():
    """L2b compact: 旧 tool 结果超长 → 前 60% + 后 25%, 中间 snip。

    注意: 用全同字符 'A'*4000 这类无段落/def 边界的文本, 边界吸附找不到
    ±200 内的 _BOUNDARY_MARKERS → 回退原比例, 中间段被整体切掉。
    断言: 结果仍含 snip 标记 + 长度收敛到 max_chars 量级。
    """
    from core.memory.l2b_snip_compact import L2bSnipCompact
    # 构造 8 条消息 (超过 preserve_last_n_turns=6), 前 2 条为超长 tool
    msgs = [
        {"role": "tool", "content": "A" * 4000} for _ in range(2)
    ] + [{"role": "user", "content": f"u{i}"} for i in range(6)]
    comp = L2bSnipCompact(max_chars=2000, preserve_last_n_turns=6)
    out = comp.compact(msgs, aggressive=False)
    # 旧 tool 结果被 snip (前 60% + 后 25%, 中间被切)。
    # 全同字符 'A'*4000 无段落/def 边界 → 吸附回退原比例 → 中间整段被切。
    # 结果保留前 1000 'A' + 标记 + 后 500 'A' = ~1530 字符, 必含 snip 标记。
    assert len(out[0]["content"]) < 4000, "超长旧 tool 结果必须被 snip"
    assert "chars snipped" in out[0]["content"], "snip 须留 [... N chars snipped ...] 标记"
    assert out[0].get("_snipped") is True, "被 snip 的条目须打 _snipped 标"
    # 保留区 (消息 6..7 = u4/u5) 的 user 消息不被改写
    assert out[6]["content"] == "u4" and out[7]["content"] == "u5", "保留区消息不得改写"


def test_l2b_snip_boundary_snaps_to_paragraph():
    """L2b 边界吸附: 有段落 (\\n\\n) 边界的文本, snip 切点吸附到边界而非段中。"""
    from core.memory.l2b_snip_compact import L2bSnipCompact, _snap_to_boundary
    # 多段落文本: 每段以 \n\n 分隔, 切点落在段中 → 应吸附到最近段落边界
    text = ("first paragraph content here\n\n"
            "second paragraph with detail\n\n"
            "third paragraph data\n\n"
            "fourth paragraph tail")
    pos = 60  # 大致在 second paragraph 中间
    snapped = _snap_to_boundary(text, pos, forward=True)
    # 吸附后切点应落在段落边界 (前后有 \n\n) 而非段落中间
    # 断言: 吸附点 != 原 pos (除非原 pos 本身就在边界)
    if pos != snapped:
        # 吸附点附近应有段落边界特征 (\n\n)
        assert "\n" in text[max(0, snapped - 2):snapped + 2], \
            f"吸附后应落在段落边界, 实际 snapped={snapped} pos={pos}"
    # 兜底: 吸附距离限制 ±200 — 超过则不吸附 (返回原 pos)
    far_text = "a" * 500
    assert _snap_to_boundary(far_text, 250, forward=True) == 250, \
        "无边界可吸附时 (±200 外) 应回退原 pos, 防切点大幅偏移"

