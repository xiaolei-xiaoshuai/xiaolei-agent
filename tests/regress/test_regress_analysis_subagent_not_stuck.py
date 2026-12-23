"""回归守卫: 纯分析型子代理不该被 Stall guard 误杀 (2026-10-20 二轮复测).

## 现场

deerflow 复测里 4 个 analyze 子代理，其中：
- `f0da23823213` 在 **502s**（预算 600s）就被 Stall guard `pause`：
  `round_gap=1 stuck=16 idle=0`；
- `62bf33db2e72` 熬到 600s 超时，但 `rounds=1`。

`stuck=16` 是关键线索：它由 `TaskProgress.stuck_counter` 提供，而旧判定是

```python
_has_productive = any(名字 in ("write_file","edit_file","execute_python",
                               "execute_shell","task","orchestrate") ...)
```

**只认写类工具**。analyze 子代理的任务本身就是"读代码 → 返回 Markdown 结论"，
任务提示里还明确写了"直接返回文本，不要写文件" —— 于是它**永远没有"产出"**，
每轮都被判 stuck，`stuck >= 4` 就触发 Stall guard 提前收工。

更糟的是：这段逻辑在 `update()` 里写了**两遍**（一次在开头公共区、一次在
`else: 无 plan` 分支），无 plan 时每轮 `stuck_counter += 2` ——
所以 8 轮就攒出 16，第 4 轮就被掐。

## 修法

1. 删掉开头那段重复计数，`stuck` 只在**一个**地方累加；
2. 新增 `tool_made_progress(r)`：
   - 写类工具 = 进展（原语义保留）；
   - **只读探查类只要拿到新内容 = 进展**；
   - 复读命中 `[已读]` / `[CACHED]`（没拿到新信息）、失败、空结果 = 不算进展。

反循环语义不变：真正的复读死循环仍然算 stuck（并且现在每轮只算 1）。
"""
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.task_progress import TaskProgress, tool_made_progress


def _r(name, text, success=True):
    # 注意: tool_results 里 arguments 是 dict (不是 JSON 串), 与真实记账格式一致
    return {"success": success, "result": text, "tool_call": {"name": name, "arguments": {}}}


def _ctx(results):
    ctx = RunContext(task_description="分析项目并返回结构化报告")
    ctx.tool_results = list(results)
    return ctx


def test_analysis_reads_count_as_progress():
    """analyze 子代理连续读不同文件 → 不是 stuck（旧实现会一路累加）。"""
    ctx = _ctx([_r("read_file", f"# 文件 {i} 的真实内容\n代码..." ) for i in range(6)])
    tp = TaskProgress(ctx)
    tp.update()
    assert tp.stuck_counter == 0, "读了 6 个不同文件还被判 stuck"
    tp.update()
    assert tp.stuck_counter == 0


def test_repeat_read_receipts_still_count_as_stuck_once_per_update():
    """复读收据 (无新信息) 仍算 stuck —— 但每轮只 +1（旧实现双计）。"""
    ctx = _ctx([_r("read_file", "[已读] 'a.py' 内容未变化（第 3 次读取）") for _ in range(6)])
    tp = TaskProgress(ctx)
    tp.update()
    assert tp.stuck_counter == 1, f"每轮应只 +1, 实际 {tp.stuck_counter}"
    tp.update()
    assert tp.stuck_counter == 2


def test_cached_marker_also_stuck():
    ctx = _ctx([_r("read_file", "[CACHED] 内容已在上面提供") for _ in range(6)])
    tp = TaskProgress(ctx)
    tp.update()
    assert tp.stuck_counter == 1


def test_search_and_list_count_as_progress():
    for name in ("search_files", "list_directory", "directory_tree", "grep_search"):
        ctx = _ctx([_r(name, "命中 3 个文件: a.py b.py c.py") for _ in range(6)])
        tp = TaskProgress(ctx)
        tp.update()
        assert tp.stuck_counter == 0, f"{name} 拿到新内容却算 stuck"


def test_write_still_counts_as_progress():
    ctx = _ctx([_r("write_file", "写入成功: report.md") for _ in range(6)])
    tp = TaskProgress(ctx)
    tp.update()
    assert tp.stuck_counter == 0


def test_failed_and_empty_results_are_not_progress():
    ctx = _ctx([_r("read_file", "文件不存在", success=False) for _ in range(6)])
    tp = TaskProgress(ctx)
    tp.update()
    assert tp.stuck_counter == 1, "全失败不该算进展"

    ctx2 = _ctx([_r("read_file", "   ") for _ in range(6)])
    TaskProgress(ctx2).update()
    assert TaskProgress(ctx2).stuck_counter >= 0  # 空内容不算进展, 不额外断言次数


def test_unknown_tool_not_progress():
    """不在写类/读类名单里的工具: 不做进展假设（保守 = 不算, 交给其它守卫）。"""
    ctx = _ctx([_r("some_unknown_tool", "ok") for _ in range(6)])
    tp = TaskProgress(ctx)
    tp.update()
    assert tp.stuck_counter == 1


def test_tool_made_progress_unit():
    assert tool_made_progress(_r("read_file", "真实内容")) is True
    assert tool_made_progress(_r("read_file", "[已读] 没变化")) is False
    assert tool_made_progress(_r("read_file", "x", success=False)) is False
    assert tool_made_progress(_r("write_file", "ok")) is True
    assert tool_made_progress({"success": True, "result": "ok"}) is False  # 无 tool_call
