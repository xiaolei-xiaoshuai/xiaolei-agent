"""429 冷却戳与 RPM 桶按 provider 分键 — failover 不再被全局冷却堵死

根因 (2026-10-06 共享资源复查): _GLOBAL_429_COOLDOWN_UNTIL 单键全局戳 +
RateLimiter._timestamps 单桶 → A provider 收 429 抬戳后, 健康的 B provider
acquire 也睡满冷却窗口; _try_failover_429 的 acquire(timeout=5.0) 同样被
A 的冷却堵到超时 → break → 故障转移死在门口, 全员掉 mock。
(远端配额按 provider 算: 同 provider 内共享桶/戳防惊群, 跨 provider 必须分家)

修复位置: core/engine/llm_backend.py
- set_global_429_cooldown(seconds, provider=None): None→通配戳堵全员, 有名→自有戳
- global_429_cooldown_until(provider=None): None→通配戳, 有名→max(通配, 自有)
- RateLimiter.acquire(timeout, provider=None): 冷却查分键, _timestamps 按 provider 分桶
- 4 个 acquire 调用点传 provider, 2 个 429 抬戳点传 provider,
  failover acquire 失败 break→continue (该候选死 ≠ 全员死)
"""
import ast
import asyncio
import inspect
import os
import time

_LLM_BACKEND = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "core", "engine", "llm_backend.py")


def _reset_cooldown(lb) -> None:
    """清通配戳 + 有界 provider 戳 (provider dict 在 4b 前不存在, 容忍)。"""
    lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0
    _d = getattr(lb, "_PROVIDER_429_COOLDOWN_UNTIL", None)
    if _d is not None:
        _d.clear()


class TestProviderCooldownIsolation:
    def test_provider_a_cooldown_does_not_block_b(self):
        """A 在冷却中, B 的 acquire 应立即放行 (不等 A 的窗口)。"""
        from core.engine import llm_backend as lb

        _reset_cooldown(lb)
        lim = lb.RateLimiter(rpm=1000)
        try:
            lb.set_global_429_cooldown(2.0, provider="glm")

            async def _go():
                t0 = time.time()
                ok = await lim.acquire(timeout=1.0, provider="deepseek")
                return ok, time.time() - t0

            ok, elapsed = asyncio.run(_go())
            assert ok is True, "健康 provider B 被 A 的冷却堵死 (acquire 超时)"
            assert elapsed < 1.0, f"B 等了 {elapsed:.2f}s — A 的冷却泄漏到 B"
        finally:
            _reset_cooldown(lb)

    def test_provider_a_cooldown_blocks_a(self):
        """A 自己的冷却必须仍约束 A (分键不等于放飞)。"""
        from core.engine import llm_backend as lb

        _reset_cooldown(lb)
        lim = lb.RateLimiter(rpm=1000)
        try:
            lb.set_global_429_cooldown(2.0, provider="glm")

            async def _go():
                t0 = time.time()
                ok = await lim.acquire(timeout=5.0, provider="glm")
                return ok, time.time() - t0

            ok, elapsed = asyncio.run(_go())
            assert ok is True
            assert elapsed >= 1.5, f"A 只等了 {elapsed:.2f}s — 自有冷却没生效"
        finally:
            _reset_cooldown(lb)

    def test_wildcard_cooldown_blocks_all_providers(self):
        """无 provider 抬戳 = 通配, 必须堵全员 (旧语义保留)。"""
        from core.engine import llm_backend as lb

        _reset_cooldown(lb)
        lim = lb.RateLimiter(rpm=1000)
        try:
            lb.set_global_429_cooldown(2.0)  # 无 provider → 通配

            async def _go():
                t0 = time.time()
                ok = await lim.acquire(timeout=5.0, provider="deepseek")
                return ok, time.time() - t0

            ok, elapsed = asyncio.run(_go())
            assert ok is True
            assert elapsed >= 1.5, f"通配冷却只等了 {elapsed:.2f}s — 通配语义丢失"
        finally:
            _reset_cooldown(lb)

    def test_cooldown_until_isolated_per_provider(self):
        """global_429_cooldown_until 按名取值: A 的戳不出现在 B 上。"""
        from core.engine import llm_backend as lb

        _reset_cooldown(lb)
        try:
            lb.set_global_429_cooldown(30.0, provider="glm")
            now = time.time()
            assert lb.global_429_cooldown_until("glm") >= now + 29.0
            assert lb.global_429_cooldown_until("deepseek") < now + 1.0, \
                "A 的冷却戳泄漏到 B 的查询结果"
            # 通配查询只看通配戳 (不被 provider 戳污染)
            assert lb.global_429_cooldown_until() < now + 1.0
        finally:
            _reset_cooldown(lb)


class TestPerProviderRpmBuckets:
    def test_rpm_buckets_split_per_provider(self):
        """rpm=1: A 打满自己的桶, B 的桶仍有位 → 互不挤占。"""
        from core.engine import llm_backend as lb

        _reset_cooldown(lb)
        lim = lb.RateLimiter(rpm=1)
        try:
            async def _go():
                first = await lim.acquire(timeout=0.3, provider="glm")
                a_again = await lim.acquire(timeout=0.3, provider="glm")
                b_ok = await lim.acquire(timeout=0.3, provider="deepseek")
                return first, a_again, b_ok

            first, a_again, b_ok = asyncio.run(_go())
            assert first is True
            assert a_again is False, "A 的桶打满后仍放行 — 分桶没生效"
            assert b_ok is True, "A 打满 RPM 桶把健康 B 一起挤死 (单桶退化)"
        finally:
            _reset_cooldown(lb)

    def test_default_bucket_isolated_from_named(self):
        """无 provider 的默认桶与具名桶互不干扰 (旧调用方语义保留)。"""
        from core.engine import llm_backend as lb

        _reset_cooldown(lb)
        lim = lb.RateLimiter(rpm=1)
        try:
            async def _go():
                bare1 = await lim.acquire(timeout=0.3)
                bare2 = await lim.acquire(timeout=0.3)
                named = await lim.acquire(timeout=0.3, provider="glm")
                return bare1, bare2, named

            bare1, bare2, named = asyncio.run(_go())
            assert bare1 is True
            assert bare2 is False
            assert named is True, "默认桶挤占了具名桶"
        finally:
            _reset_cooldown(lb)


class TestSourceWiring:
    """源码接线守卫: 4 个 acquire 点 + 2 个抬戳点必须传 provider, failover 失败必须 continue。"""

    @staticmethod
    def _source() -> str:
        with open(_LLM_BACKEND, encoding="utf-8") as f:
            return f.read()

    @staticmethod
    def _call_has_keyword(call: ast.Call, kw: str) -> bool:
        return any(k.arg == kw for k in call.keywords)

    def test_rate_limiter_acquire_signature_has_provider(self):
        sig = inspect.signature(
            __import__("core.engine.llm_backend", fromlist=["RateLimiter"]).RateLimiter.acquire)
        assert "provider" in sig.parameters, "RateLimiter.acquire 缺 provider 参数"
        assert sig.parameters["provider"].default is None

    def test_cooldown_functions_signature_have_provider(self):
        import core.engine.llm_backend as lb
        sig_set = inspect.signature(lb.set_global_429_cooldown)
        assert "provider" in sig_set.parameters, "set_global_429_cooldown 缺 provider 参数"
        sig_get = inspect.signature(lb.global_429_cooldown_until)
        assert "provider" in sig_get.parameters, "global_429_cooldown_until 缺 provider 参数"

    def test_all_acquire_call_sites_pass_provider(self):
        """llm_backend 内 4 个 _rate_limiter.acquire 调用点全部传 provider=。"""
        tree = ast.parse(self._source())
        sites = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "acquire"
                    and isinstance(func.value, ast.Attribute)
                    and func.value.attr == "_rate_limiter"):
                sites.append(node)
        assert len(sites) >= 4, f"应找到 ≥4 个 _rate_limiter.acquire 调用点, 实际 {len(sites)}"
        missing = [n.lineno for n in sites if not self._call_has_keyword(n, "provider")]
        assert not missing, f"acquire 调用点缺 provider= 关键字: 行 {missing}"

    def test_429_raise_sites_pass_provider(self):
        """2 个 set_global_429_cooldown(429 抬戳) 调用点全部传 provider=。"""
        tree = ast.parse(self._source())
        sites = []
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "set_global_429_cooldown"):
                sites.append(node)
        assert len(sites) >= 2, f"应找到 ≥2 个抬戳调用点, 实际 {len(sites)}"
        missing = [n.lineno for n in sites if not self._call_has_keyword(n, "provider")]
        assert not missing, f"set_global_429_cooldown 调用点缺 provider=: 行 {missing}"

    def test_failover_acquire_fail_continues_not_breaks(self):
        """_try_failover_429 里 acquire 失败必须 continue 试下一候选, 不得 break 放弃全员。"""
        tree = ast.parse(self._source())
        fn = next((n for n in ast.walk(tree)
                   if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))
                   and n.name == "_try_failover_429"), None)
        assert fn is not None, "找不到 _try_failover_429"
        acquire_ifs = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.If):
                continue
            for sub in ast.walk(node.test):
                if (isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr == "acquire"):
                    acquire_ifs.append(node)
                    break
        assert acquire_ifs, "failover 内找不到 acquire 条件分支"
        breakers = [n.lineno for n in acquire_ifs
                    if n.body and isinstance(n.body[0], ast.Break)]
        assert not breakers, f"acquire 失败后 break 放弃故障转移: 行 {breakers} (应为 continue)"
        contin = [n for n in acquire_ifs
                  if n.body and isinstance(n.body[0], ast.Continue)]
        assert contin, "acquire 失败分支应以 continue 试下一候选"
