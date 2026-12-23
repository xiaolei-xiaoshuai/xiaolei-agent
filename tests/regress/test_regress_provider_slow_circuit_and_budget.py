# tests/regress/test_regress_provider_slow_circuit_and_budget.py
"""修⑤ 回归守卫: provider 慢熔断 p95 窗口判定 (P1-2, 2026-11-04)
+ 修⑥ 回归守卫: 要求量预算/三帽 — agent 总量闸 + batch 上限 + 预算耗尽
  停发新调用 / 在飞放行 (P1-3, 2026-11-04)
+ 修⑦ 回归守卫: 子代理工具批起跑即刷活动戳 (缺口①, 2026-11-04)。

修⑤ 根因 (弱 provider「慢但一直成功」现场): 心跳只看成功与否 (Agnes 40~128s/次
全 ok → 绿灯 → 不故障转移), 节点预算内有效产出机会不足。修法: note_success
记每次成功延迟, 按 heartbeat_window 分段算 p95, 连续 N 段 p95 > 阈值
(默认 90s × 2 段) → slow_stalled=True (降并发/告警)。
  · env XIAOLEI_PROVIDER_SLOW_WINDOW (默认 90, <=0 关闭) /
    XIAOLEI_PROVIDER_SLOW_STREAK (默认 2, <1 关闭)。
  · 窗口内零成功 / p95 < 阈值 → streak 清零, slow_stalled=False。
  · 段样本 < 3 → 段 p95=None (样本太少不判, 防单次慢调用误触发)。

修⑥ 根因 (P1-3, JS 编排 >> 子代理 要求量): LLM 脚本写死循环 `for (...)
{ agent() }` 无限烧节点; 缺总量闸。修法:
  · agent_cap() (默认 100, XIAOLEI_WF_AGENT_CAP, <=0 关): 超帽抛
    WorkflowAgentCapError (对齐 Claude Code 文案「给循环加硬迭代上限」);
  · agent_budget() (默认 100, XIAOLEI_WF_AGENT_BUDGET, 0=关): 耗尽后停发
    新调用, 在飞节点放行跑完保留结果;
  · batch_cap() (默认 32, XIAOLEI_WF_BATCH_CAP, <=0 关): batch_agents 节点数
    超帽截断 + WARNING, 不整批拒收 (宁截断不误杀)。

修⑦ 根因 (缺口①, 长 read 批次之间 60s idle 误杀): 旧实现只在工具批**成功
结果**时刷活动戳, 批内执行期间 (一个 90s 的 shell 批次) idle 持续累加 →
60s idle 看门狗先判死。修法: 工具批**起跑**即 _touch_agent_activity (非全
静信号, 不给具体进展语义), 批内每个工具成功仍在原处单独刷 (成功才续命,
失败不刷, 旧语义不变)。
"""
import os

import pytest

# ── 修⑤ 慢熔断纯函数级 ─────────────────────────────────────────────────

import core.engine.provider_health as ph


def _make_heartbeat():
    return ph.ProviderHeartbeat()


def test_slow_circuit_disabled_when_env_zero(monkeypatch):
    """XIAOLEI_PROVIDER_SLOW_WINDOW=0 → slow_stalled 恒 False (回滚老行为)。"""
    monkeypatch.setenv("XIAOLEI_PROVIDER_SLOW_WINDOW", "0")
    hb = _make_heartbeat()
    import time as _t
    _now = _t.monotonic()
    # 记 40 次 120s 延迟 (远超默认 90s 阈值) → 仍不判慢 (旋钮关)
    for i in range(40):
        hb.note_success("slowp", now=_now + i * 2.0, latency_s=120.0)
    state = hb.slow_state("slowp", now=_now + 80.0)
    assert state["slow_stalled"] is False
    assert state["threshold"] == 0.0


def test_slow_circuit_triggered_by_p95_over_threshold(monkeypatch):
    """p95 > 90s 持续 2 段 (默认 streak) → slow_stalled=True。"""
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    # 段 0 (0~180s): 10 次 100s 延迟 → 段 max=100 > 90
    for i in range(10):
        hb.note_success("slowp", now=_t0 + i * 5.0, latency_s=100.0)
    # 段 1 (180~360s): 10 次 110s 延迟 → 段 max=110 > 90
    for i in range(10):
        hb.note_success("slowp", now=_t0 + 180.0 + i * 5.0, latency_s=110.0)
    state = hb.slow_state("slowp", now=_t0 + 360.0)
    assert state["slow_stalled"] is True, f"应判慢熔断, 实际 {state}"
    assert state["p95_s"] is not None and state["p95_s"] > 90.0


def test_slow_circuit_no_streak_when_fast(monkeypatch):
    """窗口内全部快调用 (p95 < 90s) → streak 清零, slow_stalled=False。"""
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    for i in range(20):
        hb.note_success("fastp", now=_t0 + i * 2.0, latency_s=10.0)
    state = hb.slow_state("fastp", now=_t0 + 40.0)
    assert state["slow_stalled"] is False
    assert state["slow_streak"] == 0


def test_slow_circuit_streak_resets_on_fast_segment(monkeypatch):
    """段 0 慢、段 1 快 → 段 1 清零 streak, 不累积到触发。"""
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    # 段 0 (0~180s): 10 次 100s
    for i in range(10):
        hb.note_success("mixp", now=_t0 + i * 5.0, latency_s=100.0)
    # 段 1 (180~360s): 10 次 5s (快 → 清零)
    for i in range(10):
        hb.note_success("mixp", now=_t0 + 180.0 + i * 5.0, latency_s=5.0)
    state = hb.slow_state("mixp", now=_t0 + 360.0)
    assert state["slow_stalled"] is False, (
        f"快段应清零 streak, 实际 {state}")
    assert state["slow_streak"] == 0


def test_slow_circuit_small_sample_not_judged(monkeypatch):
    """单段只有 2 个样本 → 段 p95=None (样本太少不判), 不误触发。"""
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    # 只 2 次慢调用 (段 0 内) → 样本 < 3 段不判
    hb.note_success("fewp", now=_t0 + 10.0, latency_s=500.0)
    hb.note_success("fewp", now=_t0 + 20.0, latency_s=500.0)
    state = hb.slow_state("fewp", now=_t0 + 180.0)
    assert state["slow_stalled"] is False, (
        f"样本 <3 不该判慢熔断, 实际 {state}")


def test_slow_circuit_no_success_no_slow(monkeypatch):
    """窗口内零成功 → slow_stalled=False, p95_s=None (没数据不判)。"""
    import time as _t
    hb = _make_heartbeat()
    state = hb.slow_state("neverp", now=_t.monotonic())
    assert state["slow_stalled"] is False
    assert state["p95_s"] is None


def test_slow_circuit_env_streak_override(monkeypatch):
    """XIAOLEI_PROVIDER_SLOW_STREAK=1 → 单段慢即触发 (放宽)。"""
    monkeypatch.setenv("XIAOLEI_PROVIDER_SLOW_STREAK", "1")
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    for i in range(5):
        hb.note_success("onewin", now=_t0 + i * 5.0, latency_s=200.0)
    state = hb.slow_state("onewin", now=_t0 + 25.0)
    assert state["slow_stalled"] is True


def test_slow_circuit_providers_lists_only_slow(monkeypatch):
    """slow_providers() 只列 slow_stalled=True 的 provider。

    样本需铺满 2 个窗口 (streak=2) 才触发: 窗口 0 (最新, 0~180s) +
    窗口 1 (180~360s) 各 10 个慢样本。
    """
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    # 窗口 1 (180~360s): 10 个 150s
    for i in range(10):
        hb.note_success("slowone", now=_t0 + 180.0 + i * 5.0, latency_s=150.0)
    # 窗口 0 (0~180s, 最新): 10 个 150s
    for i in range(10):
        hb.note_success("slowone", now=_t0 + i * 5.0, latency_s=150.0)
    # fastone: 2 窗口各 10 个快样本 (streak 清零)
    for i in range(10):
        hb.note_success("fastone", now=_t0 + 180.0 + i * 5.0, latency_s=3.0)
    for i in range(10):
        hb.note_success("fastone", now=_t0 + i * 5.0, latency_s=3.0)
    # now 取最后样本时刻 (样本全在此刻之前, 不越窗)
    _now = _t0 + 230.0
    names = hb.slow_providers(now=_now)
    assert "slowone" in names
    assert "fastone" not in names


def test_slow_circuit_reset_clears_latencies():
    """reset() 清 _success_latencies + _slow_streak (防跨测试串线)。"""
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    for i in range(10):
        hb.note_success("p", now=_t0 + i * 5.0, latency_s=100.0)
    hb.reset()
    state = hb.slow_state("p", now=_t0 + 50.0)
    assert state["p95_s"] is None
    assert state["slow_stalled"] is False


def test_slow_state_defaults():
    """env 未设 → 默认 90.0 / 2。"""
    for _k in ("XIAOLEI_PROVIDER_SLOW_WINDOW", "XIAOLEI_PROVIDER_SLOW_STREAK"):
        os.environ.pop(_k, None)
    assert ph.slow_window_threshold() == 90.0
    assert ph.slow_streak_windows() == 2


def test_note_success_without_latency_no_slow_side_effects():
    """note_success 不传 latency_s (旧调用方) → _success_latencies 不变, 行为兼容。"""
    import time as _t
    hb = _make_heartbeat()
    _t0 = _t.monotonic()
    hb.note_success("legacy")  # 无 latency
    state = hb.slow_state("legacy", now=_t0 + 10.0)
    assert state["p95_s"] is None
    assert state["slow_stalled"] is False


# ── 修⑥ 三帽 / 预算 ────────────────────────────────────────────────────

import core.multi_agent_v2.orchestration.exec_context as _ecc


def test_agent_cap_default_and_env():
    """agent_cap() 默认 100, env 覆盖, 0/负数=关 (回滚)。"""
    os.environ.pop("XIAOLEI_WF_AGENT_CAP", None)
    assert _ecc.agent_cap() == 100
    os.environ["XIAOLEI_WF_AGENT_CAP"] = "50"
    assert _ecc.agent_cap() == 50
    os.environ["XIAOLEI_WF_AGENT_CAP"] = "0"
    assert _ecc.agent_cap() == 0
    os.environ.pop("XIAOLEI_WF_AGENT_CAP", None)


def test_batch_cap_default_and_env():
    """batch_cap() 默认 32, env 覆盖, <=0 关。"""
    os.environ.pop("XIAOLEI_WF_BATCH_CAP", None)
    assert _ecc.batch_cap() == 32
    os.environ["XIAOLEI_WF_BATCH_CAP"] = "8"
    assert _ecc.batch_cap() == 8
    os.environ["XIAOLEI_WF_BATCH_CAP"] = "0"
    assert _ecc.batch_cap() == 0
    os.environ.pop("XIAOLEI_WF_BATCH_CAP", None)


def test_agent_budget_default_and_zero_disables():
    """agent_budget() 默认 100 (与 cap 同); 0 = 关预算 (纯 cap 模式)。"""
    os.environ.pop("XIAOLEI_WF_AGENT_BUDGET", None)
    assert _ecc.agent_budget() == 100
    os.environ["XIAOLEI_WF_AGENT_BUDGET"] = "0"
    assert _ecc.agent_budget() == 0
    os.environ.pop("XIAOLEI_WF_AGENT_BUDGET", None)


def test_check_agent_cap_raises_on_exceed():
    """超总量帽 → 抛 WorkflowAgentCapError (对齐克拉克 WorkflowAgentCapError 文案)。"""
    _ecc.reset_budget(0)
    import core.multi_agent_v2.orchestration.exec_context as _mod
    _mod._WF_BUDGET.reset(0)
    os.environ["XIAOLEI_WF_AGENT_CAP"] = "2"
    try:
        assert _ecc.check_agent_cap() == 1   # 总量 0, 第 1 个 OK
        _ecc.budget_consume()                # 起跑吃预算, 总量 → 1
        assert _ecc.check_agent_cap() == 2   # 总量 1, 第 2 个 OK
        _ecc.budget_consume()               # 总量 → 2
        with pytest.raises(_ecc.WorkflowAgentCapError) as exc_info:
            _ecc.check_agent_cap()          # 总量 2, 第 3 个超帽
        assert "XIAOLEI_WF_AGENT_CAP" in str(exc_info.value)
        assert "hard iteration bound" in str(exc_info.value)
    finally:
        os.environ.pop("XIAOLEI_WF_AGENT_CAP", None)
        _mod._WF_BUDGET.reset(0)


def test_check_agent_cap_disabled_returns_zero():
    """XIAOLEI_WF_AGENT_CAP=0 → check_agent_cap 返回 0 不抛 (回滚老行为)。"""
    import core.multi_agent_v2.orchestration.exec_context as _mod
    _mod._WF_BUDGET.reset(0)
    os.environ["XIAOLEI_WF_AGENT_CAP"] = "0"
    try:
        for _ in range(1000):
            assert _ecc.check_agent_cap() == 0
    finally:
        os.environ.pop("XIAOLEI_WF_AGENT_CAP", None)
        _mod._WF_BUDGET.reset(0)


def test_budget_exhausted_blocks_new_calls():
    """预算耗尽 (budget_remaining==0) → 停发新调用, 在飞放行跑完保留结果。"""
    import core.multi_agent_v2.orchestration.exec_context as _mod
    _mod._WF_BUDGET.reset(2)   # 预算 2
    assert _ecc.budget_remaining() == 2 or _mod._WF_BUDGET._budget_remaining == 2
    _ecc.budget_consume()
    _ecc.budget_consume()
    # 预算耗尽
    assert _mod._WF_BUDGET.budget_remaining == 0
    # 在飞计数 = 2 (未收尾前仍算在飞, 放行跑完保留结果)
    assert _mod._WF_BUDGET.in_flight == 2
    _ecc.wf_budget_exit()
    _ecc.wf_budget_exit()
    assert _mod._WF_BUDGET.in_flight == 0


def test_reset_budget_clears_counters():
    """reset_budget(0) 清零总量/在飞, 预算关。"""
    import core.multi_agent_v2.orchestration.exec_context as _mod
    _mod._WF_BUDGET.reset(50)
    _ecc.budget_consume()
    assert _mod._WF_BUDGET.total == 1
    _ecc.reset_budget(0)
    assert _mod._WF_BUDGET.total == 0
    assert _mod._WF_BUDGET.in_flight == 0
    assert _mod._WF_BUDGET.budget_remaining == 0


def test_workflow_agent_cap_error_message():
    """WorkflowAgentCapError 文案教用户加硬迭代上限 (对齐克拉克)。"""
    err = _ecc.WorkflowAgentCapError(101, 100)
    assert "agent() call #101" in str(err)
    assert "cap 100" in str(err)
    assert "hard iteration bound" in str(err)
    assert "XIAOLEI_WF_AGENT_CAP" in str(err)


# ── 修⑦ 工具批起跑续命 (源码级 + 行为级) ─────────────────────────────

def test_react_core_touches_activity_on_batch_start():
    """源码级: 工具批起跑处 (execute_tool_calls_parallel 之前) 调 _touch_agent_activity。

    修⑦ 红线: 旧实现只在批**成功结果**时刷 (react_core.py:4283 注释), 批内执行
    期间 (长 read 批次) idle 持续累加 → 60s 看门狗误杀。新实现在批**起跑**就刷,
    「工具在飞 = 非空闲 defer」。
    """
    import core.multi_agent_v2.agents.react_core as _rc
    src = open(_rc.__file__, encoding="utf-8").read()
    # 找工具批起跑标记 (execute_tool_calls_parallel 调用点), 前 3000 字内
    # 必须有 _touch_agent_activity (且**先于** execute_tool_calls_parallel)
    idx = src.find("execute_tool_calls_parallel(")
    assert idx > 0, "未找到工具批执行点"
    _pre = src[max(0, idx - 3000):idx]
    assert "_touch_agent_activity" in _pre, (
        "修⑦ 红线: 工具批起跑必须 _touch_agent_activity (非全静信号), "
        "防长 read 批次之间 60s idle 误杀; 现有实现漏了起跑刷")
    assert "修⑦" in _pre or "起跑" in _pre, (
        "工具批起跑 _touch_agent_activity 必须带修⑦注释 (单一来源纪律)")


def test_react_core_batch_success_still_touches_activity():
    """修⑦ 不破坏旧语义: 批内每个工具**成功**仍在原处 (react_core:4283 注释) 刷活动戳。"""
    import core.multi_agent_v2.agents.react_core as _rc
    src = open(_rc.__file__, encoding="utf-8").read()
    # 旧的成功刷 (工具结果循环里) 必须还在 — 修⑦ 只加起跑, 不减成功
    _i = src.find("_touch_agent_activity(ctx)  # 子代理空闲看门狗: LLM 成功回复刷新活动戳")
    _i2 = src.find("if ok:\n                    _touch_agent_activity(ctx)")
    assert _i > 0 or _i2 > 0, (
        "修⑦ 不能删旧的成功刷活动戳 (LLM 成功/工具成功两处保留)")


def test_react_core_batch_start_touch_is_best_effort():
    """修⑦ 起跑刷活动戳必须 best-effort (异常吞掉), 不影响批执行。"""
    import core.multi_agent_v2.agents.react_core as _rc
    src = open(_rc.__file__, encoding="utf-8").read()
    _i = src.find("execute_tool_calls_parallel(")
    _pre = src[max(0, _i - 1500):_i]
    # 起跑刷的那段必须有 try/except (best-effort 红线)
    _seg_start = _pre.rfind("if ctx is not None:")
    _seg = _pre[_seg_start:] if _seg_start >= 0 else _pre
    assert "try:" in _seg and "except Exception:" in _seg, (
        "修⑦ 红线: 工具批起跑 _touch_agent_activity 必须 try/except 包, "
        "异常吞掉不拦批执行")


def test_react_core_idle_watchdog_threshold_unchanged():
    """修⑦ 不改 60s idle 阈值 — 续命靠起跑刷活动戳, 阈值保持单源。"""
    import core.multi_agent_v2.agents.subagent.spawn as _sp
    assert _sp._SUBAGENT_IDLE_TIMEOUT == 60, (
        "修⑦ 不该改 60s idle 阈值 (续命靠活动戳, 阈值是单源)")
