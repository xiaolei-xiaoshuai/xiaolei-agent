# tests/regress/test_regress_llm_timeout_unified.py
"""T1/T3 回归守卫 — LLM 超时单一来源 (ReAct 层 × 后端层对齐) + 第 2 次 attempt 减半

事故 2026-09-20 (百度热搜, 两 session):
  - 后端硬编码 timeout=180 (llm_backend) vs ReAct 层 120 (llm_config.timeout)
    → 外层先弃、内层继续烧 RPM/连接的孤儿请求; 任务最坏 2×180s/轮
  - 修复: default_call_timeout() 单一来源 (config × 思考模型系数), ReAct 层调用它;
    第 2 次 attempt 超时减半 (2 ** _attempt)。
"""
import re

import core.engine.llm_backend as lb

REACT_CORE = "core/multi_agent_v2/agents/react_core.py"


class TestDefaultCallTimeout:
    def test_thinking_default_model_gets_factor(self, monkeypatch):
        # 显式指定思考模型 agnes-3.0-flash (reasoning_fallback=True), timeout=120,
        # factor 默认 1.5 → 180s。不依赖真实 config 的 default_model。
        import types
        monkeypatch.setattr(
            lb, "llm_config",
            types.SimpleNamespace(timeout=120, default_model="agnes-3.0-flash"))
        assert lb.default_call_timeout() == 180.0

    def test_config_driven_scaling(self, monkeypatch):
        import types
        monkeypatch.setattr(
            lb, "llm_config",
            types.SimpleNamespace(timeout=60, default_model="agnes-3.0-flash",
                                  thinking_timeout_factor=2.0))
        assert lb.default_call_timeout() == 120.0

    def test_non_thinking_model_no_factor(self, monkeypatch):
        import types
        monkeypatch.setattr(
            lb, "llm_config",
            types.SimpleNamespace(timeout=60, default_model="glm-4-flash"))
        assert lb.default_call_timeout() == 60.0

    def test_no_factor_key_defaults_1_5(self, monkeypatch):
        import types
        monkeypatch.setattr(
            lb, "llm_config",
            types.SimpleNamespace(timeout=100, default_model="agnes-3.0-flash"))
        assert lb.default_call_timeout() == 150.0


class TestNoHardcodedTimeoutRegression:
    def test_backend_no_hardcoded_180(self):
        src = open(lb.__file__, encoding="utf-8").read()
        assert not re.search(r"timeout\s*=\s*180\b", src), "硬编码 180s 超时回潮"
        assert "timeout=default_call_timeout()" in src

    def test_react_layer_uses_shared_source(self):
        src = open(REACT_CORE, encoding="utf-8").read()
        assert "default_call_timeout()" in src, "ReAct 层未接入共享超时来源"
        assert "getattr(llm_config, 'timeout', 120)" not in src, "ReAct 层本地 120 默认值回潮"

    def test_second_attempt_halved(self):
        src = open(REACT_CORE, encoding="utf-8").read()
        assert "default_call_timeout() / (2 ** _attempt)" in src, "T3 第 2 次 attempt 减半丢失"


class TestRateLimitBackoff:
    def test_exponential_growth_with_jitter(self, monkeypatch):
        monkeypatch.setattr(lb, "BACKOFF_BASE", 2.0)
        for n in range(5):  # n=5 起 2^5=32 > cap 30, 由 test_cap 覆盖
            v = lb.rate_limit_backoff_seconds(n)
            assert 2.0 ** n <= v <= 2.0 ** n + 1.0, f"n={n}: {v}"

    def test_cap(self, monkeypatch):
        monkeypatch.setattr(lb, "BACKOFF_BASE", 8.0)
        v = lb.rate_limit_backoff_seconds(10)
        assert v <= 30.0

    def test_wired_into_except_branch(self):
        src = open(lb.__file__, encoding="utf-8").read()
        # 2026-10-08 D: 429 子串判定改接 core.errors 单源 is_rate_limit
        assert 'if is_rate_limit(e, _es):' in src
        assert src.count("is_rate_limit(") >= 2  # 非流式 + 流式两处 except 分支都接线
        # 2026-10-03: 429 退避抽成可测的 _429_sleep (Retry-After 优先), 免真 sleep
        assert "await _429_sleep(_bk)" in src
        # 429 走独立连击计数, 不累计系统失败
        assert "self._rate_429_streak += 1" in src

    def test_429_backoff_prefers_retry_after(self):
        """Retry-After 头优先于本地指数 (1 分钟上限内直接尊重)。"""
        from types import SimpleNamespace
        e = Exception("Error code: 429 - rate limit")
        e.response = SimpleNamespace(headers={"Retry-After": "45"})
        assert lb._429_backoff_seconds(e, failures=0) == 45.0

    def test_429_failover_threshold_env(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", "5")
        assert lb._llm_429_failover_threshold() == 5
        monkeypatch.delenv("XIAOLEI_LLM_429_FAILOVER_THRESHOLD", raising=False)
        assert lb._llm_429_failover_threshold() == 1
