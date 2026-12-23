"""P0 遗留死锁守卫: 429 冷却让路睡眠不得持 RateLimiter 锁跨 await

根因 (2026-10-06 共享资源复查): RateLimiter.acquire 的全局 429 冷却分支在
`with lock:` 内 `await asyncio.sleep(_wait_cd)` — 持 threading.Lock 跨 await;
同 loop 第二个并发 acquire 在 `with lock` 处同步阻塞 OS 线程, 事件循环被冻死,
睡眠协程永远无法醒来放锁 → 永久死锁。429 风暴 + 并行 agent gather 即触发,
恰好是冷却分支的专用场景 (48s 45 枪惊群修复自己引入的 P0 遗留)。

修复位置: core/engine/llm_backend.py RateLimiter.acquire (~L465)
— 冷却读戳/睡眠移出 with lock; 冷却戳本身由 _GLOBAL_429_COOLDOWN_LOCK 独立保护。
"""
import asyncio
import threading


class TestCooldownLockFreeze:
    def test_cooldown_sleep_does_not_hold_limiter_lock(self):
        """冷却睡眠期间 limiter 锁必须空闲 (红: 睡眠持锁 → locked()=True)。"""
        from core.engine import llm_backend as lb

        # 清冷却 + 高 rpm 隔离 RPM 约束 (只测冷却语义, 对齐旧守卫风格)
        lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0
        lim = lb.RateLimiter(rpm=1000)
        held_during_sleep = None
        acquire_ok = None
        try:
            lb.set_global_429_cooldown(1.0)

            async def _scenario():
                nonlocal held_during_sleep, acquire_ok
                task = asyncio.create_task(lim.acquire(timeout=5.0))
                await asyncio.sleep(0.3)  # 冷却睡眠窗口内 (睡眠 ~0.95-1.0s)
                held_during_sleep = lim._lock.locked()
                acquire_ok = await task

            asyncio.run(_scenario())
            assert held_during_sleep is False, (
                "429 冷却让路睡眠持 RateLimiter 锁跨 await: "
                f"睡至 0.3s 时 lim._lock.locked()={held_during_sleep}"
            )
            assert acquire_ok is True, (
                f"冷却让路后 acquire 应拿到 slot, 实际 {acquire_ok}"
            )
        finally:
            lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0

    def test_concurrent_acquire_during_cooldown_freezes_loop(self):
        """冷却窗口内同 loop 双并发 acquire 不得冻结事件循环
        (红: 持锁睡眠 + 第二协程 with lock 阻塞线程 → 永久死锁, join 超时仍存活)。"""
        from core.engine import llm_backend as lb

        lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0
        lim = lb.RateLimiter(rpm=1000)
        results = []

        def _run():
            async def _go():
                results.extend(await asyncio.gather(
                    lim.acquire(timeout=5.0),
                    lim.acquire(timeout=5.0),
                ))

            asyncio.run(_go())

        try:
            lb.set_global_429_cooldown(1.0)
            t = threading.Thread(target=_run, daemon=True, name="cooldown-acq")
            t.start()
            t.join(timeout=4.0)
            assert not t.is_alive(), (
                "事件循环冻结死锁: 冷却睡眠持 threading.Lock 跨 await, "
                "同 loop 第二个 acquire 在 with lock 处同步阻塞线程 → 永久死锁"
            )
            assert results == [True, True], (
                f"双并发 acquire 结果异常: {results}"
            )
        finally:
            lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0
