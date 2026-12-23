"""守卫: 402 欠费 provider 不再被"下一轮 429"反复撞 (长窗口黑名单)。

## 怎么发现的 (2026-10-20 真机实测)

切进旧会话问一句话, 日志里这样滚:

```
Agnes 429 限流 (连击=1) → 退避 5.0s 后重试
LLM 429 故障转移 DeepSeek 失败: Error code: 402 - Insufficient Balance
...
LLM API 不可用，连续失败=0 backend=Agnes (可用后端: Agnes, DeepSeek; 缺凭据未启用: ...)
```

402 在一场任务里刷了 3~6 次, 文案还告诉用户"可用后端: DeepSeek" —— 但那个后端
余额是 0, 永远不会恢复。

## 根因

`_dead_fallback_names` 的语义是"**本窗口**内失败过": TTL 只有 60s, 而且主档案
**每成功一次** `_dead_fallback_reset()` 就把它整表清空 (这是对的 —— 429 会自己恢复)。
于是: Agnes 成功 → 清表 → 下一个 429 → 又去撞 DeepSeek 402 → 再记 → 再清…

## 修法

402/insufficient 这类"欠费硬错"单记一张**长窗口**黑名单 (`_billing_dead_names`,
默认 3600s, env `XIAOLEI_BILLING_DEAD_WINDOW` 可调), **不被主档案成功清零**;
429 故障转移 / 不可恢复故障转移 / "可用后端"文案三处共用同一判断。
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.engine.provider_base import ProviderProfile
from core.engine.provider_registry import register_provider
from core.engine import llm_backend as lb


def _fake_profile(name, display):
    p = MagicMock()
    p.name = name
    p.display.return_value = display
    p.available.return_value = True
    return p


@pytest.fixture(autouse=True)
def _clean_billing_window():
    lb._billing_dead_reset_all()
    yield
    lb._billing_dead_reset_all()


def test_record_and_stale():
    lb._billing_dead_record("deepseek")
    assert lb._billing_dead_stale("deepseek") is True
    assert lb._billing_dead_stale("agnes") is False


def test_primary_success_does_not_clear_billing_dead():
    """核心语义: 429 的 60s 窗口可以被主档案成功清零, 欠费不能。"""
    lb._billing_dead_record("deepseek")
    lb._dead_fallback_record("deepseek")
    lb._dead_fallback_reset()          # 主档案成功
    assert lb._dead_fallback_stale("deepseek") is False, "429 窗口应被清空"
    assert lb._billing_dead_stale("deepseek") is True, "欠费窗口不能被主档案成功清掉"


def test_window_expires(monkeypatch):
    monkeypatch.setenv("XIAOLEI_BILLING_DEAD_WINDOW", "0")
    lb._billing_dead_record("deepseek")
    assert lb._billing_dead_stale("deepseek") is False, "窗口=0 应立刻过期"
    assert "deepseek" not in lb._billing_dead_names, "过期要顺手清掉, 防表无限增长"


def test_availability_lists_split_debt():
    lb._billing_dead_record("deepseek")
    avail, debt, unavail = lb._provider_availability_lists([
        _fake_profile("agnes", "Agnes"),
        _fake_profile("deepseek", "DeepSeek"),
    ])
    assert avail == ["Agnes"]
    assert debt == ["DeepSeek"], "欠费后端不能算进'可用后端'"
    assert unavail == []


def _register_profiles():
    for name, keyword in (("fbill-main", "fbill-main"),
                          ("fbill-debt", "fbill-debt"),
                          ("fbill-ok", "fbill-ok")):
        register_provider(ProviderProfile(
            name=name, display_name=name.title(),
            env_vars=(name.upper().replace("-", "_") + "_KEY",),
            base_url=f"https://{name}.example/v1",
            default_model=f"{keyword}-model",
            model_keyword=keyword,
            client_attr=name.replace("-", "_") + "_client",
            use_flag_attr="_use_" + name.replace("-", "_"),
        ))


class _FakeLimiter:
    async def acquire(self, timeout=None, provider=None):
        return True


class _FakeMsg:
    content = "ok"
    tool_calls = None
    reasoning_content = None


class _FakeResp:
    usage = None

    class _Choice:
        message = _FakeMsg()

    choices = [_Choice()]


@pytest.mark.asyncio
async def test_429_failover_skips_billing_dead(monkeypatch):
    """欠费后端必须被跳过 —— 连 client 都不该去取 (真实场景 = 一次 402 往返)。"""
    for name in ("fbill-main", "fbill-debt", "fbill-ok"):
        monkeypatch.setenv(name.upper().replace("-", "_") + "_KEY", "test-key")
    _register_profiles()
    lb._billing_dead_record("fbill-debt")

    backend = lb.GLMBackend.__new__(lb.GLMBackend)
    backend._rate_limiter = _FakeLimiter()
    backend._rate_429_streak = 3
    backend._consecutive_failures = 0

    touched = []

    def _client_for(self, cand):
        touched.append(cand.name)
        client = MagicMock()
        client.chat.completions.create = AsyncMock(return_value=_FakeResp())
        return client

    with patch.object(lb, "global_429_cooldown_until", return_value=0.0), \
            patch.object(lb.GLMBackend, "_lazy_client_for", _client_for):
        res = await backend._try_failover_429(
            exclude=_fake_profile("fbill-main", "FbillMain"),
            messages=[{"role": "user", "content": "hi"}],
            temperature=0.7, max_tokens=16, tools=None,
            kwargs_extras_top={}, extra_body={},
        )

    assert res is not None and res.content == "ok"
    assert "fbill-debt" not in touched, "欠费后端被真的调用了 —— 每次都要白撞一次 402"
    assert "fbill-ok" in touched, "健康备用应该被正常使用"
