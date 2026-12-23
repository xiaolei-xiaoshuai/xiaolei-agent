# tests/regress/test_regress_provider_rpm_adaptive.py
"""回归: 限速按 provider 自适应 (AIMD), 不再全局一个拍脑袋的 20 (2026-10-22).

## 现场 (e2e7, 2 并发, 900s)

- 逻辑请求 ~10 次/分钟, **成功只有 6~9 次** → 429 357 次, 单窗口退避 170 次;
- 配置里 `llm.rate_limit_rpm=20` 是**全局一个值**(不分 provider), 比 Agnes 实际
  能给的高约 3 倍 → 我们按 20 发, 差值全变成 429 + 4~12s 退避;
- 同一模型 1 并发时 2~5s 一次、429 个位数 —— 说明真实上限既不是 20 也不是固定 7,
  随并发/提示体积漂移, **任何固定值都会两头误伤**。

## 修法

`RateLimiter` 增加 per-provider 基准 + AIMD 在线逼近:

- `note_429(provider)`: 有效速率 ×0.6 (下限 2), 后续 `acquire` 自动降速排队;
- `note_ok(provider)`: 连续 5 次成功 ×1.5, 回到基准即清状态(零额外开销);
- 基准可由 `providers.<name>.rate_limit_rpm` 或 `XIAOLEI_PROVIDER_RPM="agnes=8"` 覆盖;
- provider 分桶互不影响: Agnes 被限流不会拖慢健康的 DeepSeek。
"""

import asyncio
import time

from core.engine.llm_backend import (
    _RPM_DECREASE,
    _RPM_FLOOR,
    _RPM_RECOVER_EVERY,
    RateLimiter,
    _load_provider_rpm,
)


def _rl(base=20, overrides=None):
    return RateLimiter(base, overrides or {})


# ── 基准 / 覆盖 ──

def test_effective_equals_base_before_any_429():
    rl = _rl(20)
    assert rl.effective_rpm("agnes") == 20.0
    assert rl.effective_rpm(None) == 20.0


def test_per_provider_base_override():
    rl = _rl(20, {"agnes": 8})
    assert rl.base_rpm("agnes") == 8.0
    assert rl.base_rpm("deepseek") == 20.0
    assert rl.effective_rpm("agnes") == 8.0


def test_env_override_parsed(monkeypatch):
    monkeypatch.setenv("XIAOLEI_PROVIDER_RPM", "agnes=6, deepseek=60,bad,zero=0,neg=-5")
    out = _load_provider_rpm()
    assert out.get("agnes") == 6
    assert out.get("deepseek") == 60
    assert "bad" not in out
    assert "zero" not in out      # 0 非法
    assert "neg" not in out       # 负数非法


def test_env_override_invalid_string_is_ignored(monkeypatch):
    monkeypatch.setenv("XIAOLEI_PROVIDER_RPM", "agnes:6;deepseek")
    out = _load_provider_rpm()
    assert "agnes" not in out and "deepseek" not in out


# ── AIMD 收缩 ──

def test_one_429_shrinks_by_decrease_factor():
    rl = _rl(20)
    rl.note_429("agnes")
    assert rl.effective_rpm("agnes") == 20 * _RPM_DECREASE


def test_repeated_429_hits_floor_not_zero():
    rl = _rl(20)
    for _ in range(50):
        rl.note_429("agnes")
    assert rl.effective_rpm("agnes") == _RPM_FLOOR


def test_floor_never_exceeds_small_base():
    """基准比地板还小时(如 1 RPM), 地板要跟着降, 不能反向抬高。"""
    rl = _rl(1)
    rl.note_429("slow")
    assert rl.effective_rpm("slow") <= 1.0


def test_provider_buckets_are_isolated():
    rl = _rl(20, {"agnes": 8})
    rl.note_429("agnes")
    assert rl.effective_rpm("agnes") < 8
    assert rl.effective_rpm("deepseek") == 20.0, "agnes 被限流不许拖慢 deepseek"


# ── AIMD 恢复 ──

def test_recovery_needs_consecutive_successes():
    rl = _rl(20)
    rl.note_429("agnes")
    shrunk = rl.effective_rpm("agnes")
    for _ in range(_RPM_RECOVER_EVERY - 1):
        rl.note_ok("agnes")
    assert rl.effective_rpm("agnes") == shrunk, "不足一档不恢复"
    rl.note_ok("agnes")
    assert rl.effective_rpm("agnes") > shrunk, "攒够一档 → 乘性增"


def test_429_resets_success_streak():
    """刚攒几次成功又撞 429 → 进度清零, 不许"边撞边涨"。"""
    rl = _rl(20)
    rl.note_429("agnes")
    for _ in range(_RPM_RECOVER_EVERY - 1):
        rl.note_ok("agnes")
    shrunk = rl.effective_rpm("agnes")
    rl.note_429("agnes")
    assert rl.effective_rpm("agnes") < shrunk
    assert rl._ok_streak.get("agnes") == 0


def test_recovery_caps_at_base_and_clears_state():
    rl = _rl(20)
    rl.note_429("agnes")
    for _ in range(_RPM_RECOVER_EVERY * 20):
        rl.note_ok("agnes")
    assert rl.effective_rpm("agnes") == 20.0
    assert "agnes" not in rl._eff_rpm, "回到基准应清状态, 之后走纯基准路径"


def test_note_ok_without_shrink_is_noop():
    rl = _rl(20)
    rl.note_ok("deepseek")
    assert rl.effective_rpm("deepseek") == 20.0
    assert "deepseek" not in rl._eff_rpm


# ── 生效点: acquire 用的是有效速率 ──

def test_acquire_respects_shrunk_bucket():
    """收缩后桶容量变小 → 桶已满时 acquire 拿不到令牌 (排队而非硬发)。"""
    rl = _rl(20)
    for _ in range(10):
        rl.note_429("agnes")          # 20 → 0.6^n, 收敛到地板 _RPM_FLOOR=5
    assert rl.effective_rpm("agnes") == _RPM_FLOOR
    # 手动塞满地板个时间戳 (仍在 60s 窗口内)
    now = time.time()
    rl._timestamps["agnes"] = [now] * int(_RPM_FLOOR)
    assert asyncio.run(rl.acquire(timeout=0.05, provider="agnes")) is False


def test_acquire_ok_when_below_effective_limit():
    rl = _rl(20)
    assert asyncio.run(rl.acquire(timeout=1.0, provider="agnes")) is True


# ── 兜底: 排队超时不许伪造"请求过于频繁"当回复 (mini2 实测回归) ──

def test_no_fake_content_when_rate_limited():
    """acquire 超时必须 fail-open 放行, 不能返回一句占位文本当模型回复。

    现场 (2026-10-22 mini2): AIMD 降到地板 → acquire 连续超时 → 3 个调用点各自
    `return LLMResponse(content="请求过于频繁，请稍后再试")` → 上层把这句话当
    模型正文, JSON 修复/关键词提取各失败 111 次, 子代理 600s 只拿到 1 轮结果。
    """
    import inspect
    import core.engine.llm_backend as lb

    lines = inspect.getsource(lb).splitlines()
    # 只看可执行行 (注释里提到这个字符串是允许的, 便于讲清事故)
    code = [ln for ln in lines if not ln.lstrip().startswith("#")]
    offenders = [ln.strip() for ln in code if "请求过于频繁" in ln]
    assert not offenders, (
        "限流占位文本会以'成功回复'的身份流进上层, 必须改成 fail-open 放行: "
        + repr(offenders)
    )
    assert "fail-open 放行" in "\n".join(lines)
