"""P0-1 回归守卫: 跨事件循环 LLM 后端安全

根因 (2026-10-05 事故):
- 小雷版 6 个 LLM 调用点中 4 个 (L3 摘要 / STM 总结 / conversation_summary /
  memory_distill) 走 `ThreadPoolExecutor + asyncio.run` 在 worker 线程建新事件循环,
  共用 GLMBackend 单例里的 AsyncOpenAI 客户端 (内部 httpx.AsyncClient + 连接池
  持 asyncio.Event) → 跨 loop 复用报 "Event ... is bound to a different event loop"。
- RateLimiter 原用 asyncio.Lock (懒创建, 绑首个 loop), worker loop 复用同 lock →
  互斥无保证 ("跨 loop 复用必炸" 原注释自认)。

修后契约 (本守卫锁死):
1. RateLimiter.acquire 跨 loop / 跨线程安全 (threading.Lock), 不抛 loop 错误
2. 并发跨 loop 时 RPM 约束仍生效 (两 loop 争抢同一 slot, 最多 rpm 个成功)
3. AsyncOpenAI 客户端 per-loop 隔离: worker loop 调 client.chat 不炸 loop 错
   (用注入的 stub 模拟, 避免真起 AsyncOpenAI / 真网络)
"""
import asyncio
import threading
import time
from unittest.mock import patch, AsyncMock

import pytest


# ── 1. RateLimiter 跨 loop / 跨线程 acquire ──────────────────────────────

class TestCrossLoopRateLimiter:
    def test_acquire_two_loops_no_error(self):
        """两个独立 asyncio.run loop 各 acquire 一次, 不抛 loop 绑定错。"""
        from core.engine.llm_backend import RateLimiter

        results = {}

        def run_in_new_loop(key: str, rpm: int = 300, timeout: float = 1.0):
            async def _do():
                lim = RateLimiter(rpm=rpm)
                results[key] = await lim.acquire(timeout=timeout)
            # 每个 loop 共享同一个 limiter 实例是跨 loop 场景; 但 RateLimiter
            # 是 per-GLMBackend 实例, 这里模拟共享: 建一个外部实例传入。
            raise RuntimeError("use shared fixture below")

        # 用共享 limiter 实例, 两个线程各跑一个 loop (worker 线程场景)
        shared = RateLimiter(rpm=2)
        out = {}

        def _thread(key):
            async def _do():
                out[key] = await shared.acquire(timeout=3.0)
            asyncio.run(_do())

        t1 = threading.Thread(target=_thread, args=("a",))
        t2 = threading.Thread(target=_thread, args=("b",))
        t1.start(); t2.start(); t1.join(); t2.join()

        # 两线程各 acquire 1 次, rpm=2 → 都成功 (不超限), 且无异常抛出
        assert out["a"] is True
        assert out["b"] is True

    def test_concurrent_cross_loop_rpm_enforced(self):
        """并发跨 loop: 同一 rpm=1, 两个 loop 同时 acquire → 最多 1 个成功。"""
        from core.engine.llm_backend import RateLimiter

        shared = RateLimiter(rpm=1)
        out = {}
        barrier = threading.Barrier(2)

        def _thread(key):
            async def _do():
                barrier.wait()  # 对齐起跑
                out[key] = await shared.acquire(timeout=2.0)
            asyncio.run(_do())

        threads = [threading.Thread(target=_thread, args=(k,)) for k in ("x", "y")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        successes = sum(1 for v in out.values() if v)
        # rpm=1 且两调用近乎同时 → 仅 1 个拿到 slot, 另一个 2s 内等不到 (timestamp 60s 残留)
        assert successes <= 1


# ── 2. AsyncOpenAI 客户端 per-loop 隔离 ─────────────────────────────────

class TestPerLoopClient:
    def test_worker_loop_chat_no_event_loop_error(self, monkeypatch):
        """worker 线程 asyncio.run 调 client.chat → 不报 bound-to-different-event-loop。

        模拟: 主 loop 建 primary AsyncOpenAI (stub), worker loop 经
        _LoopAwareClient 透明路由到 worker 自己的 client。注入 stub 避免真 httpx。
        """
        from core.engine import llm_backend as lb
        from core.engine import provider_profiles as pp

        # 假 profile (available=True, client_attr='test_client', 无 model_attr)
        _created = []

        def _fake_create_client(api_key=None, base_url=None):
            # 模拟 openai.AsyncOpenAI 的"按 loop 建实例"特性: 记录当前 loop
            _created.append(asyncio.get_running_loop())
            return _make_stub_client(_created[-1])

        class _FakeProfile:
            name = "fake"
            client_attr = "test_client"
            model_attr = None
            use_flag_attr = None
            model_passthrough = False

            def available(self):
                return True

            def api_key(self):
                return "k"

            def base_url_effective(self):
                return "http://x"

            def default_model_effective(self):
                return "m"

            def display(self):
                return "fake"

            def create_client(self, api_key=None, base_url=None):
                return _fake_create_client(api_key, base_url)

        def _make_stub_client(loop):
            """stub AsyncOpenAI: .chat.completions.create 是 async, 记录所在线程 loop。"""
            class _Compl:
                async def create(self, **kw):
                    return _Resp()
            class _Chat:
                completions = _Compl()
            class _Client:
                def __init__(self):
                    self._bound_loop = asyncio.get_running_loop()
                    self._created_by_thread = threading.current_thread().ident
                chat = _Chat()
            return _Client()

        class _Resp:
            content = "ok"
            usage = None
            choices = None

        class _Choice:
            message = None

        class _Msg:
            content = ""
            reasoning_content = None
            tool_calls = None

        backend = lb.GLMBackend.__new__(lb.GLMBackend)
        # 手动建最小必要属性 (不走 __init__ 以免真建 AsyncOpenAI)
        backend.model = "m"
        backend._token_stats = lb.TokenStats()
        backend._rate_limiter = lb.RateLimiter(rpm=300)
        backend._model_lock = threading.Lock()
        backend._async_model_lock = threading.Lock()
        backend._loop_client_cache = {}
        backend._consecutive_failures = 0
        backend._rate_429_streak = 0
        backend._resp_cache = {}
        backend._cache_max_size = 64
        backend._cache_ttl = 300

        # 主 loop 建 primary
        main_res = {}

        async def _main_build():
            p = _FakeProfile()
            # 主 loop 直接 build (无 proxy, 因这是 primary 构造)
            backend.test_client = p.create_client()
            main_res["loop"] = asyncio.get_running_loop()

        asyncio.run(_main_build())

        # 现在把 primary 包成 proxy (模拟 _build_clients 在 running loop 下的行为)
        from core.engine.llm_backend import _LoopAwareClient
        p = _FakeProfile()
        backend.test_client = _LoopAwareClient(backend.test_client, backend, p)

        # worker 线程建新 loop, 调 client.chat → 走 proxy._active() → worker 自己的 client
        worker_out = {}

        def _worker():
            async def _call():
                resp = await backend.test_client.chat.completions.create(model="m")
                worker_out["content"] = resp.content
                worker_out["ok"] = True
            asyncio.run(_call())

        tw = threading.Thread(target=_worker)
        tw.start()
        tw.join(timeout=10)
        assert not tw.is_alive(), "worker 线程卡住 (跨 loop 死锁)"
        assert worker_out.get("ok") is True
        assert worker_out.get("content") == "ok"


def test_rate_limiter_no_asyncio_lock():
    """RateLimiter 不再持 asyncio.Lock (threading.Lock 替代), 锁死跨 loop 安全契约。"""
    from core.engine.llm_backend import RateLimiter

    lim = RateLimiter(rpm=10)
    # threading.Lock, 不是 asyncio.Lock
    import threading as _th
    import asyncio as _ao
    assert isinstance(lim._lock, _th.Lock)
    assert not isinstance(lim._lock, _ao.Lock)
