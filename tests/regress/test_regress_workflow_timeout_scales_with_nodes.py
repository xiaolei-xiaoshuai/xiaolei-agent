"""回归: workflow 总超时必须跟着节点数走，不能固定 1200s 把正常编排砍死。

## 现场（2026-10-28 逐 pattern 真机，⑧ 多方案 Tournament run 1793185796）

脚本生成成功、是真多 agent DAG，节点也真的跑起来了：

    analyze_current
      → plan_minimal / plan_refactor / plan_rewrite（三个方案并行，全部 deliverable_complete）
        → 对比评分 → /tmp/pat8/best.md

但整条编排被砍在固定上限上：

    run: 1793185796_JS_Workflow.json | success: False | elapsed: 1200.06
    error: Timeout after 1200s
    agent_graph.nodes: []          ← 连已跑完节点的记录都没留下
    /tmp/pat8/: 不存在              ← 一个产物都没有

`WorkflowConfig.timeout` 是硬编码 1200s，`agent_timeout` 却是 600s/节点 ——
**5 个节点串行就可能超过 1200s**（本机 LLM 单次调用 80~140s，一个节点多轮就是 3~5 分钟）。
⑩ 那次（909s 单 agent 超时）也是同一量级。结果：正常编排被砍、外层还 failover 重派一次
（MCP 重连日志可见），双倍烧额度、产物零落盘。

## 修法

`ClaudeCodeWorkflow._effective_timeout(script)`：
  - 按脚本里 `agent(` 出现次数粗估节点数 n；
  - 总上限 = max(1200, agent_timeout × ceil(n/2))（一半并行是常见结构），封顶 3600；
  - `XIAOLEI_WORKFLOW_TIMEOUT` 显式设值则直接用它（运维兜底）。
守卫只锁"跟着节点数走 + 可覆盖 + 有封顶"，不锁具体常数。
"""
import os
from pathlib import Path

import pytest

from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig

_SRC = Path(__file__).resolve().parents[2] / "core" / "multi_agent_v2" / "workflow" / "js_workflow.py"


def _script(n_agents: int) -> str:
    calls = "\n".join(
        f'  await agent(`写 /tmp/x/a{i}_报告.md`, {{ label: "a{i}" }})' for i in range(n_agents)
    )
    return (
        'export const meta = { name: "t", phases: [] }\n'
        "export default async function () {\n" + calls + "\n}\n"
    )


def test_single_node_keeps_floor():
    wf = ClaudeCodeWorkflow(WorkflowConfig(timeout=1200, agent_timeout=600))
    assert wf._effective_timeout(_script(1)) >= 1200


def test_many_nodes_scale_up():
    wf = ClaudeCodeWorkflow(WorkflowConfig(timeout=1200, agent_timeout=600))
    five = wf._effective_timeout(_script(5))
    ten = wf._effective_timeout(_script(10))
    assert five > 1200, "5 节点编排不该被 1200s 砍死（run 1793185796 回归）"
    assert ten >= five, "节点越多总上限必须越宽"


def test_capped():
    wf = ClaudeCodeWorkflow(WorkflowConfig(timeout=1200, agent_timeout=600))
    assert wf._effective_timeout(_script(50)) <= 3600


def test_env_override(monkeypatch):
    monkeypatch.setenv("XIAOLEI_WORKFLOW_TIMEOUT", "2400")
    wf = ClaudeCodeWorkflow(WorkflowConfig(timeout=1200, agent_timeout=600))
    assert wf._effective_timeout(_script(3)) == 2400


def test_run_uses_effective_timeout_not_raw_config():
    """执行路径必须用算出来的上限，否则等于没修。"""
    src = _SRC.read_text(encoding="utf-8")
    assert "_effective_timeout(" in src
    assert "timeout=self.config.timeout" not in src, (
        "run() 还在用裸 config.timeout → 固定 1200s 砍死多节点编排"
    )


def test_explicit_non_default_timeout_is_respected(monkeypatch):
    """调用方显式设了非默认上限（测试 timeout=2 验超时）→ 不许被伸缩覆盖。

    回归: 加伸缩后 tests/v2/test_real_scenarios.py::test_edge_workflow_timeout
    （WorkflowConfig(timeout=2) 期望超时）变成 600s 不超时 → 直接挂。
    """
    monkeypatch.delenv("XIAOLEI_WORKFLOW_TIMEOUT", raising=False)
    wf = ClaudeCodeWorkflow(WorkflowConfig(timeout=2, agent_timeout=600))
    assert wf._effective_timeout(_script(5)) == 2


def test_serial_pipeline_of_four_gets_more_than_1200():
    """⑦ 真机 run 1793197028: 4 节点串行（设计→审查→修订→落盘），
    ceil(n/2) 只给 1200s → 撞满上限只写出设计文档。全串行估法必须给足。"""
    wf = ClaudeCodeWorkflow(WorkflowConfig(timeout=1200, agent_timeout=600))
    assert wf._effective_timeout(_script(4)) >= 2400
