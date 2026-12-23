"""P1-3C 回归: 总结兜底调用的自适应超时（后端退化时 15s fail-fast）。

根因 (react_core.py 总结兜底):
  单后端场景（仅 Agnes 可用）下 LLM 超时，旧行为空转 ~150s 退避 3 次，
  任务实际停顿 5 分钟+。修复：后端不可用/连续失败 ≥2 时，总结调用
  改 15s 短超时一次即弃，直接落 tool_results 兜底。

本次加固 (2026-09-17):
  把内联在 run_react 里的 5 行判断抽成模块级 _summary_timeout_for(router)，
  可构造假 router 直接断言，不再埋在 2000+ 行的 run_react 里无法单测。

守卫目标:
  正常后端 → 30s；后端不可用 / 连续失败 ≥2 → 15s；异常 router → 30s（不误杀）。
"""
from core.multi_agent_v2.agents.react_core import _summary_timeout_for


class _FakeBackend:
    def __init__(self, available=True, failures=0):
        self._available = available
        self._consecutive_failures = failures

    def is_available(self):
        return self._available


class _FakeRouter:
    def __init__(self, backend):
        self.backend = backend


def test_healthy_router_uses_30s():
    r = _FakeRouter(_FakeBackend(available=True, failures=0))
    assert _summary_timeout_for(r) == 30


def test_unavailable_backend_drops_to_15s():
    r = _FakeRouter(_FakeBackend(available=False, failures=0))
    assert _summary_timeout_for(r) == 15


def test_consecutive_failures_ge2_drop_to_15s():
    # 即使 is_available() 仍返回 True（< 阈值），连续失败 ≥2 也走 fail-fast
    r = _FakeRouter(_FakeBackend(available=True, failures=2))
    assert _summary_timeout_for(r) == 15


def test_no_backend_attr_stays_30s():
    # router 没有 backend 属性 → 不误杀，保持 30s
    class _NoBackend:
        pass
    assert _summary_timeout_for(_NoBackend()) == 30


def test_none_router_stays_30s():
    # router 为 None（异常）→ 30s
    assert _summary_timeout_for(None) == 30


def test_malformed_backend_isolated():
    # backend 抛异常（如 is_available 实现损坏）→ 隔离，30s 不误杀
    class _Broken:
        def is_available(self):
            raise RuntimeError("boom")
    assert _summary_timeout_for(_FakeRouter(_Broken())) == 30
