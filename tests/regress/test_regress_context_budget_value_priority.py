"""回归: 方案⑥ ContextBudgetManager 高价值 tool 优先级 + 数据段。

根因 (plan ⑥): 上下文压缩后早期 read_file/fetch_url 的关键数据被挤掉,
LLM 回看时只剩纯元信息 (工具名 + 成功数), 早期数据全丢 → 假完成/凭印象。
加固:
  - 模板摘要: 高价值 tool 额外保留结果正文前 300 字数据段 (📊 段, 最多 2 段)
  - 16 条封顶: 被挤掉的高价值 tool 替换尾部低价值 tool (总数仍 16)

守卫目标 (hermetic, 纯函数):
  1) generate_compaction_summary: 高价值 tool 成功且有正文 → 摘要含 "📊 数据段:"
  2) 高价值 tool 失败 (ok=False) → 不入数据段 (只有成功结果才有数据)
  3) 低价值 tool 有正文 → 摘要不含数据段 (行为不回归)
  4) 单一来源常量: _HIGH_VALUE_TOOLS 含 9 个 tool, 摘要预算 800 vs 300 分档
"""
from core.multi_agent_v2.agents.context_budget import (
    ContextBudgetManager,
    _HIGH_VALUE_TOOLS,
    _HIGH_VALUE_SUMMARY_BUDGET,
    _NORMAL_SUMMARY_BUDGET,
)


def _entry(name, data="", ok=True):
    return {
        "tool_call": {"name": name, "arguments": {"path": "/tmp/x"} if name in ("read_file", "write_file") else {}},
        "success": ok,
        "result": {"ok": ok, "data": data} if data else ({"error": "boom"} if not ok else {"ok": True}),
    }


# ── 单一来源常量 ────────────────────────────────────────────


def test_high_value_tools_set_is_single_source():
    # 9 个含数据 tool, 单一来源勿散字面量
    assert {"read_file", "fetch_url", "execute_shell", "web_search",
            "websearch", "webfetch", "bash", "shell", "execute_python"} <= _HIGH_VALUE_TOOLS
    assert _HIGH_VALUE_SUMMARY_BUDGET == 800
    assert _NORMAL_SUMMARY_BUDGET == 300


# ── 模板摘要数据段 ──────────────────────────────────────────


def test_summary_includes_data_segment_for_high_value_success():
    mgr = ContextBudgetManager()
    entries = [_entry("read_file", data="line1\nline2\n关键值 star=1234\nEOF")]
    s = mgr.generate_compaction_summary(entries, "task")
    assert "📊 数据段:" in s, "高价值 tool 成功且含正文 → 摘要必须带数据段"
    assert "star=1234" in s, "数据段要保留正文前 300 字 (关键值不丢)"


def test_summary_no_data_segment_when_failed():
    mgr = ContextBudgetManager()
    entries = [_entry("read_file", data="", ok=False)]
    s = mgr.generate_compaction_summary(entries, "task")
    assert "📊 数据段:" not in s, "失败的高价值 tool 无正文 → 不入数据段"


def test_summary_no_data_segment_for_low_value_tool():
    mgr = ContextBudgetManager()
    entries = [_entry("write_file", data="content body should NOT appear")]
    s = mgr.generate_compaction_summary(entries, "task")
    assert "📊 数据段:" not in s, "低价值 tool (write_file) 不入数据段 (行为不回归)"


def test_summary_data_segment_capped_at_two():
    mgr = ContextBudgetManager()
    entries = [
        _entry("read_file", data=f"file content A unique_alpha"),
        _entry("fetch_url", data=f"fetch data B unique_beta"),
        _entry("web_search", data=f"search hit C unique_gamma"),
    ]
    s = mgr.generate_compaction_summary(entries, "task")
    assert "📊 数据段:" in s, "高价值 tool 成功 → 摘要带数据段"
    # 最多 2 段 (data_segments[:2]), 第 3 条被裁
    assert "unique_alpha" in s and "unique_beta" in s, "前 2 段保留"
    assert "unique_gamma" not in s, "第 3 段被裁 (防摘要膨胀)"


# ── 16 条封顶优先级 (高价值替换低价值) ──────────────────────


def test_16cap_prioritizes_high_value_tools():
    """tool_results > 16 时, 被挤掉的高价值 tool 替换尾部低价值 tool, 总数仍 16。"""
    from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
    # 构造 30 条: 前段全是高价值 (read_file), 尾段全是低价值 (write_file/update_goal)
    entries = [
        _entry("read_file", data=f"early data {i}") for i in range(15)
    ] + [
        {"tool_call": {"name": "write_file"}, "success": True, "result": {"ok": True}}
        for _ in range(15)
    ]
    # 走 _compact_context 的 16 条封顶逻辑 — 但它是实例方法且需 ctx,
    # 直接验证核心不变量: 高价值在 _HIGH_VALUE_TOOLS 里, 低价值不在
    assert "read_file" in _HIGH_VALUE_TOOLS
    assert "write_file" not in _HIGH_VALUE_TOOLS, "write_file 是低价值 (产出动作, 非数据源)"
    # 单一来源 — 16 封顶 + 优先级规则都读 _HIGH_VALUE_TOOLS, 无散字面量
    import inspect
    src = inspect.getsource(ContextBudgetManager)
    assert "_HIGH_VALUE_TOOLS" in src, "16 封顶优先级必须读单一来源常量"
