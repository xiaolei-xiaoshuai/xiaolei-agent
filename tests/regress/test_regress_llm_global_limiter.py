"""P0-2 回归守卫: 统一限流器 + 全局 429 冷却窗口 (惊群根治)

根因 (2026-10-05 事故, 48s 45 枪 429 风暴):
- 本地限流器走 300 RPM 兜底 (config_manager 不存在), 远端免费档 20 RPM 全撞 429
- 6 个 LLM 调用点 (主循环/L3/STM/conversation_summary/memory_distill/429 故障转移枪)
  各带各的节奏, 429 后无共享冷却窗口, 下一拨照常挤门 → 惊群
- 3 处直接 GLMBackend() 实例化 (cli/agent_tools/web_app/engine/text_matcher)
  各带独立限流器, 聚合上限被放大

修后契约 (本守卫锁死):
1. RATE_LIMIT_RPM 真按 app_config.json 的 20 而非 300 兜底
2. set_global_429_cooldown 抬高冷却窗口后, 其它调用方 acquire 先让路 (不抢 slot)
3. 60s 窗口内打 provider 的请求数 ≤ 配置 RPM (RateLimiter 真约束)
4. get_llm_backend() 返回共享单例 (3 处直实例化已改走此入口)
"""
import asyncio
import time
import threading
from unittest.mock import patch

import pytest


class TestRpmFromConfig:
    def test_rate_limit_rpm_reads_app_config(self):
        """RATE_LIMIT_RPM 应 = 20 (app_config.json), 不是 300 兜底。"""
        from core.engine import llm_backend as lb
        # 直读 config/app_config.json 的 llm.rate_limit_rpm
        _cfg = lb._load_app_config_llm()
        assert _cfg is not None, "config/app_config.json 的 llm 段应可读 (P0-2 治本)"
        assert _cfg.rate_limit_rpm == 20
        # 运行时实际值
        assert lb.RATE_LIMIT_RPM == 20


class TestGlobal429Cooldown:
    def test_set_cooldown_blocks_acquire(self):
        """抬高全局冷却后, 其它调用方 acquire 先让路 (睡到窗口, 不抢 slot)。"""
        from core.engine import llm_backend as lb

        # 清冷却 + 用高 rpm limiter (不被 RPM 约束, 隔离冷却语义)
        lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0
        lim = lb.RateLimiter(rpm=1000)  # 几乎不排队, 只看冷却让路

        async def _scenario():
            lb.set_global_429_cooldown(2.0)  # 抬高 2s 冷却
            _t0 = time.time()
            ok = await lim.acquire(timeout=5.0)
            _elapsed = time.time() - _t0
            # 冷却未到期 → acquire 睡到冷却结束才拿到 slot, 而非立即放行
            assert ok is True
            assert _elapsed >= 1.5, f"冷却让路未生效: 仅等 {_elapsed:.2f}s 就拿到 slot"

        asyncio.run(_scenario())
        # 复原
        lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0

    def test_cooldown_max_not_min(self):
        """连续抬高冷却取 max (后一个不会覆盖前一个更早的窗口)。"""
        from core.engine import llm_backend as lb

        lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0
        lb.set_global_429_cooldown(10.0)  # 抬到 now+10
        _until1 = lb.global_429_cooldown_until()
        lb.set_global_429_cooldown(3.0)   # now+3 < now+10 → 不应降低
        _until2 = lb.global_429_cooldown_until()
        assert _until2 >= _until1
        lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0


class TestRpmEnforced:
    def test_rpm_respected_in_60s_window(self):
        """60s 窗口内 acquire 成功数 ≤ rpm (RateLimiter 真约束, 非形同虚设)。"""
        from core.engine import llm_backend as lb

        lb._GLOBAL_429_COOLDOWN_UNTIL = 0.0
        lim = lb.RateLimiter(rpm=3)

        async def _drain():
            got = 0
            for _ in range(10):
                if await lim.acquire(timeout=0.3):
                    got += 1
            return got

        got = asyncio.run(_drain())
        assert got <= 3, f"rpm=3 但 60s 窗口内 {got} 个拿到 slot, 限流失效"


class TestSharedBackendSingleton:
    def test_get_llm_backend_returns_shared(self):
        """get_llm_backend() 返回 LLMRouter 的共享 backend (非新实例)。"""
        from core.engine import llm_backend as lb

        b1 = lb.get_llm_backend()
        b2 = lb.get_llm_backend()
        assert b1 is b2, "get_llm_backend 应返回同一 GLMBackend 单例"
        # 它挂在 router 单例下
        assert b1 is lb.get_llm_router().backend
        # 共享同一个 RateLimiter (聚合 RPM 不再被放大)
        assert b1._rate_limiter is b2._rate_limiter

    def test_direct_instantiation_sites_use_singleton(self):
        """3 处直接 GLMBackend() 已改走 get_llm_backend (锁死回归)。"""
        import inspect
        import re
        import cli.agent_tools as at
        import web_app.engine as we
        import core.tools.text_matcher as tm

        src_at = inspect.getsource(at.AgentTools._call_llm)
        src_we = inspect.getsource(we._get_backend)
        src_tm1 = inspect.getsource(tm.TextMatcher._find_llm)
        src_tm2 = inspect.getsource(tm.TextMatcher._resolve_ambiguous)

        def _code_only(src: str) -> str:
            # 去掉注释 (行注释 # ...), 避免注释里提到 GLMBackend() 误报
            return "\n".join(
                ln.split("#", 1)[0] for ln in src.splitlines())

        # 代码里不再裸 GLMBackend() 调用 (注释里提到不算)
        assert not re.search(r"\bGLMBackend\(\)", _code_only(src_at))
        assert not re.search(r"\bGLMBackend\(\)", _code_only(src_we))
        assert not re.search(r"\bGLMBackend\(\)", _code_only(src_tm1))
        assert not re.search(r"\bGLMBackend\(\)", _code_only(src_tm2))
        # 改走单例入口
        assert "get_llm_backend" in src_we or "get_llm_router" in src_we
        assert "get_llm_backend" in src_tm1
        assert "get_llm_backend" in src_tm2
