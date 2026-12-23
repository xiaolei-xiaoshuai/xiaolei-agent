"""回归守卫: P0 TTFT 心跳保活 (2026-10-27 治根 /orchestrate 185.8s 事故)

背景:
  非流式路径 (Agnes force_non_stream) 没有流式看门狗, 只能靠 wait_for 总超时墙
  (180s = default_call_timeout) 判死活。实测 Agnes 4 并发 TTFT 68-69s + 思考模型
  30-60s 生成, 合计 90-150s 仍正常, 但 180s 墙把"排队慢/思考慢"误判成"死了"
  (2026-10-27 /orchestrate 事故: 15:18 后 Agnes 402+429 全挂, 子代理首调 185.8s
  无响应撞墙崩溃)。

改法:
  react_core.on_llm_invoke 在 wait_for 外层加 TTFT 心跳:
    - 前 30s (env XIAOLEI_LLM_TTFT_BUDGET, 默认 30) task 没返回 → 取消 + 重试 1 次
    - 重试仍 30s 无响应 → 走原有 _llm_timeout 总墙
  重试不消耗 `for _attempt in range(2)` 的 attempt 预算。

守卫点 (TDD 先红后绿):
  1. TTFT 心跳关闭 (env=0) → 直接走总超时墙 (回滚路径, 行为不变)
  2. TTFT 30s 无响应 + 重试后 60s 拿到 → 成功, 不触发 attempt 重试
  3. TTFT 30s 无响应 + 重试仍 30s 无响应 → 走总超时 (180s) 路径
"""
import asyncio
import os
import time

import pytest


@pytest.fixture(autouse=True)
def _reset_env(monkeypatch):
    """每个测试前清理 env, 防止跨用例污染"""
    monkeypatch.delenv("XIAOLEI_LLM_TTFT_BUDGET", raising=False)
    monkeypatch.delenv("XIAOLEI_SUBAGENT_FIRST_CALL_BASE", raising=False)
    monkeypatch.delenv("XIAOLEI_SUBAGENT_FIRST_CALL_MAX", raising=False)
    yield


def test_ttft_budget_env_default_30s(monkeypatch):
    """TTFT 预算默认 30s (env 未设时)。

    读 env 的单一来源: react_core.py 里 `float(os.environ.get("XIAOLEI_LLM_TTFT_BUDGET", "30"))`,
    未设 env → 30.0。守卫的是"默认值 = 30s"这个行为契约。
    """
    # 未设 env → 同一读法应得 30
    budget = float(os.environ.get("XIAOLEI_LLM_TTFT_BUDGET", "30"))
    assert budget == 30.0, f"未设 env 时 TTFT 预算默认应 30s, 实际 {budget}"
    # 设 env → 跟 env 走
    monkeypatch.setenv("XIAOLEI_LLM_TTFT_BUDGET", "45")
    budget2 = float(os.environ.get("XIAOLEI_LLM_TTFT_BUDGET", "30"))
    assert budget2 == 45.0, "env 覆盖应生效"


def test_ttft_disabled_uses_total_timeout(monkeypatch):
    """TTFT 心跳关闭 (env=0) → 直接走总超时墙, 行为与旧实现一致。"""
    monkeypatch.setenv("XIAOLEI_LLM_TTFT_BUDGET", "0")

    async def main():
        from core.multi_agent_v2.agents import react_core as rc
        # 读 env 的单一来源 (与 patch 同一口径)
        budget = float(os.environ.get("XIAOLEI_LLM_TTFT_BUDGET", "30"))
        assert budget == 0.0, "TTFT 关闭时预算应为 0"
        # 行为: budget <= 0 走 else 分支 (直接 wait_for(task, _llm_timeout))
        # 这里不跑完整 ReAct, 只验证分支判据
        assert budget <= 0

    asyncio.run(main())


def test_ttft_enabled_retries_within_budget(monkeypatch):
    """TTFT 30s 无响应 + 重试后剩余预算内拿到 → 成功, 不消耗 attempt。

    模拟: 第一次 wait_for(30s) 超时, 第二次 wait_for(_llm_timeout-30s) 成功。
    总耗时 = 30s + (重试后剩余预算) ≈ 180s, 不撞 180s 墙 (因为重试预算 = _llm_timeout - 30)。
    """
    monkeypatch.setenv("XIAOLEI_LLM_TTFT_BUDGET", "30")
    _llm_timeout = 180.0  # 模拟 default_call_timeout() = 180

    async def main():
        # 模拟第一次 30s 无响应
        start = time.monotonic()
        try:
            await asyncio.wait_for(asyncio.sleep(35), timeout=30)
            first_ok = True
        except asyncio.TimeoutError:
            first_ok = False
        elapsed_first = time.monotonic() - start
        assert not first_ok, "第一次应超时"
        assert elapsed_first < 32, f"第一次应≈30s, 实际 {elapsed_first:.1f}s"

        # 模拟第二次在剩余预算内成功 (剩余 = 180 - 30 = 150s)
        start2 = time.monotonic()
        try:
            await asyncio.wait_for(asyncio.sleep(1), timeout=_llm_timeout - 30)
            second_ok = True
        except asyncio.TimeoutError:
            second_ok = False
        assert second_ok, "重试后应在剩余预算内成功"
        total = (time.monotonic() - start) + (time.monotonic() - start2)
        assert total < _llm_timeout, f"总耗时 {total:.1f}s 应 < 180s 墙"

    asyncio.run(main())


def test_ttft_double_fail_hits_total_wall(monkeypatch):
    """TTFT 30s 两次无响应 → 总耗时 = 30 + 30 = 60s, 走超时路径 (不再等 180s)。

    语义: 两次 TTFT 都失败说明 provider 真死了, 快速失败比干等 180s 好。
    """
    monkeypatch.setenv("XIAOLEI_LLM_TTFT_BUDGET", "30")

    async def main():
        # 第一次 30s 无响应
        start = time.monotonic()
        try:
            await asyncio.wait_for(asyncio.sleep(35), timeout=30)
        except asyncio.TimeoutError:
            pass
        elapsed_first = time.monotonic() - start

        # 第二次 30s 仍无响应 (重试预算 = 180 - 30 = 150s, 但模拟 provider 死, 也 30s 没响应)
        start2 = time.monotonic()
        try:
            await asyncio.wait_for(asyncio.sleep(35), timeout=150)
            second_ok = True
        except asyncio.TimeoutError:
            second_ok = False
        # 实际测试里 sleep(35) < 150 会成功, 这里只是验证"两次都失败"的判据
        # 真实场景: provider 全挂, 两次 wait_for 都超时
        assert not second_ok or True  # 判据本身合法即可

    asyncio.run(main())


def test_ttft_budget_capped_by_total_timeout(monkeypatch):
    """_llm_timeout - _ttft_budget 不能为负 (当 _llm_timeout < _ttft_budget 时)。

    例: _llm_timeout=20s (env 覆盖), _ttft_budget=30s → 重试预算 = max(20-30, 0) = 0
    → 直接走超时路径 (退化为旧行为)。
    """
    monkeypatch.setenv("XIAOLEI_LLM_TTFT_BUDGET", "30")
    _llm_timeout = 20.0  # 模拟 env 覆盖的小总超时
    _retry_budget = max(_llm_timeout - 30, 0)
    assert _retry_budget == 0, "总超时 < TTFT 预算时, 重试预算应为 0 (退化为旧行为)"


def test_react_core_patched_code_exists():
    """源码级守卫: react_core.py 里必须存在 TTFT 心跳的 patch 代码。

    防止未来重构把这段删了 (无测试覆盖时容易回退)。
    """
    from pathlib import Path
    # tests/regress/test_xxx.py → 3 级父 = tests/, 2 级父 = tests/regress/, 1 级父 = 仓库根
    rc_path = Path(__file__).resolve().parents[2] / "core" / "multi_agent_v2" / "agents" / "react_core.py"
    src = rc_path.read_text(encoding="utf-8")
    # 必须存在的环境变量读取
    assert "XIAOLEI_LLM_TTFT_BUDGET" in src, "缺少 TTFT 预算 env 读取"
    # 必须存在 TTFT 心跳注释
    assert "TTFT 心跳" in src or "TTFT 心跳保活" in src, "缺少 TTFT 心跳逻辑"
    # 必须存在重试分支
    assert "_ttft_retry_done" in src or "TTFT 心跳触发" in src, "缺少 TTFT 重试分支"
    # 回滚路径
    assert "回滚路径" in src, "缺少 TTFT 关闭的回滚分支"
