"""回归守卫: "声明完成但无交付物" 续轮提示不得因 ctx.plan 为 None 崩溃 (2026-10-21).

## 现场 (probe_spawn.log 10:21:19 / xl_e2e3.log)

```
Subagent [e6edac5816b2] 异常: 'NoneType' object is not iterable, 保留 partial rounds=1
```

断点里的 traceback 指向 `react_core.run_react` 的 goal-round 续轮文案：

```python
f"- 当前步骤: {next((s.description[:60] for s in ctx.plan if s.status == 'pending'), '无')}..."
                                                      ^^^^^^^^
TypeError: 'NoneType' object is not iterable
```

子代理是**纯 ReAct 模式**（`ctx.plan is None`）。它一旦走到
"模型声称完成 → 没有交付物证据 → 注入续轮指令" 这条路径就直接崩，
spawn 只记成"子代理异常"、断点停在 rounds=1（e2e3 里 2 个子代理 + 探针 1 个全这样死）。

## 修法

把"当前步骤"文案抽成 `_goal_round_plan_hint(ctx)`：
- `ctx.plan` 为 None / 空 → 返回 `"无"`；
- 有 plan → 第一个 pending 步骤 +（可选）`_done_count` 指向的步骤；
- 任何异常都退化为 `"无"`（这段只是提示文案，绝不能崩掉整个子代理）。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.multi_agent_v2.agents.react_core import _goal_round_plan_hint


def _step(desc, status="pending"):
    return SimpleNamespace(description=desc, status=status)


def test_none_plan_returns_placeholder():
    """纯 ReAct 子代理 (plan=None) → 不崩, 返回 '无'。"""
    ctx = SimpleNamespace(plan=None)
    assert _goal_round_plan_hint(ctx) == "无"


def test_empty_and_missing_plan_safe():
    assert _goal_round_plan_hint(SimpleNamespace(plan=[])) == "无"
    assert _goal_round_plan_hint(SimpleNamespace()) == "无"


def test_first_pending_step_reported():
    ctx = SimpleNamespace(plan=[_step("读配置", "done"), _step("写报告")])
    assert _goal_round_plan_hint(ctx) == "写报告"


def test_done_count_step_appended():
    ctx = SimpleNamespace(plan=[_step("读配置", "done"), _step("写报告")], _done_count=1)
    # pending 是"写报告", _done_count 指向同一项 → 不重复拼接
    assert _goal_round_plan_hint(ctx) == "写报告"

    ctx2 = SimpleNamespace(plan=[_step("读配置", "done"), _step("写报告")], _done_count=0)
    assert _goal_round_plan_hint(ctx2) == "写报告; 读配置"


def test_done_count_out_of_range_does_not_crash():
    ctx = SimpleNamespace(plan=[_step("读配置", "done")], _done_count=99)
    assert _goal_round_plan_hint(ctx) == "无"


def test_broken_step_object_does_not_crash():
    """plan 里混进怪对象也不能把子代理整死。"""
    ctx = SimpleNamespace(plan=[object()])
    assert isinstance(_goal_round_plan_hint(ctx), str)
