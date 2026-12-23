"""回归守卫: LoopDetectionMiddleware 失控兜底 (total_hard=36) 进度感知 + 有界续期.

根因 (2026-11-29 ARC bench 14/15, 报告 §3.4 决定性死因):
  14/15 的 36 次 execute_python **大多各不相同** (改 solver、换探针 = 合法迭代),
  被 middlewares.py 失控兜底「累计调用 36 次 (12×3) 纯计数墙」砍死 — 纯计数
  不区分「在推进」与「空转」。日志 166 行实锤 exit_reason=失控兜底。

修法 (middlewares.py LoopDetectionMiddleware, P0-2):
  强停前检查进度信号 — ① 最近一个窗口 (total_hard 次) 内 ≥8 个 distinct 调用身份
  (在换着法试 = 推进, 不是空转) ② 基线以来有新文件写入。有进度 → 不强停,
  改「warn + 有界续期」: 总阈值再延 1 窗 (+36, 最多 2 窗 = 3 个窗口封顶),
  并注入「若准备收尾, 先输出部分结果与续接点」。
  真空转 (同参数重复 / 无写入) 照旧强停。
  顺手: execute_python warn 6→12 仅对谜题/实验类任务生效 (任务文本命中
  谜题/puzzle/ARC/grid/实验/探针 信号词), 避免全局放水。

守卫覆盖 (报告 §P0-2):
  真空转仍停 / 参数在变=推进给续期 / 续期封顶 2 窗 / env 关回旧行为 / 写入信号 /
  谜题类 warn 抬档 (非谜题类不抬)。
回滚: XIAOLEI_TOTAL_CAP_PROGRESS=0 → 纯计数旧行为。
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)


def _make_mid():
    from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware
    return LoopDetectionMiddleware()


class _FakeTP:
    """最小 task_progress — 只给 file_written 计数。"""
    def __init__(self, n_writes=0):
        self.completed_capabilities = [
            SimpleNamespace(kind="file_written", metadata={"path": f"/tmp/x{i}.py"})
            for i in range(n_writes)
        ]


class _FakeCtx:
    def __init__(self, task_text="", n_writes=0):
        self.tool_results = []
        self._pending_tool_calls = []
        self.warnings = []
        self.forced_instructions = ""
        self.interrupted = False
        self.needs_user_intervention = False
        self.interrupted_reason = ""
        self.last_error = ""
        self.exit_reason = ""
        self._written_file_paths = set()
        self.plan = []
        self.task_description = task_text
        self.task_progress = _FakeTP(n_writes) if n_writes else None
        self.react_depth = 0
        self._last_real_progress_round = 0


def _py_call(i: int):
    """第 i 个 pending execute_python 调用 (code 各不相同 = 不同调用身份)。"""
    return {"function": {"name": "execute_python",
                         "arguments": {"code": f"print('probe {i}')", "timeout": 60}}}


def _run(m, ctx, n_calls, task_text=""):
    """驱动 n_calls 轮 on_plan_check, 每轮 1 个 distinct pending 调用。"""
    import asyncio
    last = None
    for i in range(n_calls):
        ctx._pending_tool_calls = [_py_call(i)]
        last = asyncio.run(m.on_plan_check(ctx))
    return last


def _run_same_args(m, ctx, n_calls):
    """n_calls 轮, 全部同一调用身份 (真空转形态)。"""
    import asyncio
    last = None
    for i in range(n_calls):
        ctx._pending_tool_calls = [_py_call(0)]
        last = asyncio.run(m.on_plan_check(ctx))
    return last


def _total_hard(m):
    return m._get_tool_total_hard("execute_python")


class TestTotalCapProgressAware:
    def test_pure_spin_same_args_still_hard_stops(self):
        """真空转 (同参数重复 36 次) → 照旧强停, 红线不退让。"""
        m = _make_mid()
        th = _total_hard(m)
        ctx = _FakeCtx()
        _run_same_args(m, ctx, th)
        assert ctx.interrupted is True, "同参数重复撞 total cap 必须强停"
        # 空转可能先被 Layer 1 (相同调用重复) 或失控兜底拦下 — 两者都是硬停,
        # 判据: 在 36 次处停 + 理由含「重复」
        assert "36" in ctx.interrupted_reason, f"应在第 36 次停, 实际: {ctx.interrupted_reason}"

    @pytest.mark.parametrize("env", ["1", "0"])
    def test_distinct_args_progress_gets_extension(self, env, monkeypatch):
        """参数在变 (36 个不同探针) = 推进 → 不硬停, 给有界续期 + 续接指令。

        env=1 (默认) → 续期; env=0 → 回滚旧行为 (硬停)。"""
        monkeypatch.setenv("XIAOLEI_TOTAL_CAP_PROGRESS", env)
        m = _make_mid()
        th = _total_hard(m)
        ctx = _FakeCtx(task_text="解这道 grid puzzle 谜题: 找出 train→test 变换规则")
        _run(m, ctx, th)
        if env == "1":
            assert ctx.interrupted is False, (
                f"distinct 探针 ≥8 应判有进度给续期, 实被硬停 ({ctx.interrupted_reason})")
            assert "部分结果" in ctx.forced_instructions, "续期必须带续接点指令"
            assert m._cap_ext_count.get("execute_python") == 1
        else:
            assert ctx.interrupted is True, "env=0 回滚旧行为: 纯计数硬停"

    def test_extension_capped_at_two_windows(self):
        """续期最多 2 窗 — 第 3 窗 (3×total_hard) 仍强停, 防无限续命。"""
        m = _make_mid()
        th = _total_hard(m)
        ctx = _FakeCtx(task_text="puzzle 谜题")
        _run(m, ctx, th * 3)  # 36 → 续1, 72 → 续2, 108 → 无路可续
        assert ctx.interrupted is True
        assert m._cap_ext_count.get("execute_python") == 2, "最多 2 窗续期"

    def test_file_write_signal_also_extends(self):
        """② 写入信号: warn 之后出现的新文件写入 → 也算推进 (基线在 warn 时刻定格)。

        时序: 前 10 轮 0 写入 (warn@6 时基线=0) → 第 10 轮后补 2 个 file_written
        能力 → cap@36 时 current(2) > base(0) → 给续期。"""
        m = _make_mid()
        th = _total_hard(m)
        ctx = _FakeCtx()  # task_progress 先空, 模拟「warn 前没写过」
        import asyncio
        # 4 个不同参数循环: ① distinct=4 < 8 不成立 → 让信号② (写入) 决定;
        # 同时每身份 <9 次 < Layer 1 hard(12... 实际 20) → 不被重复墙先拦
        for i in range(th):
            ctx._pending_tool_calls = [_py_call(i % 4)]
            hr = asyncio.run(m.on_plan_check(ctx))
            if i == 10:
                ctx.task_progress = _FakeTP(2)  # warn(6) 之后才出现的新写入
        assert ctx.interrupted is False, "warn 之后有新文件写入应给续期"
        assert m._cap_ext_count.get("execute_python") == 1

    def test_puzzle_task_warn_raised_exec_tools_only(self):
        """顺手项: 谜题类任务 execute_python warn 6→12; 非谜题任务保持 6。

        断言「warn 首触轮」: 非谜题 = 第 5 轮 (freq 到 6); 谜题 = 第 11 轮 (freq 到 12)。
        早于该轮触发 = 抬档未生效/误伤。"""
        import asyncio

        def _first_warn_round(task_text: str) -> int:
            m = _make_mid()
            ctx = _FakeCtx(task_text=task_text)
            for i in range(14):
                ctx._pending_tool_calls = [_py_call(i)]
                asyncio.run(m.on_plan_check(ctx))
                if any("循环警告" in w and "execute_python" in w for w in ctx.warnings):
                    return i
            return -1

        assert _first_warn_round("解这道 ARC grid puzzle 谜题") == 11, \
            "谜题类任务 warn 应抬到 12 (freq=12 → 第 11 轮)"
        assert _first_warn_round("写一个贪吃蛇游戏") == 5, \
            "非谜题任务保持旧 warn=6 (freq=6 → 第 5 轮), 不许全局放水"

    def test_extension_injects_handoff_instruction(self):
        """续期注入的指令必须对接 task_continuation 续接契约 (部分结果 + 续接点)。"""
        m = _make_mid()
        th = _total_hard(m)
        ctx = _FakeCtx(task_text="puzzle")
        _run(m, ctx, th)
        assert ctx.interrupted is False
        _fi = ctx.forced_instructions
        assert ("部分结果" in _fi) and ("续接" in _fi or "收尾" in _fi)


if __name__ == "__main__":
    import pytest as _pt
    _pt.main([__file__, "-v"])
