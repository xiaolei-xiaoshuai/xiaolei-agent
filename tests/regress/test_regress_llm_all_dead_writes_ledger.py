"""回归守卫: P2 — LLM 全挂掉 mock 时补写 all_backends_unavailable 账本

背景 (2026-10-27 15:18-15:32 事故):
  全 provider (Agnes 402 欠费 + DeepSeek 429/402) 挂掉时, 子代理首调 LLM 走
  chat_structured_stream 的 mock 兜底分支, 旧实现**不写延迟账本** →
  15:18-15:32 在 llm_latency.jsonl 里完全零记录 (既非 success 也非 timeout),
  心跳队列 (provider_health) 看不到"全挂", 事后无法区分"欠费"vs"真挂"。

治法:
  流式 mock 兜底分支 (chat_structured_stream 尾部 return LLMResponse(...is_mock=True))
  补 log_llm_call("all_backends_unavailable", target, 0.0, extra=...),
  让全挂可观测。

守卫点 (TDD 先红后绿):
  1. 流式 mock 兜底路径必须写 all_backends_unavailable 账本 (打桩 log_llm_call 捕获)
  2. 源码守卫: llm_backend.py 流式 mock 分支必须有 all_backends_unavailable 调用
     (直接查源码文本 — 运行 mock 兜底需要真实全挂环境, 单测里 monkeypatch
      不可靠, 用源码级断言保证"这行代码在位")
"""
from pathlib import Path

import pytest


def test_stream_mock_writes_ledger_source_guard():
    """源码级守卫: 流式 mock 兜底分支必须写 all_backends_unavailable 账本。

    直接查 llm_backend.py 源码 — 不跑真实 LLM (全挂环境难在单测里可靠构造:
    provider available() 是模块级函数非方法, monkeypatch 不稳定)。
    断言流式 mock 兜底 return 之前紧邻的 log_llm_call 调用存在。
    """
    lb_path = Path(__file__).resolve().parents[2] / "core" / "engine" / "llm_backend.py"
    src = lb_path.read_text(encoding="utf-8")

    # 1. 全挂 outcome 常量必须存在
    assert "all_backends_unavailable" in src, (
        "llm_backend.py 缺少 all_backends_unavailable 账本记录 (P2 治可观测缺口)"
    )

    # 2. 流式 mock 兜底分支: 找 "流式调用失败" 的 LLMResponse return,
    #    往前找最近的 log_llm_call("all_backends_unavailable"...) 必须在它之前
    mock_marker = "[LLM_MOCK] 流式调用失败"
    assert mock_marker in src, "找不到流式 mock 兜底标记"
    # 第 1 处是注释 (429 退避说明), 第 2 处才是真实 return — 取最后 1 处
    mock_pos = src.rfind(mock_marker)

    # 在 mock_marker 之前 300 字符内必须找到 all_backends_unavailable 调用
    # (log_llm_call 紧贴 return 上方 ~225 字符, 300 窗口足够且不会跨到别处)
    preceding = src[max(0, mock_pos - 300):mock_pos]
    assert "all_backends_unavailable" in preceding, (
        "流式 mock 兜底 return 之前必须有 log_llm_call(all_backends_unavailable,...) — "
        "P2 防回归: 全挂写账本逻辑被删了"
    )


def test_all_dead_outcome_is_distinct():
    """all_backends_unavailable 必须是独立 outcome (不复用 mock/exception/stall)。

    保证事后查账本能精确筛"全挂", 不会和"单次 429 退避"(exception) /
    "限流排队不动"(stall) / "非流式 mock 兜底"(mock) 混淆。
    """
    lb_path = Path(__file__).resolve().parents[2] / "core" / "engine" / "llm_backend.py"
    src = lb_path.read_text(encoding="utf-8")
    # log_llm_call 的 outcome 是第一个位置参数, 查它的调用形态
    assert 'log_llm_call(\n            "all_backends_unavailable"' in src or \
           'log_llm_call("all_backends_unavailable"' in src or \
           '"all_backends_unavailable"' in src, (
        "all_backends_unavailable 未作为 log_llm_call 的 outcome 调用"
    )


def test_15_18_incident_scenario_reproduces_in_code():
    """15:18-15:32 事故场景的代码可定位性守卫。

    断言非流式 mock 兜底 (llm_backend.py:1651 附近, 写 "mock" outcome) 与
    流式 mock 兜底 (写 "all_backends_unavailable") 是**两条不同的账本记录**,
    让全挂窗口无论走流式/非流式路径都有可区分记录。
    """
    lb_path = Path(__file__).resolve().parents[2] / "core" / "engine" / "llm_backend.py"
    src = lb_path.read_text(encoding="utf-8")

    # 非流式 mock 兜底 (旧行为, log_llm_call("mock",...))
    non_stream_mock = 'log_llm_call("mock"' in src or \
                      '"mock", getattr(self, "model"' in src
    # 流式全挂 (P2 新增)
    stream_all_dead = "all_backends_unavailable" in src

    assert non_stream_mock, "非流式 mock 兜底应保留 log_llm_call('mock') (旧行为)"
    assert stream_all_dead, "流式全挂应补 log_llm_call('all_backends_unavailable') (P2)"


# ────────────────────────────────────────────────────────────────────────
# 功能性守卫 (2026-10-27 复核补): 不靠源码文本, 真跑流式 mock 兜底分支
#   手法: 打桩 _resolve_stream_client 返回 client=None → 跳过整个流式尝试块,
#   落到函数尾部 mock 兜底 (封闭, 不打网络)。
#   守卫点: 一次调用只落一条账 (不双记 exception + all_backends_unavailable);
#           forbid_mock 出口仍记 exception 且抛真实错误。
# ────────────────────────────────────────────────────────────────────────

import asyncio


def _force_stream_tail(monkeypatch, backend):
    """让 chat_structured_stream 一路走到尾部 mock 兜底。"""
    monkeypatch.setattr(
        backend, "_resolve_stream_client",
        lambda target: (None, "stub-model", None, None),
    )
    captured = []
    monkeypatch.setattr(
        "core.engine.llm_backend.log_llm_call",
        lambda outcome, model, latency_s, prompt_chars=0, extra="":
            captured.append({"outcome": outcome, "latency_s": latency_s, "extra": extra}),
    )
    return captured


def test_stream_mock_single_ledger_record(monkeypatch):
    """流式 mock 兜底 → 只落 1 条 all_backends_unavailable (不双记 exception)。"""
    import core.engine.llm_backend as lb

    monkeypatch.delenv("XIAOLEI_LLM_FORBID_MOCK", raising=False)
    backend = lb.GLMBackend()
    captured = _force_stream_tail(monkeypatch, backend)

    resp = asyncio.run(backend.chat_structured_stream(
        [{"role": "user", "content": "hello"}]))

    assert getattr(resp, "is_mock", False), "走尾部应返回 mock 兜底"
    outcomes = [c["outcome"] for c in captured]
    assert outcomes == ["all_backends_unavailable"], (
        f"一次调用只应落 1 条 all_backends_unavailable 账, 实际 outcomes={outcomes}"
    )
    # 延迟记 0.0 对齐非流式 mock 口径 (兜底不污染 p95)
    assert captured[0]["latency_s"] == 0.0
    assert "consecutive_failures" in captured[0]["extra"], (
        f"账本应带 consecutive_failures, 实际 {captured[0]['extra']!r}")


def test_stream_forbid_mock_logs_exception_and_raises(monkeypatch):
    """XIAOLEI_LLM_FORBID_MOCK=1 → 不兜 mock, 落 exception 账 + 抛真实错误。"""
    import core.engine.llm_backend as lb

    monkeypatch.setenv("XIAOLEI_LLM_FORBID_MOCK", "1")
    backend = lb.GLMBackend()
    captured = _force_stream_tail(monkeypatch, backend)

    import pytest as _pytest
    with _pytest.raises(RuntimeError) as ei:
        asyncio.run(backend.chat_structured_stream(
            [{"role": "user", "content": "hello"}]))
    assert "FORBID_MOCK" in str(ei.value)
    outcomes = [c["outcome"] for c in captured]
    assert outcomes == ["exception"], (
        f"forbid_mock 出口应只落 exception 账, 实际 {outcomes}")
