"""回归守卫: Layer 6a「无进展读」不许被 pending 与结果各记一次 (2026-10-21).

## 现场 (xl_final.log, 2026-10-20 晚)

真实运行里子代理只读了 `config.yaml` 几遍，日志却打出：

```
LOOP_CHECK: read_file 'config.yaml' no-progress count=5
Subagent [...] middleware_kill_plan 硬杀
```

## 根因: 同一次读被记两次

`on_plan_check` 在 **LLM 产出 tool_calls 之后、工具执行之前** 被调用：

- 那时 `ctx._pending_tool_calls` 里就是这次 `read_file` → Layer 6a 末尾的
  "pending 读取" 循环给它 `+1`；
- 工具执行完，下一轮 `on_plan_check` 扫 `ctx.tool_results` 看到同一次读的
  结果，如果无进展（只回收据 / 读失败）又 `+1`。

→ 一次真读 = 计数 2；三次无进展读就撞 `hard@5`，分析型子代理被
`middleware_kill_plan` 误杀。

## 修法

pending 阶段记的 +1 视为**暂记**（`_pending_read_access`），结果落账时先用
`_consume_provisional_read()` 退回那 1 次，再按结果判定 → 每一次读恰好记 1。
另外压缩导致 `_read_scan_offset` 归零重扫时，按结果对象的 id 去重，防止二次入账。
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

BARE_RECEIPT = "[已读] 'config.yaml' 内容已在上下文中（已读 3 次）。"


def _ctx():
    ctx = RunContext("分析项目并返回报告")
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    return ctx


def _pending(path):
    return [{"function": {"name": "read_file",
                          "arguments": json.dumps({"path": str(path)})}}]


def _result(path, text, ok=True):
    r = {"tool_call": {"name": "read_file", "arguments": {"path": str(path)}},
         "success": ok}
    if ok:
        r["result"] = text
    else:
        r["error"] = text
    return r


@pytest.mark.asyncio
async def test_three_no_progress_reads_count_three_not_six(tmp_path):
    """3 次无进展读 → 计数恰好 3（不是 6），只软警告、不硬杀。"""
    p = tmp_path / "config.yaml"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    for _ in range(3):
        ctx._pending_tool_calls = _pending(p)
        hook = await mw.on_plan_check(ctx)
        assert not ctx.interrupted, f"3 次无进展读不该被杀: {ctx.last_error!r}"
        assert hook is None or hook.jump_to != "end"
        ctx.tool_results.append(_result(p, BARE_RECEIPT))
        ctx._pending_tool_calls = []

    key = str(p)
    # 3 次读 = 2 次已落账（各 +1）+ 最后 1 次仍是 pending 暂记 → 合计 3（不是 6）
    assert mw._read_file_paths.get(key) == 3, (
        f"同一次读被重复计数: {mw._read_file_paths}")
    assert mw._pending_read_access.get(key) == 1, (
        f"最后一次读的暂记应恰好 1: {mw._pending_read_access}")
    assert any("同文件循环" in str(w) for w in ctx.warnings), "第 3 次应给软警告"


@pytest.mark.asyncio
async def test_five_no_progress_reads_still_hard_killed(tmp_path):
    """连着 5 次只回收据 → 仍必须硬杀（反循环语义不回归）。"""
    p = tmp_path / "config.yaml"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    killed = False
    for _ in range(7):
        ctx._pending_tool_calls = _pending(p)
        hook = await mw.on_plan_check(ctx)
        if ctx.interrupted or (hook and hook.jump_to == "end"):
            killed = True
            break
        ctx.tool_results.append(_result(p, BARE_RECEIPT))
        ctx._pending_tool_calls = []
    assert killed, f"只给收据的死循环必须仍被硬杀: counts={mw._read_file_paths}"
    assert mw._read_file_paths.get(str(p)) == 5


@pytest.mark.asyncio
async def test_rescan_after_compaction_does_not_double_count(tmp_path):
    """上下文压缩把 tool_results 截短 → offset 归零重扫，同一条结果不得二次入账。"""
    p = tmp_path / "config.yaml"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()

    read1 = _result(p, BARE_RECEIPT)
    ctx._pending_tool_calls = _pending(p)
    await mw.on_plan_check(ctx)
    ctx.tool_results.append(read1)
    ctx._pending_tool_calls = []

    # 第二轮: 再读一次，结果为读失败
    read2 = _result(p, "文件不存在", ok=False)
    ctx._pending_tool_calls = _pending(p)
    await mw.on_plan_check(ctx)
    ctx.tool_results.append(read2)
    ctx._pending_tool_calls = []

    key = str(p)
    assert mw._read_file_paths.get(key) == 2, mw._read_file_paths

    # 模拟压缩: 历史被裁到只剩 1 条（len < offset → 下轮 offset 归零重扫）
    ctx.tool_results = [read2]
    ctx._pending_tool_calls = []
    await mw.on_plan_check(ctx)
    assert mw._read_file_paths.get(key) == 2, (
        f"重扫把已入账结果又记了一遍: {mw._read_file_paths}")

    # 重扫之后新读一次 → 只 +1
    read3 = _result(p, BARE_RECEIPT)
    ctx._pending_tool_calls = _pending(p)
    await mw.on_plan_check(ctx)
    ctx.tool_results.append(read3)
    ctx._pending_tool_calls = []
    assert mw._read_file_paths.get(key) == 3, mw._read_file_paths


@pytest.mark.asyncio
async def test_progress_read_resets_after_provisional_consumed(tmp_path):
    """有进展读（附全文）→ 暂记退回且计数清零，不残留。"""
    p = tmp_path / "README.md"
    mw = LoopDetectionMiddleware()
    ctx = _ctx()
    full = "[已读] 'README.md' 内容未变化（已附全文）：\n# 正文"
    for _ in range(4):
        ctx._pending_tool_calls = _pending(p)
        await mw.on_plan_check(ctx)
        ctx.tool_results.append(_result(p, full))
        ctx._pending_tool_calls = []
    # 前 3 次落账时都 pop 清零；第 4 次还没被扫描 → 只剩它那 1 份暂记
    assert mw._read_file_paths.get(str(p), 0) == 1, mw._read_file_paths
    assert mw._pending_read_access.get(str(p), 0) == 1, mw._pending_read_access
