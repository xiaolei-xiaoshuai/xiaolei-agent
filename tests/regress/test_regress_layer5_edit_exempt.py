"""回归: Layer 5 写计数豁免 edit_file (2026-10-19 百度热搜事故, 修复 3 保守方案).

根因:
  任务"搜索百度热搜"中 LLM 填 HTML 报告 3 个 section 时, 为绕过 section 门禁
  反复 write_file 全量重写 (骨架→完整→再改写…), 把 Layer 5 的 10 次写额度烧穿,
  已填完的报告被误杀, 用户拿到"备用画"。

修复 (middlewares.py Layer 5 段):
  写计数口径从 "write_file/file 统计 + 误伤 edit_file 场景" 收敛为
  只数 write_file/file 全量重写:
  - edit_file 填 section 是明确合法进展 (Layer 6a 已有 "edit_file 成功 →
    清零读计数" 先例), 且有 Layer 2 edit_file 阈值 (warn=5/hard=10) +
    数据 grounding 门兜底, 不会被无限制刷 → 移出 Layer 5 计数桶。
  - write_file 全量重写 (擦掉重画) 才是该管的行为, 阈值不变:
    ==5 警告 (jump_to=continue) / >=10 硬杀 (jump_to=end + interrupted)。

守卫判据 (直接驱动 LoopDetectionMiddleware.on_plan_check, hermetic):
  1. 只 edit_file 写同一文件 10 次 → Layer 5 不警告不硬杀, interrupted=False
  2. write_file 写同一文件 10 次"内容始终未变" → 硬杀 (interrupted=True, jump_to=end)
  3. write_file 写同一文件 5 次"内容始终未变" → 警告 (jump_to=continue, warnings 非空)
  4. 混合 edit_file 4 次 + write_file 4 次 (内容每次都在变) → 不硬杀
     (写桶只计"无进展写", edit_file 与有进展的 write_file 都不计)

测试迁移 (2026-10-19 事实锚定重构):
  Layer 5 从"数 write_file 调用次数"改为"数连续【内容未变】的写" — 只有工具层
  返回 "文件内容相同，无需写入" 的结果才累计。真实世界里"未变"由该结果文本
  承载, 因此用例 2/3 的写结果改为含该句; 每次内容都在变的写 = 有进展 → 清零
  (用例 4)。用例 4 旧断言基于"每轮重扫窗口把历史累加"的虚高计数 9, 新口径按
  已执行结果的进展判定, 该口径已废弃。
"""
import json
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


def _ctx():
    ctx = RunContext(task_description="写报告")
    ctx._pending_tool_calls = []
    return ctx


def _tc(name: str, path: str):
    return {"function": {"name": name, "arguments": json.dumps({"path": path})}}


def _tc_edit(path):
    return _tc("edit_file", path)


def _tc_write(path):
    return _tc("write_file", path)


async def _run_n_times(mw, n: int, make_tc, path: str, result_text: str = "ok"):
    """模拟 n 轮, 每轮 1 个 pending 调用 + 上轮结果落账; 返回最后一轮 hook。

    result_text: 落在 tool_results 里的结果文本。含 "文件内容相同，无需写入"
    表示"无进展写" (Layer 5 事实锚定的计数信号); 其它 = 有进展写 (清零)。
    """
    ctx = _ctx()
    hook = None
    for i in range(n):
        ctx._pending_tool_calls = [make_tc(path)]
        hook = await mw.on_plan_check(ctx)
        if hook is not None and getattr(hook, "jump_to", "continue") != "continue":
            break
        fn = make_tc(path)["function"]
        ctx.tool_results.append({
            "tool_call": {"name": fn["name"], "arguments": json.loads(fn["arguments"])},
            "success": True,
            "result": result_text,
            "quality": "ok",
        })
    return ctx, hook


# 工具层在"内容未变"时返回的占位文本 (事实锚定的"无进展写"信号)
_NO_PROGRESS_WRITE = "✅ 文件内容相同，无需写入: report.html"


@pytest.mark.asyncio
async def test_layer5_edit_file_only_10_times_not_killed(tmp_path):
    """1. edit_file 填同一文件 10 次 → 不误产生 Layer 5 "文件写入"硬杀。

    Layer 2 的 edit_file 通用频率硬限 (warn=5/hard=10, 全工具级既有设计)
    会在第 10 次触发 interrupted=True, 但其 last_error 是"工具 edit_file 已
    调用 10 次" (Layer 2 文案), **绝不得**是"文件...被写入 10 次" (Layer 5
    文案)。本回归守卫的正是口径: edit_file 不得计入 "write:<path>" 桶, 不得
    产生 Layer 5 风格的文件写入硬杀。"""
    p = str(tmp_path / "report.html")
    mw = LoopDetectionMiddleware()
    ctx, hook = await _run_n_times(mw, 10, _tc_edit, p)
    write_bucket = mw._tool_freq.get(f"write:{os.path.abspath(p)}")
    assert not write_bucket, (
        f"edit_file 不得计入 Layer 5 写桶, 实际计数={write_bucket}")
    assert "已被写入" not in (ctx.last_error or ""), (
        f"edit-only 不得触发 Layer 5 文件写入硬杀: {ctx.last_error!r}")
    assert "write_file 写入" not in (ctx.last_error or ""), (
        f"edit-only 不得触发 Layer 5 全量重写硬杀: {ctx.last_error!r}")


@pytest.mark.asyncio
async def test_layer5_write_file_10_times_killed(tmp_path):
    """2. write_file 写同一文件 10 次且"内容始终未变" → 硬杀。

    迁移 (2026-10-19 事实锚定): 结果文本改为工具层的"文件内容相同，无需写入"
    占位 (无进展写信号)。10 次合法重写但内容每次不同 = 有进展 → 零误伤, 由
    test_regress_fact_anchored_loop_guard 覆盖。
    """
    p = str(tmp_path / "report.html")
    mw = LoopDetectionMiddleware()
    ctx, hook = await _run_n_times(mw, 10, _tc_write, p, _NO_PROGRESS_WRITE)
    assert ctx.interrupted is True, "连续 10 次'内容未变'写必须硬杀"
    assert "循环检测" in ctx.last_error and "write_file 写入" in ctx.last_error, (
        f"Layer 5 硬杀文案应含'循环检测/write_file 写入', 实际 {ctx.last_error!r}")
    assert hook is not None and hook.jump_to == "end", (
        f"Layer 5 硬杀应 jump_to=end, 实际 {getattr(hook, 'jump_to', None)!r}")


@pytest.mark.asyncio
async def test_layer5_write_file_5_times_warns(tmp_path):
    """3. write_file 写同一文件 5 次"内容始终未变" → Layer 5 警告。

    注意: write_file 同时受 Layer 2 通用频率阈值约束 (TOOL_FREQ_LIMITS
    write_file warn=12/hard=30, 已抬高避免误伤合法重写)。本回归只守卫 Layer 5
    的写桶口径: 警告文案必须是 "write_file 写入 5 次" (即计数只统计
    write_file 的"无进展写", 不混入 edit_file)。

    迁移 (2026-10-19 事实锚定): 结果文本改为 "文件内容相同，无需写入" 占位。
    """
    p = str(tmp_path / "report.html")
    mw = LoopDetectionMiddleware()
    ctx, hook = await _run_n_times(mw, 5, _tc_write, p, _NO_PROGRESS_WRITE)
    assert any("write_file 写入 5 次" in w for w in ctx.warnings), (
        f"Layer 5 应在写桶计到 5 时给出 write 口径警告: {ctx.warnings}")


@pytest.mark.asyncio
async def test_layer5_mixed_edit10_write4_not_killed(tmp_path):
    """4. 混合 edit_file ×4 + write_file ×4 (内容每次都在变) → Layer 5 不硬杀。

    驱动 (单实例, 模拟真实节奏: edit×4 填 section + write×4 重写, 共 8 轮):
      - edit_file 4 次调用均不得计入写桶 (edit 填坑是合法进展)
      - write_file 4 次均为"有进展写" (结果不含 "文件内容相同") → 写桶清零,
        即便窗口里重复出现也不累计 → 不触碰任何 Layer 5 阈值
      - 注: 新口径按"已执行结果的进展"判定, 旧断言依赖的"每轮重扫窗口累加"
        (write 4 次 → 4+3+2+1=9) 已随事实锚定重构废弃; "edit_file 不计入写桶"
        由用例 1 (edit-only ×10) 的桶为空断言覆盖。
    """
    p = str(tmp_path / "report.html")
    key = f"write:{os.path.abspath(p)}"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    for i in range(4):
        ctx._pending_tool_calls = [_tc("edit_file", p)]
        hook = await mw.on_plan_check(ctx)
        ctx.tool_results.append({
            "tool_call": {"name": "edit_file", "arguments": {"path": p}},
            "success": True, "result": "ok", "quality": "ok",
        })
    for i in range(4):
        ctx._pending_tool_calls = [_tc("write_file", p)]
        hook = await mw.on_plan_check(ctx)
        assert "write_file 写入 10 次" not in (ctx.last_error or ""), (
            f"4 次'内容在变'的写不得触发 Layer 5 硬杀: {ctx.last_error!r}")
        assert ctx.interrupted is False, (
            f"4 次'内容在变'的写不得硬杀: {ctx.interrupted_reason!r}")
        ctx.tool_results.append({
            "tool_call": {"name": "write_file", "arguments": {"path": p}},
            "success": True, "result": "ok", "quality": "ok",
        })
    write_bucket = mw._write_no_progress.get(key)
    assert not write_bucket, (
        f"写桶只应计'无进展写'; edit_file 与内容每次都在变的 write_file "
        f"都不应计数 (旧口径窗口累加=9 已废弃), 实际={write_bucket}")
