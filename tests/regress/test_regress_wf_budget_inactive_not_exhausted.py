# tests/regress/test_regress_wf_budget_inactive_not_exhausted.py
"""回归: 「预算未启用」被当成「预算耗尽」—— 一次 IPC 都不许发

## 现场（2026-11-05，跑全量 `scripts/run_tests.sh` 时暴露）

`.venv` 的 Python 3.13 下 52 个测试文件全红，第一根因是 `orchestrator.py` 的
前向引用注解（`_attach_three_way_diagnosis(ar: AgentResult)` 在 `AgentResult`
定义之前，3.13 在 def 时立即求值注解 → import 就 NameError）。修掉之后露出第二根因：

```
test_regress_agent_timeout_floor_and_error_surface.py
  WARNING Agent [verify] 预算耗尽 (XIAOLEI_WF_AGENT_BUDGET) → 停发新调用
  KeyError: 'timeout'    # 假 agent 压根没被调用, opts 没捕获到
```

`exec_context._WfBudget` 用 `budget_remaining == 0` 同时表示两件事：
  · **没启用预算**（`_WF_BUDGET` 初值 0 / `reset_budget(0)`）；
  · **预算已经吃光**（`reset_budget(N)` 之后连吃 N 次）。
`js_workflow._handle_ipc` 的守卫只看后者语义：

```python
if _exec_ctx.agent_budget() > 0 and _exec_ctx.budget_remaining() == 0:
    → 回 error "Workflow agent budget exhausted"
```

于是任何**没走 `run()` 入口**（因此没调 `reset_budget`）的 IPC 调用 —— 单测直接驱动
`_handle_ipc`、以及将来任何进程内复用 —— 都会被判成「预算耗尽」，一个 agent 都不发。

## 修法

`_WfBudget` 增 `_budget_active` 标记（`reset(budget>0)` 才为真），新增
`budget_exhausted()`：`active and remaining <= 0`。`js_workflow` 守卫改用它。
`budget_remaining == 0` 的旧语义（未启用/无限）保持不变，既有守卫无需迁移。

## 红线（本文件断言）

  · 全新进程（未 reset）IPC 调用必须发给 agent，不得回 budget exhausted；
  · `reset_budget(0)` 之后同样不拦（0 = 关预算，纯 cap 模式）；
  · `reset_budget(2)` 吃 2 次后 `budget_exhausted()` 为真，第 3 个调用被拦
    （原语义不许退化）；
  · `reset_budget(2)` 吃 1 次仍可发第 2 个；
  · 耗尽只在「本 run 启用了预算」时成立（跨 run 不会残留判死）。
"""
import asyncio
import json

import pytest

import core.multi_agent_v2.orchestration.exec_context as ecc


class _Q:
    def __init__(self):
        self.items = []

    async def put(self, item):
        self.items.append(item)


class _FakeResult:
    def __init__(self):
        self.success = True
        self.output = "ok"
        self.error = None
        self.diagnostic = None
        self.exit_reason = "deliverable_complete"
        self.execution_time = 0.1
        self.agent_id = "ex_fake"
        self.metadata = {}
        self.artifacts = {}


def _run_ipc(monkeypatch):
    """跑一次 agent IPC, 返回 (假 agent 是否被调用, IPC 响应 dict)。"""
    import core.multi_agent_v2.workflow.js_workflow as jw

    called = {"n": 0}

    async def _fake_agent(prompt, opts=None, **kw):
        called["n"] += 1
        return _FakeResult()

    monkeypatch.setattr(jw, "py_agent", _fake_agent)
    runner = jw.ClaudeCodeWorkflow()
    q = _Q()

    async def main():
        await runner._handle_ipc(
            {"id": 1, "type": "agent", "data": {"prompt": "do it", "opts": {}}},
            q,
        )

    asyncio.run(main())
    assert q.items, "IPC 没有回写响应"
    return called["n"], q.items[0]


@pytest.fixture(autouse=True)
def _clean_budget():
    ecc.reset_budget(0)
    yield
    ecc.reset_budget(0)


# ── 纯函数语义 ─────────────────────────────────────────────────────────

def test_fresh_budget_not_exhausted():
    """未启用（remaining=0）≠ 耗尽。"""
    assert ecc.budget_remaining() == 0
    assert ecc.budget_exhausted() is False


def test_reset_zero_disables_and_not_exhausted():
    ecc.reset_budget(0)
    assert ecc.budget_exhausted() is False


def test_enabled_budget_exhausts_after_consume():
    ecc.reset_budget(2)
    assert ecc.budget_exhausted() is False
    ecc.budget_consume()
    assert ecc.budget_exhausted() is False
    ecc.budget_consume()
    assert ecc.budget_exhausted() is True  # 原语义（耗尽停发）不许退化


# ── 端到端: IPC 不被误拦 ────────────────────────────────────────────────

def test_ipc_allowed_when_budget_never_enabled(monkeypatch):
    """全新进程（没走过 run()/reset_budget）→ IPC 必须发出, 不许回预算耗尽。"""
    n, resp = _run_ipc(monkeypatch)
    assert n == 1, f"agent 没被调用: {resp}"
    assert resp.get("exit_reason") != "agent_budget_exhausted", resp


def test_ipc_allowed_when_budget_zero(monkeypatch):
    """`reset_budget(0)` = 关预算 → 照发。"""
    ecc.reset_budget(0)
    n, resp = _run_ipc(monkeypatch)
    assert n == 1, resp
    assert resp.get("exit_reason") != "agent_budget_exhausted", resp


def test_ipc_blocked_when_budget_really_exhausted(monkeypatch):
    """真耗尽 → 第 3 个调用被拦（回滚保护: 不能把预算闸整个废掉）。"""
    ecc.reset_budget(2)
    ecc.budget_consume()
    ecc.budget_consume()
    assert ecc.budget_exhausted() is True
    n, resp = _run_ipc(monkeypatch)
    assert n == 0, f"预算耗尽后仍然发了 agent 调用: {resp}"
    assert resp.get("exit_reason") == "agent_budget_exhausted", resp


def test_ipc_allowed_with_budget_left(monkeypatch):
    ecc.reset_budget(2)
    ecc.budget_consume()
    n, resp = _run_ipc(monkeypatch)
    assert n == 1, resp
    assert resp.get("exit_reason") != "agent_budget_exhausted", resp
