"""回归守卫 (2026-11-15): write_todos 结果必须列出清单项, 不能只有计数。

根因 (用户现场): `write_todos` 结果只回 "✅ 任务清单已更新 (0/6 完成)",
像"中午吃大餐"没说吃什么 — 用户看不到任务清单里到底是什么。

修法: 返回文本在计数行后追加一行清单 (每行 ☑/▶/□/✗ + 内容),
时间线摘要首行 = 计数 + 清单同行, 一眼可见。

守卫:
  - data 体 = 计数行 + 清单逐行 (每条 todo 的 content 与状态图形都在)
  - 匹配数/新增数/产出建议 走 _extra_contexts (只进 LLM), 不再糊进 data
  - 摘要首行 = 计数, 清单在后续行 (result_summary 多行保留换行)
"""

import pytest

import core.multi_agent_v2.tools.tool_registry as tr

TODOS = [
    {"content": "定位题目文件", "status": "completed"},
    {"content": "运行测试", "status": "in_progress"},
    {"content": "写解法", "status": "pending"},
]


@pytest.mark.asyncio
async def test_result_lists_every_todo_item():
    res = await tr._handle_write_todos({"todos": TODOS}, None)
    text = res["data"]
    for t in TODOS:
        assert t["content"] in text, f"结果缺少清单项 {t['content']!r}: {text}"


@pytest.mark.asyncio
async def test_result_marks_status_per_item():
    res = await tr._handle_write_todos({"todos": TODOS}, None)
    text = res["data"]
    lines = text.splitlines()
    # 首行 = 计数 (既有语义), 清单在后续行
    assert lines[0].startswith("✅ 任务清单已更新")
    assert "☑ 定位题目文件" in text, "completed 项应有 ☑: " + text
    assert "▶ 运行测试" in text, "in_progress 项应有 ▶: " + text
    assert "□ 写解法" in text, "pending 项应有 □: " + text


@pytest.mark.asyncio
async def test_result_keeps_count_semantics():
    res = await tr._handle_write_todos({"todos": TODOS}, None)
    text = res["data"]
    assert "(1/3 完成)" in text, f"计数语义应保留: {text}"


@pytest.mark.asyncio
async def test_summary_first_line_is_count_only():
    """时间线 M1 摘要行 = 计数行 (不糊整段清单); 清单本体进 M2 展开区。

    用户现场 (2026-11-15): 旧 result_summary 把 "计数+噪声+清单" 压平成一行,
    用户只能看到"某一步"糊在噪声里。修法: write_todos 多行结果摘要取首行,
    清单项随 M2 raw_output 展开。
    """
    from core.multi_agent_v2.agents.subagent.events import result_summary

    res = await tr._handle_write_todos({"todos": TODOS}, None)
    summary = result_summary(True, res, "write_todos")
    first = summary.splitlines()[0]
    assert first.startswith("✅ 任务清单已更新"), f"摘要首行应是计数: {first}"
    # 摘要行里不该把整个清单糊进来 (清单项不进 M1 首行)
    assert "定位题目文件" not in first, f"清单项不该糊进 M1 首行: {first}"
    assert "写解法" not in first, f"清单项不该糊进 M1 首行: {first}"


def test_write_todos_summary_multi_line_keeps_list_in_expand():
    """非 M1 路径 (raw_output / 弹窗展开) 仍能看到完整清单逐行。"""
    import asyncio
    from core.multi_agent_v2.agents.subagent.events import result_summary

    res = asyncio.run(tr._handle_write_todos({"todos": TODOS}, None))
    # raw_output 取的是 handler 原样 data, 清单项都在
    data = res["data"]
    for t in TODOS:
        assert t["content"] in data, f"展开区缺清单项 {t['content']!r}"


@pytest.mark.asyncio
async def test_empty_content_still_rendered():
    res = await tr._handle_write_todos({"todos": [{"content": "  ", "status": "pending"}]}, None)
    assert "(空)" in res["data"] or "□" in res["data"]


def test_plan_noise_goes_to_extra_contexts_not_data():
    """匹配数/新增数/产出建议 是控制面噪声, 不该糊进 data (清单一行)。

    用户现场 (2026-11-15): M1 时间线行把 "✅ 任务清单已更新(1/3)（未检测到产出…
    建议先写交付物再标完成） ☑… ▶… □…" 糊成一行 — 噪声和清单项抢视觉。
    修法: 噪声走 _extra_contexts (只进 LLM 下一轮), data 保持"计数行+清单逐行"干净。
    """
    import asyncio

    res = asyncio.run(tr._handle_write_todos({"todos": TODOS}, None))
    data = res["data"]
    assert "匹配" not in data, f"data 不该有匹配附注: {data}"
    assert "未检测到产出" not in data, f"data 不该有产出建议: {data}"
    # data 仍带清单项
    assert "定位题目文件" in data


def test_matched_and_created_counts_in_extra():
    """ctx 有 plan 时, 匹配/新增 计数走 _extra_contexts (LLM 可见), 不进 data。

    (迁移 2026-12-05 §4.5 规则3): data 允许出现「基线 N 项 · 执行中新增 M 项」
    双计数行 — 那是完成度口径, 非控制面噪声; 被钉死的是"匹配 n 步骤/新增 n
    步骤"计数附注, 故断言收敛到具体计数行字符串。
    """
    import asyncio
    from types import SimpleNamespace

    class _Step:
        def __init__(self, index, description, status="pending"):
            self.index = index
            self.description = description
            self.status = status

    ctx = SimpleNamespace(plan=[_Step(1, "读取配置")], _agent_claims_complete=False)
    res = asyncio.run(tr._handle_write_todos(
        {"todos": [
            {"content": "读取配置", "status": "completed"},  # 匹配
            {"content": "部署", "status": "pending"},        # 新增
        ]}, ctx))
    data = res["data"]
    extra = res.get("_extra_contexts") or []
    assert "匹配 1 步骤" not in data, f"data 不该有匹配计数附注: {data}"
    assert "新增 1 步骤" not in data, f"data 不该有新增计数附注: {data}"
    # §4.5 双计数行允许在 data (完成度口径, 非噪声)
    assert "执行中新增" in data
    joined = "；".join(extra)
    assert "匹配 1 步骤" in joined, f"extra 应含匹配数: {extra}"
    assert "新增 1 步骤" in joined, f"extra 应含新增数: {extra}"
    # 清单项仍在 data
    assert "读取配置" in data
    assert "部署" in data
