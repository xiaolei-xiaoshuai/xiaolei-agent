"""守卫: per-provider FIFO 请求队列 (2026-10-20)。

## 为什么要有这个

旧实现 (`llm_backend.provider_inflight`) 是"计数 + 轮询抢位": 谁抢到算谁的,
不保证先来后到。实测最挤的 10 秒里塞了 22 次失败 —— 请求同时涌向同一个
provider, 等于自己把自己限死。

## 这个队列负责什么

- 同 provider 先来后到 (FIFO), 高优先级可以插队 (留给主代理);
- **排队到点 fail-open**: 削峰可以失效, 但绝不把"排队"变成"卡死";
- **可取消**: 调用方被取消 (Esc / 子代理超时) 就把票摘掉, 否则"幽灵请求"
  还会发出去烧额度;
- **不绑事件循环**: 这是本仓库踩过的坑 —— 模块级 `asyncio.Semaphore` /
  `asyncio.Queue` 第二次 `asyncio.run()` 直接 RuntimeError。
"""

import asyncio

import pytest

from core.engine import provider_health as ph


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setenv("XIAOLEI_PROVIDER_QUEUE", "1")
    monkeypatch.setenv("XIAOLEI_PROVIDER_QUEUE_PATIENCE", "5")
    ph.reset_all()
    yield
    ph.reset_all()


async def _hog(provider: str, release: asyncio.Event):
    """占住槽位, 直到 release 被 set。"""
    async with ph.provider_queue_slot(provider):
        await release.wait()


@pytest.mark.asyncio
async def test_fifo_order():
    """先来后到: 3 个等待者按入队顺序拿到槽位。"""
    gate = ph.GATE
    order = []
    release = asyncio.Event()
    hog = asyncio.create_task(_hog("agnes", release))
    await asyncio.sleep(0.05)                      # 让 hog 先占住唯一槽位
    assert gate.depth("agnes") == 0

    async def waiter(tag):
        async with ph.provider_queue_slot("agnes") as holds:
            assert holds is True
            order.append(tag)
            await asyncio.sleep(0.02)              # 占槽一小会儿再交给下一个

    tasks = []
    for i in range(3):
        tasks.append(asyncio.create_task(waiter(i)))
        await asyncio.sleep(0.01)                  # 确保入队顺序确定
    assert gate.depth("agnes") == 3, "三个等待者都该在队里"

    release.set()                                  # 放行 → 一个一个授予
    await asyncio.wait_for(asyncio.gather(hog, *tasks), timeout=5)
    assert order == [0, 1, 2], f"没有先来后到: {order}"


@pytest.mark.asyncio
async def test_priority_can_jump_queue():
    """高优先级 (主代理) 可以插到普通请求前面。"""
    gate = ph.GATE
    order = []
    release = asyncio.Event()
    hog = asyncio.create_task(_hog("agnes", release))
    await asyncio.sleep(0.05)

    def _waiter(tag, prio):
        async def _run():
            async with ph.provider_queue_slot("agnes", priority=prio) as holds:
                assert holds is True
                order.append(tag)
                await asyncio.sleep(0.02)
        return asyncio.create_task(_run())

    low = _waiter("low", 0)
    await asyncio.sleep(0.01)
    high = _waiter("high", 10)
    await asyncio.sleep(0.01)
    release.set()
    await asyncio.gather(hog, low, high)
    assert order == ["high", "low"], f"优先级失效: {order}"


@pytest.mark.asyncio
async def test_cancel_does_not_leave_ghost_request():
    """等待中被取消 → 票要摘掉, 不能等槽位空出来再把幽灵请求放出去。"""
    release = asyncio.Event()
    hog = asyncio.create_task(_hog("agnes", release))
    await asyncio.sleep(0.05)

    waiter = asyncio.create_task(_hog("agnes", asyncio.Event()))
    await asyncio.sleep(0.05)
    assert ph.GATE.depth("agnes") == 1

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert ph.GATE.depth("agnes") == 0, "取消后票必须摘掉"
    assert ph.GATE.snapshot()["cancelled"] == 1

    release.set()
    await hog


@pytest.mark.asyncio
async def test_patience_fail_open(monkeypatch):
    """排队到点 → 放行 (返回 False, 不占槽), 绝不把排队变成卡死。"""
    monkeypatch.setenv("XIAOLEI_PROVIDER_QUEUE_PATIENCE", "0.05")
    release = asyncio.Event()
    hog = asyncio.create_task(_hog("agnes", release))
    await asyncio.sleep(0.05)

    holds = await ph.GATE.acquire("agnes")
    assert holds is False, "到点必须 fail-open 放行"
    assert ph.GATE.depth("agnes") == 0
    assert ph.GATE.snapshot()["overflow"] == 1

    release.set()
    await hog


@pytest.mark.asyncio
async def test_limit_zero_disables_queue(monkeypatch):
    monkeypatch.setenv("XIAOLEI_PROVIDER_QUEUE", "0")
    async with ph.provider_queue_slot("agnes") as holds:
        assert holds is False, "闸门关闭时不该占槽"
    assert ph.GATE.snapshot()["active"] == {}


@pytest.mark.asyncio
async def test_slot_released_on_exception():
    with pytest.raises(ValueError):
        async with ph.provider_queue_slot("agnes") as holds:
            assert holds is True
            raise ValueError("boom")
    assert ph.GATE.snapshot()["active"] == {}, "异常也要还槽位"


@pytest.mark.asyncio
async def test_reentrant_slot_does_not_deadlock():
    """槽位里再走一次 chat() (故障转移/自调用) 不能二次排队 → 死锁。"""
    async with ph.provider_queue_slot("agnes") as outer:
        assert outer is True
        async with ph.provider_queue_slot("agnes") as inner:
            assert inner is False, "重入应直接放行"
    assert ph.GATE.snapshot()["active"] == {}


def test_survives_multiple_event_loops():
    """跨 asyncio.run 可复用 (模块级 asyncio.Queue/Semaphore 会在这里炸)。"""
    for _ in range(2):
        async def _run():
            async with ph.provider_queue_slot("agnes") as holds:
                return holds
        assert asyncio.run(_run()) is True


# ══════════════════════════════════════════════════════════════════════
# 主代理优先 (2026-10-20)
# ══════════════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_subagent_role_gets_lower_priority():
    """主代理高优先, 子代理低优先 —— 角色靠 ContextVar, 不靠每个调用点传参。"""
    assert ph.agent_role() == "main"
    assert ph.role_priority() == ph.MAIN_PRIORITY
    ph.mark_agent_role("subagent")
    assert ph.agent_role() == "subagent"
    assert ph.role_priority() == ph.SUBAGENT_PRIORITY
    ph.mark_agent_role("main")
    assert ph.role_priority() == ph.MAIN_PRIORITY


@pytest.mark.asyncio
async def test_main_agent_jumps_ahead_of_queued_subagents():
    """4 个子代理占着队列时, 主代理的请求要能插到前面 (用户不该干等)。"""
    order = []
    release = asyncio.Event()
    async with ph.provider_queue_slot("agnes"):        # 主任务先占住唯一槽位
        # 让子代理上下文的请求先进队
        async def _sub(tag):
            ph.mark_agent_role("subagent")
            async with ph.provider_queue_slot("agnes"):
                order.append(tag)
                await asyncio.sleep(0.02)

        subs = [asyncio.create_task(_sub(i)) for i in range(3)]
        await asyncio.sleep(0.06)
        assert ph.GATE.depth("agnes") == 3

        async def _main():
            ph.mark_agent_role("main")
            async with ph.provider_queue_slot("agnes"):
                order.append("main")
                await asyncio.sleep(0.02)

        main = asyncio.create_task(_main())
        await asyncio.sleep(0.02)
    await asyncio.wait_for(asyncio.gather(main, *subs), timeout=5)
    assert order[0] == "main", f"主代理没插到前面: {order}"


@pytest.mark.asyncio
async def test_cancel_registry_marks_subagent_role_in_its_task():
    """spawn 起跑时的 register_session 是唯一入口 —— 它打标, 子代理任务里 LLM 调用自动降级。"""
    from core.multi_agent_v2.agents.subagent import cancel_registry as cr

    seen = {}

    async def _subagent_like():
        cr.register_session("sess-test-1", call_key="k1")
        seen["role"] = ph.agent_role()

    task = asyncio.create_task(_subagent_like())
    await task
    assert seen["role"] == "subagent"
    assert ph.agent_role() == "main", "标记只应留在子代理任务里, 不许污染主任务"
    cr.release_session("sess-test-1")


@pytest.mark.asyncio
async def test_router_stream_also_takes_a_slot():
    """流式调用也要占槽 (槽位占到流读完), 且不会把流弄坏。"""
    from core.engine import llm_backend as lb

    class _FakeBackend:
        model = "agnes-3.0-flash"

        async def chat_stream(self, messages, temperature=0.7,
                              max_tokens=4096, model=None):
            for i in range(3):
                await asyncio.sleep(0.01)
                yield f"c{i}"

    router = lb.LLMRouter.__new__(lb.LLMRouter)
    router.backend = _FakeBackend()

    async def consume():
        acc = []
        async for chunk in router.chat_stream([{"role": "user", "content": "x"}]):
            acc.append(chunk)
        return "".join(acc)

    out = await asyncio.wait_for(asyncio.gather(consume(), consume()), timeout=5)
    assert out == ["c0c1c2", "c0c1c2"]
    snap = ph.GATE.snapshot()
    assert max(snap["peak"].values() or [0]) == 1, f"流式没排队: {snap}"
    assert snap["active"] == {}, "流读完必须还槽"


@pytest.mark.asyncio
async def test_role_restored_after_subagent_released():
    """前台子代理跟父任务同一个 task 跑 → 释放后必须还原成主代理。

    否则主代理派过一次子代理之后, 自己也会被降成子代理优先级 (功能失效)。
    """
    from core.multi_agent_v2.agents.subagent import cancel_registry as cr

    async def _foreground_subagent():
        # 真实路径: tool_handler await asyncio.wait_for(do_task(...)) — 不开新任务,
        # 所以 register/release 都在父任务里。
        cr.register_session("sess-fg-1", call_key="k-fg")
        assert ph.agent_role() == "subagent"
        cr.release_session("sess-fg-1")

    await _foreground_subagent()
    assert ph.agent_role() == "main", "释放后没还原 → 主代理被降优先级"
