"""守卫: provider 心跳 — "限流是在排队" 还是 "真挂了" (2026-10-20)。

## 为什么要有这个

真机实测 (2026-10-20 22:53-23:08, 见 Hermes 执行记录):
- 4 个子代理并发 → Agnes 频繁 429, 但**同一时间段里大请求成功了 133 次、
  中位间隔 18 秒** → 这是在排队, 不是挂了;
- 22:58 → 23:06 **一次调用都没有** (真卡住);
- 下午 DeepSeek 402 欠费: 成功 11 次, 最长空档 **3288 秒**, 而同一时段 Agnes
  成功了 702 次 → 如果"只要有一个成功就等"是**全局一盏灯**, DeepSeek 那种
  死法会被 Agnes 永远点着灯, 等到天荒地老。

## 规则 (用户 2026-10-20 拍板)

- 按 provider 分桶 (不是全局一盏灯);
- 3 分钟窗口 (`XIAOLEI_PROVIDER_HEARTBEAT_WINDOW`): 正在失败但窗口内**有成功**
  → 队列在走, 照常退避重试; 窗口内**零成功** → 排队不动, 立刻故障转移 + 准话;
- 慢性停电 (成功只在窗口之后零星出现) 只算续命, 10 分钟绝对上限兜底。
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.engine import llm_backend as lb
from core.engine import provider_health as ph
from core.engine.provider_base import ProviderProfile
from core.engine.provider_registry import register_provider


@pytest.fixture(autouse=True)
def _clean_heartbeat():
    ph.reset_all()
    yield
    ph.reset_all()


# ══════════════════════════════════════════════════════════════════════
# 心跳本身
# ══════════════════════════════════════════════════════════════════════
def test_window_of_zero_success_means_stalled():
    hb = ph.ProviderHeartbeat()
    hb.note_failure("agnes", now=1000.0)
    assert hb.state("agnes", now=1100.0, window=180, cap=600)["stalled"] is False, \
        "才失败 100 秒, 还没到 3 分钟窗口, 不许判死"
    st = hb.state("agnes", now=1181.0, window=180, cap=600)
    assert st["stalled"] is True
    assert st["reason"] == "queue_stalled"


def test_any_success_inside_window_keeps_waiting():
    """并发多 → 别的调用还在成功 → 这是排队, 必须继续等 (核心语义)。"""
    hb = ph.ProviderHeartbeat()
    hb.note_failure("agnes", now=1000.0)
    hb.note_success("agnes", now=1100.0)          # 子代理/L3/总结成功了一次
    st = hb.state("agnes", now=1250.0, window=180, cap=600)
    assert st["stalled"] is False, "窗口内有过成功, 不能判排队不动"
    assert st["moving"] is True
    assert st["ok_total"] == 1


def test_long_quiet_then_success_is_recovery_not_chronic():
    """失败之后安静 200 秒再来成功 = 真恢复了, 不该被算成"慢性停电"。"""
    hb = ph.ProviderHeartbeat()
    hb.note_failure("agnes", now=1000.0)
    hb.note_success("agnes", now=1200.0)
    st = hb.state("agnes", now=1201.0, window=180, cap=600)
    assert st["chronic"] is False
    assert st["outage_s"] is None, "安静够久就该关掉停电计时"
    assert st["stalled"] is False


def test_trickle_success_cannot_reset_absolute_cap():
    """失败一直在继续, 只是每隔几十秒有零星成功 → 停电总时长照样累加。

    旧实现每次成功都清掉停电计时, 硬上限永远不生效 (等到天荒地老)。
    """
    hb = ph.ProviderHeartbeat()
    hb.note_failure("agnes", now=1000.0)
    t = 1000.0
    for _ in range(12):                       # 每 50 秒: 失败一次, 45 秒后成功一次
        t += 45
        hb.note_failure("agnes", now=t)
        t += 5
        hb.note_success("agnes", now=t)
    st = hb.state("agnes", now=1600.0, window=180, cap=600)
    assert st["failing_s"] is None or st["failing_s"] < 180, \
        "零星成功确实让'连续失败窗口'重置了"
    assert st["stalled"] is True
    assert st["reason"] == "absolute_cap", "停电 600 秒了, 硬上限必须生效"


def test_per_provider_isolation():
    """DeepSeek 死了不能靠 Agnes 的成功续命 (下午 3288 秒空档的教训)。"""
    hb = ph.ProviderHeartbeat()
    hb.note_failure("deepseek", now=1000.0)
    for t in (1010.0, 1100.0, 1200.0):
        hb.note_success("agnes", now=t)
    assert hb.state("deepseek", now=1250.0, window=180, cap=600)["stalled"] is True
    assert hb.state("agnes", now=1250.0, window=180, cap=600)["stalled"] is False


def test_stalled_providers_list():
    hb = ph.ProviderHeartbeat()
    hb.note_failure("deepseek", now=1000.0)
    hb.note_failure("agnes", now=1000.0)
    hb.note_success("agnes", now=1180.0)
    with patch.object(ph.time, "monotonic", return_value=1250.0):
        assert hb.stalled_providers() == ["deepseek"]


def test_log_llm_call_feeds_heartbeat(tmp_path, monkeypatch):
    """所有出口 (主/子代理/记忆/总结) 都经过 log_llm_call → 心跳天然全局共享。"""
    monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "lat.jsonl"))
    monkeypatch.setattr(lb, "_provider_name_of", lambda model: "agnes")
    lb.log_llm_call("ok", "agnes-3.0-flash", 1.0)
    assert ph.HEARTBEAT.state("agnes")["last_ok_age_s"] is not None
    assert ph.HEARTBEAT.state("agnes")["failing_s"] is None
    lb.log_llm_call("exception", "agnes-3.0-flash", 1.0)
    assert ph.HEARTBEAT.state("agnes")["failing_s"] is not None


# ══════════════════════════════════════════════════════════════════════
# 429 分支: 排队不动时不再干等
# ══════════════════════════════════════════════════════════════════════
_STALLED = {"stalled": True, "reason": "queue_stalled", "window": 180.0,
            "cap": 600.0, "failing_s": 200.0, "last_ok_age_s": 300.0,
            "moving": False, "chronic": False, "outage_s": 200.0,
            "provider": "fhb-main", "ok_total": 0, "fail_total": 1}
_MOVING = dict(_STALLED, stalled=False, reason="", failing_s=20.0,
               last_ok_age_s=5.0, moving=True)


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


def _register_profiles():
    for name in ("fhb-main", "fhb-ok"):
        register_provider(ProviderProfile(
            name=name, display_name=name.title(),
            env_vars=(name.upper().replace("-", "_") + "_KEY",),
            base_url=f"https://{name}.example/v1",
            default_model=f"{name}-model",
            model_keyword=name,
            client_attr=name.replace("-", "_") + "_client",
            use_flag_attr="_use_" + name.replace("-", "_"),
        ))


def _make_backend():
    backend = lb.GLMBackend.__new__(lb.GLMBackend)
    backend.model = "fhb-main-model"
    backend._rate_limiter = _FakeLimiter()
    backend._model_lock = __import__("threading").Lock()
    backend._resp_cache = {}
    backend._cache_ttl = 300
    backend._cache_max_size = 64
    backend._consecutive_failures = 0
    backend._rate_429_streak = 0
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        side_effect=Exception("Error code: 429 - rate limit exceeded"))
    backend.fhb_main_client = client
    return backend


@pytest.mark.asyncio
async def test_429_stalled_skips_backoff_and_fails_over(monkeypatch, tmp_path):
    """3 分钟零成功 → 退避只会让人干等, 必须跳过并立刻换模型。"""
    for name in ("fhb-main", "fhb-ok"):
        monkeypatch.setenv(name.upper().replace("-", "_") + "_KEY", "test-key")
    monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "lat.jsonl"))
    _register_profiles()
    backend = _make_backend()
    fo = lb.LLMResponse(content="from fallback")

    with patch.object(ph.HEARTBEAT, "state", return_value=_STALLED), \
            patch.object(lb, "_429_sleep", AsyncMock()) as sleep, \
            patch.object(lb.GLMBackend, "_try_failover_429",
                         AsyncMock(return_value=fo)) as failover:
        res = await backend._chat_impl(
            [{"role": "user", "content": "hi"}], model="fhb-main-model")

    assert res is fo, "排队不动时必须拿到备用模型的结果"
    failover.assert_awaited()
    assert sleep.await_count == 0, "排队不动还去睡退避 = 干等"


@pytest.mark.asyncio
async def test_429_moving_keeps_backoff(monkeypatch, tmp_path):
    """窗口内还有成功 (队列在走) → 照常退避重试, 不许一撞 429 就判死。"""
    for name in ("fhb-main", "fhb-ok"):
        monkeypatch.setenv(name.upper().replace("-", "_") + "_KEY", "test-key")
    monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "lat.jsonl"))
    _register_profiles()
    backend = _make_backend()

    with patch.object(ph.HEARTBEAT, "state", return_value=_MOVING), \
            patch.object(lb, "_429_sleep", AsyncMock()) as sleep, \
            patch.object(lb.GLMBackend, "_try_failover_429",
                         AsyncMock(return_value=None)), \
            patch.object(lb, "_llm_429_forbid_mock", return_value=True):
        with pytest.raises(RuntimeError):
            await backend._chat_impl(
                [{"role": "user", "content": "hi"}], model="fhb-main-model")

    # 至少真的重试过一次; 退避涨过长 (>20s) 后不再链内等 (交给上层), 所以不要求睡满上限
    assert 2 <= sleep.await_count <= 1 + lb._llm_429_retry_max(), (
        f"队列在走时必须退避后**真的重试**且不无限等, 实际睡了 {sleep.await_count} 次")


@pytest.mark.asyncio
async def test_stall_message_says_what_is_happening(capsys):
    """用户要的是一句准话: 哪个模型 / 多久没成功 / 在换模型。"""
    backend = lb.GLMBackend.__new__(lb.GLMBackend)
    label = "Agnes"
    backend._note_429_stall("agnes", label, _STALLED)
    out = capsys.readouterr().out
    assert "Agnes 在限流" in out
    assert "3.3 分钟" in out, "要说清楚已经没有成功多久"
    assert "换模型" in out
    # 同一 provider 60 秒内不刷屏
    backend._note_429_stall("agnes", label, _STALLED)
    assert capsys.readouterr().out == ""
