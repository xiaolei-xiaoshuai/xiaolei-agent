"""回归守卫: 人类等待记账按会话隔离 + 机器预算单调消耗(绝对上限)。

## 背景 (2026-10-24 二轮自查, 我给上一轮修复找的茬)

上一轮把"等人类点权限"的时间从工具超时预算里剔除, 实现是:

    _HUMAN_WAIT_TOTAL = 0.0          # 进程全局单值
    ...
    if waited > seen + EPS:
        seen = waited
        remaining = timeout          # ← 预算"重置"

两个真缺陷:

1. **跨任务串扰**: 记账是全局单值。B 会话关掉权限弹窗, 会让 A 会话正在跑的工具
   计时复位 → 一个真卡死的工具被反复续命。
2. **没有绝对上限**: 每次人类等待增长都 `remaining = timeout`, 机器时间可以无限续
   (弹 N 次框 = N 倍预算)。

## 新契约

1. 记账按会话分桶 (`human_wait_scope`: `_session_id` → 会话 id, 否则 `_global`);
   别的会话的等待**不得**影响本会话的工具预算。
2. 机器预算**单调扣减**: `remaining = timeout - 已用机器时间`。人类等待只被减掉,
   不会把花掉的机器时间还回来 ⇒ 总机器时间恒 ≤ 一次 `timeout` (绝对上限)。
3. 人类等待仍然不计入预算 (上一轮的核心语义不许回退)。
"""
import asyncio
import time

import pytest

from core.multi_agent_v2.agents.tool_executor import await_excluding_human_wait
from core.multi_agent_v2.tools import permission_gate
from core.multi_agent_v2.tools.permission_gate import (
    _note_human_wait,
    check_tool_permission,
    human_wait_scope,
    human_wait_total,
)
from core.services.clarification_service import get_clarification_service


class _Ctx:
    _session_id = "regress-scope-a"
    session_id = "regress-scope-a"


def test_scope_prefers_session_id():
    assert human_wait_scope({"command": "ls"}, _Ctx()) == "regress-scope-a"
    assert human_wait_scope({}, None) == "_global"
    # 参数里的 _session_id 优先 (执行器注入的就是这个)
    assert human_wait_scope({"_session_id": "arg-sid"}, _Ctx()) == "arg-sid"


def test_other_session_wait_is_invisible_to_me():
    """别的会话记账 → 本会话读数不变 (旧的全局单值做不到)。"""
    before_a = human_wait_total("regress-scope-a")
    before_b = human_wait_total("regress-scope-b")
    _note_human_wait(0.5, "regress-scope-b")
    assert human_wait_total("regress-scope-a") == before_a
    assert human_wait_total("regress-scope-b") >= before_b + 0.5


@pytest.mark.asyncio
async def test_gate_records_into_ctx_scope():
    """权限闸必须把等待记到 ctx 的会话桶, 而不是全局桶。"""
    svc = get_clarification_service()

    async def slow_allow(_q):
        time.sleep(0.15)
        return "allow"

    svc.set_permission_ask_callback(slow_allow, requires_tty=False)
    scope = "regress-gate-scope"
    ctx = type("C", (), {"_session_id": scope, "session_id": scope})()
    before = human_wait_total(scope)
    before_global = human_wait_total("_global")
    out = await check_tool_permission("execute_shell", {"command": "python3 -c pass"}, ctx)
    assert out.allowed is True
    assert human_wait_total(scope) - before >= 0.15, "等待必须记到会话桶"
    assert human_wait_total("_global") == before_global, "不该落到全局桶"


@pytest.mark.asyncio
async def test_foreign_scope_wait_does_not_extend_my_timeout(monkeypatch):
    """别会话在疯狂弹窗, 本会话的真·慢工具仍然必须按时超时 (串扰回归)。"""
    stopped = {"v": False}

    async def noise():
        while not stopped["v"]:
            _note_human_wait(0.3, "regress-other-session")
            await asyncio.sleep(0.02)

    noisy = asyncio.create_task(noise())

    async def slow():
        await asyncio.sleep(3.0)
        return "never"

    t0 = time.monotonic()
    try:
        with pytest.raises(asyncio.TimeoutError):
            await await_excluding_human_wait(slow(), 0.15, scope="regress-mine")
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5, f"别会话的等待给本任务续命了: {elapsed:.2f}s"
    finally:
        stopped["v"] = True
        await noisy


@pytest.mark.asyncio
async def test_machine_budget_is_absolute_cap(monkeypatch):
    """同一会话反复有人等弹窗 → 机器时间仍不得越过一次 timeout (旧实现会无限续)。"""
    clock = {"v": 0.0}
    monkeypatch.setattr(permission_gate, "human_wait_total",
                        lambda scope="_global": clock["v"])

    async def slow_with_popups():
        # 每 20ms 一次"弹窗结束"(人类等待增长), 工具本身永远不返回
        for _ in range(200):
            time.sleep(0.02)
            clock["v"] += 0.02
            await asyncio.sleep(0.02)

    t0 = time.monotonic()
    with pytest.raises(asyncio.TimeoutError):
        await await_excluding_human_wait(slow_with_popups(), 0.1)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.2, (
        f"人类等待把机器预算无限续上了: {elapsed:.2f}s (旧实现会一直续到任务结束)"
    )
