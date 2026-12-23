"""回归守卫: Layer 2 的硬上限按"调用身份"(工具名+参数) 计数, 不按"工具名"计数。

## 为什么要有这条守卫

Layer 2 是纯次数兜底线, 防的是"输出一直在变、Layer 1 判不出没进展"的循环
(`ps aux` 型)。但它的**计数单位**长期是"工具名":

    self._tool_freq[name] += 1        # name 只有 "execute_shell"
    if self._tool_freq[name] >= 25:   # 第 25 条 shell 命令, 不管是不是同一条

于是"跑了 25 条**各不相同**、每条都带来新信息的 shell 命令"会被当成循环杀掉 ——
这正是本仓库反复修的同一类错: **拿次数当罪证**。

正确口径:
- **同一调用**(同工具 + 同参数) 重复 N 次 → 是循环, 该拦 (这就是 ps 型兜底);
- **不同调用**各跑一次 → 是探索/执行, 不该被频率线拦, 只受 150 步总闸约束;
- 兜底不能因此消失: 参数每次都变但明显在空转 (翻页/换写法) 仍要有**失控上限**
  (`hard_total = hard × 3`), 别把"放松误杀"做成"拆掉闸门"。

## 语义边界 (不变量)

1. 同一调用 (同工具同参数) 的硬上限 = `TOOL_FREQ_LIMITS[tool]["hard"]` (数值不变);
2. 单工具**总次数**的上限 = `hard × 3`, 只作失控兜底, 不是循环判定;
3. Layer 3 (本轮内同工具 ≥3 次警告) 同样按调用身份 —— 一轮里并行读 3 个
   **不同**文件是合法批处理, 不该报 Doom Loop。
"""
import asyncio
import json

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware


def _shell(cmd: str):
    return {"function": {"name": "execute_shell",
                         "arguments": json.dumps({"command": cmd})}}


def _read(path: str, offset: int = 1):
    return {"function": {"name": "read_file",
                         "arguments": json.dumps(
                             {"path": path, "offset": offset, "limit": 200})}}


def _shell_result(cmd: str, out: str) -> dict:
    return {"tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
            "success": True, "result": out, "quality": "ok"}


def _drive(ctx, mw, pending, results, max_calls=60):
    for i in range(1, max_calls + 1):
        ctx._pending_tool_calls = [pending(i)]
        asyncio.run(mw.on_plan_check(ctx))
        if ctx.interrupted:
            return i
        ctx.tool_results.append(results(i))
        ctx._pending_tool_calls = []
    return None


def test_distinct_shell_commands_are_not_frequency_killed():
    """30 条**各不相同**、各有新输出的 shell 命令 → 不许被频率线硬杀。

    旧实现 (按工具名计数) 会在第 25 条误杀 —— 这是"合法多样性被当循环"的现场。
    """
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("跑一批不同的命令")
    stop_at = _drive(
        ctx, mw,
        pending=lambda i: _shell(f"stat -f %z /tmp/file_{i}.log"),
        results=lambda i: _shell_result(
            f"stat -f %z /tmp/file_{i}.log", f"{100 + i} /tmp/file_{i}.log"),
        max_calls=30,
    )
    assert stop_at is None, f"30 条不同命令被误判成循环, 第 {stop_at} 次打断"


def test_same_call_still_backstopped_by_identity_cap():
    """同一调用 + 输出一直在变 (ps 型) → 仍必须被同一调用的硬上限拦住。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("ps 型循环")
    stop_at = _drive(
        ctx, mw,
        pending=lambda i: _shell("ps aux"),
        results=lambda i: _shell_result(
            "ps aux", f"root {1000 + i * 7} 0.5% python-worker-{i * 13}"),
        max_calls=60,
    )
    assert stop_at is not None, "ps 型循环没有任何一层拦住 → 兜底被拆掉了"
    assert 25 <= stop_at <= 35, f"同一调用的硬上限(25)失效: 第 {stop_at} 次才停"
    assert "阈值=25" in (ctx.interrupted_reason or ""), ctx.interrupted_reason


def test_varying_args_runaway_still_bounded():
    """参数每次都变但明显在空转 (翻页/换写法) → 失控兜底 hard×3 仍要收口。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("翻页型空转")
    stop_at = _drive(
        ctx, mw,
        pending=lambda i: _shell(f"echo page-{i}"),
        results=lambda i: _shell_result(f"echo page-{i}", f"page-{i} content"),
        max_calls=120,
    )
    total_hard = LoopDetectionMiddleware.TOOL_FREQ_LIMITS["execute_shell"]["hard"] * 3
    assert stop_at is not None, "参数变化的空转跑满了 120 次 → 失控兜底不存在"
    assert total_hard <= stop_at <= total_hard + 10, (
        f"失控兜底应在 {total_hard} 次附近收口, 实际第 {stop_at} 次")


def test_layer3_doom_loop_warning_uses_call_identity():
    """本轮内并行读 3 个**不同**文件 = 合法批处理, 不许报 Doom Loop。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("并行读 3 个文件")
    ctx._pending_tool_calls = [_read("/tmp/a.py"), _read("/tmp/b.py"), _read("/tmp/c.py")]
    asyncio.run(mw.on_plan_check(ctx))
    warnings = "\n".join(getattr(ctx, "warnings", []) or [])
    assert "Doom Loop" not in warnings, f"并行读不同文件被误报 Doom Loop: {warnings}"
    assert not ctx.interrupted


def test_layer3_doom_loop_still_warns_on_identical_calls():
    """同一调用在一轮里重复 3 次 → Doom Loop 警告必须还在。"""
    mw = LoopDetectionMiddleware(warn_threshold=3, hard_limit=5)
    ctx = RunContext("一轮里重复同一调用")
    ctx._pending_tool_calls = [_read("/tmp/a.py") for _ in range(3)]
    asyncio.run(mw.on_plan_check(ctx))
    warnings = "\n".join(getattr(ctx, "warnings", []) or [])
    assert "Doom Loop" in warnings, f"同一调用重复 3 次没有 Doom Loop 警告: {warnings}"
