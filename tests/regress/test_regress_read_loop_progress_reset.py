"""回归守卫: Layer 6a 同文件读循环计数改"进展锚定" (2026-10-17)。

根因:
  6a 的 _read_file_paths 是"任务全程累计"计数 — 不看在两次读之间有没有做
  状态改变 (写入/编辑)。项目级长任务里合法节奏
    读指导文档 → 写功能A (进展) → 读指导文档 (核对) → 写功能B (进展) → 读指导文档
  被记成 "读同一文件 5 次" → 第 3 次强制"别再读了"、第 5 次硬崩 — 全程有
  进展却判成死循环。同文件 Layer 6b (find+read 语义循环) 已有"成功写入即
  清零"先例 (M6 修复注释: 产出后置, 下一轮探索算新周期), 6a 漏了该机制。

修复 (middlewares.py Layer 6a):
  成功的 write_file/edit_file 结果 → 清零 _read_file_paths 与 _warned_same_file。
  3 警告 / 5 硬停阈值不动, 记账口径改为"距上次进展以来"。

守卫目标 (hermetic: 构造 LoopDetectionMiddleware + 真 RunContext 模拟回合):
  1) 读→写成功→读 ×3 周期: 不误报 6a 警告、不硬停 (旧实现第 5 轮撞 5 崩)。
  2) 红线不退让: 无进展连读 3 次仍警告; 无进展 3 回合内计到 5 次仍硬停。

测试迁移 (2026-10-19 事实锚定重构):
  Layer 6a 从"数读了几次"改为"数无进展读 (工具层返回 [已读]/[CACHED] 占位)"。
  "无进展"在真实世界里对应的是工具层判定"内容未变"的占位返回, 因此用例 2/3
  的 read 结果由裸 "ok" 改为带 [已读] 占位的文本 (语义: 每次读都被告知内容未变);
  用例 1 的 read 结果仍是"真实内容", 在新口径下 = 有进展 → 天然清零。

测试迁移 (2026-10-21 双计修复):
  Layer 6a 旧实现把**同一次读**记两次 (pending 阶段 +1、结果落账再 +1), 所以
  旧用例的"2 回合 → 3 次"、"3 回合 → 5 次"是虚高算术。修好后一次读恰好记 1,
  用例 2 改为 3 回合 (真·3 次) 才触发警告, 用例 3 改为 5 回合才撞 hard@5;
  用例 1 的"有进展间隔"语义不变。双计本身的守卫见
  `test_regress_read_loop_no_double_count.py`。
"""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


def _read_result(path):
    """读成功且返回真实内容 (含 [文件已变更] 最新全文) → 事实锚定口径下是"有进展"。"""
    return {"tool_call": {"name": "read_file", "arguments": {"path": str(path)}},
            "success": True, "result": "ok"}


def _read_no_progress_result(path):
    """读成功但工具层判定"内容已在上下文" (占位) → 事实锚定口径下是"无进展读"。"""
    import os as _os
    return {"tool_call": {"name": "read_file", "arguments": {"path": str(path)}},
            "success": True,
            "result": f"[已读] '{_os.path.basename(str(path))}' 内容已在上下文中（已读 2 次）。"}


def _write_result(path):
    return {"tool_call": {"name": "write_file", "arguments": {"path": str(path), "content": "x"}},
            "success": True, "result": "ok"}


def _read_pending(path):
    return [{"function": {"name": "read_file",
                          "arguments": json.dumps({"path": str(path)})}}]


def _write_pending(path, i):
    return [{"function": {"name": "write_file",
                          "arguments": json.dumps({"path": str(path), "content": f"x{i}"})}}]


async def _round(mw, ctx, pending, appended):
    """模拟一个 ReAct 回合: LLM 生成 pending 调用 → plan_check → 执行结果入账。"""
    ctx._pending_tool_calls = pending
    hook = await mw.on_plan_check(ctx)
    ctx.tool_results.extend(appended)
    ctx._pending_tool_calls = []
    return hook


@pytest.mark.asyncio
async def test_reread_after_progress_not_flagged(tmp_path):
    """读指导文档 → 写功能 (进展) → 再读 ×3 周期: 6a 不得误判。"""
    brief = tmp_path / "brief.md"
    brief.write_text("指导规则\n")
    mw = LoopDetectionMiddleware()
    ctx = RunContext("项目级任务")
    ctx.tool_results = []

    # 3 个完整 "读 → 写成功" 周期: brief 累计被读 3 次, 但每次读前都有进展
    for i in range(3):
        await _round(mw, ctx, _read_pending(brief), [_read_result(brief)])
        await _round(mw, ctx, _write_pending(tmp_path / f"out{i}.py", i),
                     [_write_result(tmp_path / f"out{i}.py")])

    assert ctx.interrupted is False, "读→写→读的合法节奏被硬停 (旧实现累计计数误杀)"
    assert not any("同文件循环" in w for w in ctx.warnings), \
        f"有进展间隔的再读被误判为同文件循环: {ctx.warnings}"
    assert "已读" not in (ctx.forced_instructions or ""), \
        "有进展间隔的再读不应注入强制指令"


@pytest.mark.asyncio
async def test_no_progress_reread_still_warned(tmp_path):
    """红线: 无进展连读 3 次 → 6a 警告 + 强制指令仍触发 (阈值口径未变宽)。

    迁移 (2026-10-19): 结果改为 [已读] 占位, 表示"每次读都被工具层判定内容未变"
    = 无进展连读 (旧实现的裸 "ok" 在新口径下是"有进展", 已由用例 1 覆盖)。
    """
    brief = tmp_path / "brief.md"
    brief.write_text("指导规则\n")
    mw = LoopDetectionMiddleware()
    ctx = RunContext("卡死任务")
    ctx.tool_results = []

    # 纯读回合 ×3: 每次读真记 1 次 (2026-10-21 双计修复后不再 pending 与
    # 结果各记一次) → 第 3 回合恰好计到 3 次
    for _ in range(3):
        await _round(mw, ctx, _read_pending(brief), [_read_no_progress_result(brief)])

    assert any("同文件循环" in w for w in ctx.warnings), "无进展连读 3 次必须仍警告"
    assert "已读" in (ctx.forced_instructions or ""), "无进展连读必须注入强制指令"
    assert ctx.interrupted is False, "3 次只是警告层, 不得硬停"


@pytest.mark.asyncio
async def test_no_progress_reread_still_hard_killed(tmp_path):
    """红线: 无进展连读计到 5 次 → 仍硬停 (守卫不退化)。

    迁移 (2026-10-19): 结果改为 [已读] 占位 (每次读都被判定"内容未变")。
    """
    brief = tmp_path / "brief.md"
    brief.write_text("指导规则\n")
    mw = LoopDetectionMiddleware()
    ctx = RunContext("死循环任务")
    ctx.tool_results = []

    hook = None
    # 迁移 (2026-10-21 双计修复): 旧用例按"一次读记两次"的口径 3 回合就撞 5;
    # 修好后一次读只记一次 → 需要 5 次真读才到 hard@5。
    for _ in range(5):
        hook = await _round(mw, ctx, _read_pending(brief), [_read_no_progress_result(brief)])
        if ctx.interrupted:
            break

    assert ctx.interrupted is True, "无进展连读 5 次必须硬停 — 守卫被削弱"
    assert hook is not None and hook.jump_to == "end"
    assert "强制停止" in ctx.interrupted_reason
