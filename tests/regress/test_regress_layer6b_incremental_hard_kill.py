"""回归守卫: Layer 6b 硬杀分支必须"逐次递增"也能达到 (2026-10-19 修预存结构缺陷)。

## 修的是什么

`LoopDetectionMiddleware` 的 Layer 6b (目录语义循环) 原本这样写:

```python
if (shell_count >= 3 and read_count >= 3
        and _dir not in self._warned_semantic_loops):   # ← "只告警一次"的门
    self._warned_semantic_loops.add(_dir)
    ...
    if shell_count >= 6:          # ← 硬杀嵌在门内
        ... 强制停止 ...
```

真实节奏是**一轮一步**地递增 (3 → 4 → 5 → 6)。第 3 次探查先告警并把目录记入
`_warned_semantic_loops`; 到第 6 次时 `_dir not in ...` 已为 False, 整个 if 被跳过
→ **硬杀分支永远进不去**, 只剩"告警但不停"。只有"单次扫描一次性跨过 3 和 6 两条线"
(例如批量读历史) 时才会碰巧杀到 — 这就是它此前看起来"还活着"的假象。

修法: 把硬杀判定提到"只告警一次"门外, 每次扫描都独立评估; 告警仍只发一次。

## 守卫方式

真驱动 `LoopDetectionMiddleware.on_plan_check(ctx)` (真 RunContext + 真 tool_results),
每轮只新增一条"输出完全相同"的 `find` + 一次目录内 `read_file`, 模拟：
  · 第 4 轮: shell_count=3 / read_count=3 → 应**只告警**
  · 第 7 轮: shell_count=6 / read_count=6 → 应**硬杀** (旧结构下这里不杀 → 转红)

hermetic (tmp_path), 不碰真实家目录, 不打外网。
"""
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware  # noqa: E402


def _ctx(task="目录语义循环"):
    ctx = RunContext(task)
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    return ctx


def _shell_result(cmd: str, out: str):
    return {"tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
            "success": True, "result": out}


def _read_result(path: Path, text: str):
    return {"tool_call": {"name": "read_file", "arguments": {"path": str(path)}},
            "success": True, "result": text}


@pytest.mark.asyncio
async def test_incremental_identical_dir_shell_reaches_hard_kill(tmp_path):
    """逐次递增 (1 步 1 条) 的"输出全同"目录探查, 第 6 次计数时必须硬杀。

    旧实现: 第 3 次告警后目录进 `_warned_semantic_loops`, 第 6 次被门挡住 → 永不硬杀。
    """
    proj = tmp_path / "proj"
    proj.mkdir()
    target = proj / "f0.py"
    target.write_text("# module\n", encoding="utf-8")
    cmd = f"find {proj} -name '*.py'"
    same_out = f"{proj}/f0.py\n（与上次完全相同）\n"

    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    warn_seen = False
    hook = None

    for i in range(7):
        # 每轮只发一条 shell + 一次 read (真实"一轮一步"节奏)
        ctx._pending_tool_calls = [
            {"function": {"name": "execute_shell", "arguments": json.dumps({"command": cmd})}},
            {"function": {"name": "read_file", "arguments": json.dumps({"path": str(target)})}},
        ]
        hook = await mw.on_plan_check(ctx)

        state = mw._semantic_loop_states.get(str(proj)) or {}
        if state.get("shell_count", 0) >= 3 and not ctx.interrupted:
            warn_seen = True
            assert any("语义循环" in w for w in ctx.warnings), (
                f"第 {i + 1} 轮 shell_count={state.get('shell_count')} 应已告警, "
                f"warnings={ctx.warnings}")

        if ctx.interrupted:
            break
        # 未中断 → 结果落账 (与 react_core 同序: 先 shell 后 read)
        ctx.tool_results.append(_shell_result(cmd, same_out))
        ctx.tool_results.append(_read_result(target, "# module\n真实内容"))
        ctx._pending_tool_calls = []

    assert warn_seen, "前置条件: 第 3 次探查应先触发告警"
    assert ctx.interrupted is True, (
        "逐次递增的输出全同目录探查未被硬杀 — Layer 6b 硬杀分支又变成不可达结构"
        f" (shell_count={mw._semantic_loop_states.get(str(proj), {}).get('shell_count')}, "
        f"warnings={ctx.warnings})")
    assert "语义循环" in (ctx.last_error or ""), (
        f"硬杀文案应含'语义循环', 实际 last_error={ctx.last_error!r}")
    assert hook is not None and hook.jump_to == "end", (
        f"Layer 6b 硬杀应 jump_to=end, 实际 {getattr(hook, 'jump_to', None)!r}")


@pytest.mark.asyncio
async def test_incremental_warn_only_until_threshold(tmp_path):
    """对照: 到告警线 (3 次) 时只告警不硬杀, 不能抢跑。"""
    proj = tmp_path / "proj2"
    proj.mkdir()
    target = proj / "f0.py"
    target.write_text("# module\n", encoding="utf-8")
    cmd = f"find {proj} -name '*.py'"
    same_out = "固定输出\n"

    mw = LoopDetectionMiddleware()
    ctx = _ctx()

    for _ in range(4):  # 第 4 轮扫描后 shell_count=3/read_count=3
        ctx._pending_tool_calls = [
            {"function": {"name": "execute_shell", "arguments": json.dumps({"command": cmd})}},
            {"function": {"name": "read_file", "arguments": json.dumps({"path": str(target)})}},
        ]
        await mw.on_plan_check(ctx)
        if ctx.interrupted:
            break
        ctx.tool_results.append(_shell_result(cmd, same_out))
        ctx.tool_results.append(_read_result(target, "# module\n真实内容"))
        ctx._pending_tool_calls = []

    state = mw._semantic_loop_states.get(str(proj)) or {}
    assert state.get("shell_count") == 3, f"计数应为 3, 实际 {state}"
    assert ctx.interrupted is False, (
        f"刚到告警线 (3 次) 不应硬杀, 实际 {ctx.interrupted_reason!r}")
    assert any("语义循环" in w for w in ctx.warnings), "应发出语义循环告警"
