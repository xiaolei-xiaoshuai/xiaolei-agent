# tests/regress/test_regress_subagent_read_loop_downgrade.py
"""回归: 子代理探查型任务同文件循环检测降级 (不硬杀)。

根因 (a959612b3316 / 4a2ce4118115, 真实 CLI 复现):
  子代理"读 3 个文件汇报第 1 行"探查型任务, 反复重读 README.md 确认内容 →
  同文件循环守卫 (middlewares.py Layer 6a) 数到 README 被读 5 次且无写入 →
  "循环检测：README.md 已被读取 5 次无写入，强制停止" 硬杀。
  但任务本身不要求写入, "无写入"不构成循环信号; 且子代理已跨 3 个不同文件
  探查 (广度探索, 非卡死单文件) → 误杀。

修复 (middlewares.py Layer 6a _cnt>=5 分支):
  子代理 (ctx._is_subagent) 且 distinct 已读文件数 >=2 → 降级为"强制总结"
  (jump_to="continue"), 不硬杀; 单文件死循环 (distinct<2) 仍硬杀 (不退让)。

测试迁移 (2026-10-19 事实锚定重构):
  Layer 6a 从"数读了几次"改为"数无进展读 (工具层 [已读]/[CACHED] 占位)"。
  ① 已执行读结果由裸 "ok" 改为 [已读] 占位 — 表示"每次读都被判定内容未变"
     (裸 "ok" 在新口径下 = 有进展, 不会累计到 5)。
  ② "distinct≥2 仅子代理豁免"的分叉已合并: 新口径下"跨 ≥2 文件探查"对所有
     agent 都是广度探索 = 进展 → 统一降级为强制作结。原用例 2 (主代理同场景
     仍硬杀) 的语义随之迁移为"主代理跨文件也不硬杀, 但单文件死循环仍硬杀"
     (由用例 3 守住红线)。

守卫目标 (hermetic: 纯构造 LoopDetectionMiddleware + 假 RunContext, 无 LLM):
  1) 子代理 + 跨 3 文件 (本批有进展读) + 单文件读 5 次 → 不硬杀 (continue)
  2) 主代理 + 同场景 → 同样不硬杀 (跨文件 + 有进展 = 广度探索, 对所有 agent 成立)
  3) 子代理 + 只读 1 个文件 5 次 (distinct=1) → 仍硬杀 (真死循环不退让)
  4) 子代理 + 跨 3 文件但单文件只读 4 次 (<5) → 不触发本层, 正常返回
  5) 跨文件但**全部无进展占位读** → 不降级, 仍硬杀 (2026-10-19 效果评估收窄)
"""
import asyncio
import asyncio
import os
import types as _types

import core.multi_agent_v2.agents.middlewares as mw_mod
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


class _FakeCtx:
    def __init__(self, is_subagent, reads_by_file, pending=None, progress_files=()):
        """progress_files: 这些路径的读结果返回"真实内容"(有进展);
        其余路径返回 [已读] 占位 (无进展读)。

        2026-10-19 效果评估收窄: Layer 6a 的"跨 ≥2 文件"降级现在要求
        **本批至少有一次有进展读**; 全占位 (世界没变) 不再降级, 照常硬杀。
        """
        progress_files = set(progress_files)
        self._is_subagent = is_subagent
        self.plan = None
        self.task_description = "probe"
        self.tool_results = []
        for p, n in reads_by_file.items():
            for _ in range(n):
                self.tool_results.append({
                    "tool_call": {"name": "read_file",
                                   "arguments": {"path": p}},
                    "success": True,
                    # 事实锚定 (2026-10-19): [已读] 占位 = 工具层判定"内容未变"
                    # 的无进展读, 才会累计到 5 次阈值 (真实内容 = 有进展 → 清零)。
                    "result": ("真实内容：这是文件的最新全文片段。"
                               if p in progress_files
                               else "[已读] 内容已在上下文中（已读 2 次）。"),
                })
        self._pending_tool_calls = pending or []
        self.warnings = []
        self.forced_instructions = ""
        self.interrupted = False
        self.interrupted_reason = ""
        self.last_error = ""


def _run_plan_check(ctx):
    mdw = LoopDetectionMiddleware()
    return asyncio.run(mdw.on_plan_check(ctx))


def test_subagent_cross_file_exploration_downgraded():
    """1) 子代理 + 跨 3 文件探查 (本批至少有进展读) + 单文件读 5 次 → 降级 continue。

    迁移 (2026-10-19 效果评估收窄): 原用例三个文件全是 [已读] 占位 — 效果评估
    发现"两文件交替刷占位"是纯无进展死循环, 不该被 distinct≥2 稀释 → 现在
    全占位跨文件照常硬杀。故本用例给 p2 一个"有进展读"(真实内容), 才落在
    "跨 ≥2 文件 + 有进展 = 真·广度探索" 的降级分支; 全占位跨文件硬杀由
    test_cross_file_all_placeholder_still_hard_killed 与
    tests/regress/test_regress_fact_anchored_loop_guard.py 守卫。
    """
    tmp = "/tmp/probe_files"
    p1, p2, p3 = f"{tmp}/a.py", f"{tmp}/b.py", f"{tmp}/c.py"
    ctx = _FakeCtx(is_subagent=True, reads_by_file={p1: 5, p2: 1, p3: 1},
                   progress_files={p2})
    res = _run_plan_check(ctx)
    assert res is not None, "应返回降级指令 (continue)"
    assert res.jump_to == "continue", f"探查型应降级 continue, 实为 {res.jump_to}"
    assert ctx.interrupted is False, "探查型跨文件探查不应硬杀"
    assert ctx.forced_instructions, "应注入强制总结指令"


def test_main_agent_still_hard_killed():
    """2) 主代理 + 同场景 (跨 3 文件 + 本批有进展读 + 单文件 5 次) → 也降级, 不硬杀。

    迁移 (2026-10-19 事实锚定): "跨 ≥2 文件 + 有进展读"是广度探索, 对主代理与
    子代理一视同仁 → 降级为强制作结。旧用例断言"主代理仍硬杀"依赖"distinct 豁免
    仅限子代理"的分叉, 该分叉已因需求 #4 (穿插读别的文件不硬杀) 放开给所有 agent;
    真死循环红线由用例 3 (单文件 distinct=1) 与
    test_cross_file_all_placeholder_still_hard_killed (全占位跨文件) 守住。
    """
    tmp = "/tmp/probe_files"
    p1, p2, p3 = f"{tmp}/a.py", f"{tmp}/b.py", f"{tmp}/c.py"
    ctx = _FakeCtx(is_subagent=False, reads_by_file={p1: 5, p2: 1, p3: 1},
                   progress_files={p2})
    res = _run_plan_check(ctx)
    assert res is not None, "跨文件探查应返回降级指令 (continue)"
    assert res.jump_to == "continue", f"主代理跨文件探查应降级 continue, 实为 {res.jump_to}"
    assert ctx.interrupted is False


def test_cross_file_all_placeholder_still_hard_killed():
    """5) 跨文件但**全部是无进展占位读** (世界没变) → 不降级, 仍硬杀。

    2026-10-19 效果评估收窄洞: 上一轮把 distinct≥2 降级放开给所有 agent 后,
    "两文件交替重读、两边都返回 [已读] 占位" 被误当广度探索 → 全程不杀。
    真死循环应拦: 只有"本批至少一次有进展读"才算广度探索。
    """
    tmp = "/tmp/probe_files"
    p1, p2, p3 = f"{tmp}/a.py", f"{tmp}/b.py", f"{tmp}/c.py"
    ctx = _FakeCtx(is_subagent=True, reads_by_file={p1: 5, p2: 1, p3: 1})
    res = _run_plan_check(ctx)
    assert res is not None
    assert res.jump_to == "end", f"全占位跨文件仍应硬杀, 实为 {res.jump_to}"
    assert ctx.interrupted is True
    assert "强制停止" in ctx.interrupted_reason


def test_subagent_single_file_still_hard_killed():
    """3) 子代理 + 只读 1 个文件 5 次 (distinct=1) → 仍硬杀 (真死循环)。"""
    tmp = "/tmp/probe_files"
    p1 = f"{tmp}/a.py"
    ctx = _FakeCtx(is_subagent=True, reads_by_file={p1: 5})
    res = _run_plan_check(ctx)
    assert res is not None
    assert res.jump_to == "end", f"单文件死循环应硬杀, 实为 {res.jump_to}"
    assert ctx.interrupted is True


def test_subagent_below_threshold_not_triggered():
    """4) 子代理 + 跨 3 文件但单文件只读 4 次 (<5) → 本层不触发硬杀/降级。"""
    tmp = "/tmp/probe_files"
    p1, p2, p3 = f"{tmp}/a.py", f"{tmp}/b.py", f"{tmp}/c.py"
    ctx = _FakeCtx(is_subagent=True, reads_by_file={p1: 4, p2: 1, p3: 1})
    res = _run_plan_check(ctx)
    # 4 次未触发 6a 的 5 阈值; on_plan_check 在 6a 之后可能走其它层, 但本层
    # 不应注入"强制总结/不硬杀"类指令
    assert ctx.interrupted is False, "4 次读取不应硬杀"
    assert "反复读" not in ctx.forced_instructions, "4 次不应触发 6a 降级指令"
