"""回归: 编排超时后的清理必须有界 —— 不许"设 30 分钟上限、实际等 50 分钟"。

## 现场（2026-10-28 逐 pattern 真机，⑧ 三跑 run 1793193176）

    1793193176_JS_Workflow.json | success: False | elapsed: 3050.71
    error: Timeout after 1800s

超时**准点触发**了（1800s），但函数 3050s 才返回 —— 多出来的 ~21 分钟全耗在
超时后的清理：桥接层派出的子代理任务会吞掉 `CancelledError`（run_react 为了
"消息边界优雅停步"故意捕获），旧代码 `await asyncio.gather(*self._ipc_tasks,
return_exceptions=True)` 于是永远等不到它们结束。

用户体感：设了 30 分钟上限，实际等了 50 分钟；而且这段时间里子代理还在继续
派活（日志 21:02 还有 MCP 重连 = 新 agent 启动）。

## 修法

`_cancel_tasks_bounded(tasks, timeout)`：cancel → `asyncio.wait(timeout=...)`，
到点就走，残留任务交给事件循环回收；`process.wait()` 也加 10s 上限。
"""
import asyncio
import time

from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig


def _stubborn_task():
    """模拟子代理任务：吞掉 CancelledError 继续跑（真实 run_react 行为）。"""

    async def _run():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            # 吞掉取消，继续"优雅收尾"——真实子代理就是这么挂住的
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                pass

    return asyncio.create_task(_run())


def test_bounded_cancel_returns_promptly():
    async def _main():
        wf = ClaudeCodeWorkflow(WorkflowConfig())
        tasks = [_stubborn_task() for _ in range(3)]
        t0 = time.time()
        await wf._cancel_tasks_bounded(tasks, timeout=1.0)
        return time.time() - t0

    took = asyncio.run(_main())
    assert took < 5, f"吞掉 CancelledError 的任务把清理挂住了: {took:.1f}s"


def test_bounded_cancel_handles_empty_and_none():
    async def _main():
        wf = ClaudeCodeWorkflow(WorkflowConfig())
        await wf._cancel_tasks_bounded([], timeout=1.0)
        await wf._cancel_tasks_bounded([None], timeout=1.0)

    asyncio.run(_main())


def test_timeout_branch_uses_bounded_cleanup():
    """源码级: 超时分支不许再用无界 gather 等 ipc 任务。"""
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2]
        / "core" / "multi_agent_v2" / "workflow" / "js_workflow.py"
    ).read_text(encoding="utf-8")
    assert "_cancel_tasks_bounded" in src
    _branch = src.split("except asyncio.TimeoutError:", 1)[1].split("return WorkflowResult(", 1)[0]
    assert "asyncio.gather" not in _branch, (
        "超时分支还在用无界 gather → 吞掉 CancelledError 的子代理会把收尾挂死"
    )
    assert "_cancel_tasks_bounded" in _branch
