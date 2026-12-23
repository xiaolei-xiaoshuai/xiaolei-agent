"""W1 子代理首调守卫 — 2026-10-20 迁移: "60s 判死" → "自适应预算 + 超时挂起"

迁移原因 (deerflow 分析事故, 2026-10-20 16:13, 真实现场):
  旧契约 (2026-10-08 W1): 子代理"未起步 + 首调"固定收紧到 60s, 超时打
  exit_reason=subagent_first_call_stall → spawn state=error。目的是别白烧 300s。
  但实测 Agnes 在 4 个子代理并发时 TTFT = 10.5 / 23.3 / 68.3 / 69.3s
  (4 并发 × 7.2k 字符 system prompt, 2026-10-20 实测), 两条越过 60s →
  4 个子代理全灭。它们不是死了, 只是排队慢 —— "等得久"被判成"失败了"。

新契约 (A+B):
  A. 预算自适应: clamp(base 120s + 15s×在飞数 + 2.5×近3次成功延迟中位数, base, 180);
     env: XIAOLEI_SUBAGENT_FIRST_CALL_BASE / XIAOLEI_SUBAGENT_FIRST_CALL_MAX。
  B. 首调超时 → exit_reason=llm_unavailable_suspended +
     _llm_suspended_cause="first_call_timeout" (不再 state=error);
     spawn 落 state=interrupted + _llm_suspended{resumable, cause, budget_s} → 可重派/-c 续接。
  C. 仍然 success=False / PHASE_BLOCKED / 未完成类 (不会被当成正常完成)。
保留:
  - subagent_first_call_stall 仍在失败类/阻塞表 — 老 partial、老快照、老续接仍带这个
    reason, 语义不变 (向后兼容), 不是死代码清理对象。
  - W2: analyze SKILL.md 的委派方法论断言 (原样保留)。

守卫点:
  - 预算函数纯逻辑 (默认 120 / 并发加成 / 中位数加成 / 封顶 / env 覆盖)
  - 真实事故样本 68-69s 必须落在预算内 (回归的"为什么")
  - react_core 源码: 用 _subagent_first_call_budget(), 旧固定预算不得回潮
  - 超时分支: 挂起 reason + cause; 普通超时仍 llm_timeout
  - spawn: 挂起 → interrupted + resumable + cause 文案 (可重派)
  - phase_machine / task_continuation: 挂起归 BLOCKED / 未完成类
"""
import inspect
import os

import pytest

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
from core.multi_agent_v2.agents.subagent import phase_machine
from core.multi_agent_v2.agents.subagent.phase_machine import (
    PHASE_BLOCKED,
    _PHASE_TARGETS,
)
import core.multi_agent_v2.agents.react_core as react_core_mod


@pytest.fixture(autouse=True)
def _isolate_first_call_budget(monkeypatch):
    """预算函数读模块级在飞计数 + 延迟窗口 → 每测试隔离, 顺序无关。"""
    monkeypatch.setattr(react_core_mod, "_LLM_INFLIGHT", 0)
    monkeypatch.delenv("XIAOLEI_SUBAGENT_FIRST_CALL_BASE", raising=False)
    monkeypatch.delenv("XIAOLEI_SUBAGENT_FIRST_CALL_MAX", raising=False)
    react_core_mod._LLM_LATENCY.clear()
    yield
    react_core_mod._LLM_LATENCY.clear()


class TestAdaptiveBudget:
    """A: 预算纯函数 (无 LLM 调用, 直接断言数值)。"""

    def test_default_budget_is_120(self):
        # 单发无并发、无历史样本 → 120s (旧值 60s 会误杀实测 68-69s 的场景)
        assert react_core_mod._subagent_first_call_budget() == 120.0

    def test_inflight_adds_15s_each(self, monkeypatch):
        # 3 个并发在飞 → 120 + 45
        monkeypatch.setattr(react_core_mod, "_LLM_INFLIGHT", 3)
        assert react_core_mod._subagent_first_call_budget() == 165.0

    def test_observed_latency_lifts_budget(self):
        # provider 整体变慢: 近 3 次成功都在 80s → 2.5×80=200 → 封顶 180
        for _ in range(3):
            react_core_mod._LLM_LATENCY.append(80.0)
        assert react_core_mod._subagent_first_call_budget() == 180.0

    def test_single_sample_does_not_lift(self):
        # 少于 3 个样本不启用中位数项 (防单个慢样本把预算抬满)
        react_core_mod._LLM_LATENCY.append(300.0)
        assert react_core_mod._subagent_first_call_budget() == 120.0

    def test_cap_is_180(self, monkeypatch):
        monkeypatch.setattr(react_core_mod, "_LLM_INFLIGHT", 10)
        assert react_core_mod._subagent_first_call_budget() == 180.0

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SUBAGENT_FIRST_CALL_BASE", "90")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_FIRST_CALL_MAX", "150")
        monkeypatch.setattr(react_core_mod, "_LLM_INFLIGHT", 4)  # 90+60=150 → 恰好封顶
        assert react_core_mod._subagent_first_call_budget() == 150.0

    def test_real_incident_latency_is_covered(self):
        """2026-10-20 实测的 4 并发 TTFT (68.3 / 69.3s) 必须落在默认预算内。"""
        assert react_core_mod._subagent_first_call_budget() >= 69.3


class TestFirstCallWiring:
    """接线: 函数存在不够, 必须在真实超时路径上被调用。"""

    def test_uses_adaptive_budget_function(self):
        src = inspect.getsource(react_core_mod)
        assert "_llm_timeout = _subagent_first_call_budget()" in src

    def test_old_fixed_60s_budget_must_not_come_back(self):
        src = inspect.getsource(react_core_mod)
        assert "_SUBAGENT_IDLE_TIMEOUT + min(_429_remaining" not in src, (
            "旧固定 60s 预算回潮 — 并发扇出下会再次误杀慢 provider")

    def test_timeout_suspends_not_errors(self):
        src = inspect.getsource(react_core_mod)
        assert 'ctx.exit_reason = "llm_unavailable_suspended"' in src
        assert 'ctx._llm_suspended_cause = "first_call_timeout"' in src
        # 普通超时 (主代理 / 已起步子代理) 仍走 llm_timeout, 不得被改成挂起
        assert 'ctx.exit_reason = "llm_timeout"' in src

    def test_inflight_and_latency_are_sampled(self):
        src = inspect.getsource(react_core_mod)
        assert "_LLM_INFLIGHT += 1" in src
        assert "_LLM_LATENCY.append(" in src


class TestFirstCallTimeoutBehaviour:
    """行为级守卫 (不只读源码): 真跑 on_llm_invoke, 让 LLM 挂住 → 必须挂起。"""

    @pytest.mark.asyncio
    async def test_hanging_first_call_suspends(self, monkeypatch, tmp_path):
        import asyncio

        from core.engine import llm_backend
        from core.multi_agent_v2.agents.middleware import RunContext
        from core.multi_agent_v2.agents.react_core import ReActCoreMiddleware

        # 把预算压到 1s, 让"慢 provider"在测试里 1s 就撞线 (不真等 120s)
        monkeypatch.setenv("XIAOLEI_SUBAGENT_FIRST_CALL_BASE", "1")
        monkeypatch.setenv("XIAOLEI_SUBAGENT_FIRST_CALL_MAX", "1")

        class _HangRouter:
            model = "mock"

            def is_available(self):
                return True

            async def chat_stream_compat(self, messages, **kwargs):
                await asyncio.sleep(30)      # 永不返回, 模拟 provider 排队

        monkeypatch.setattr(llm_backend, "get_llm_router", lambda: _HangRouter())
        monkeypatch.chdir(tmp_path)

        ctx = RunContext("测试任务")
        ctx._pending_messages = [{"role": "system", "content": "系统提示"}]
        ctx.tool_results = []
        ctx._pending_tool_calls = []
        ctx._tool_cache = []
        ctx._is_subagent = True          # 子代理 + 无成功工具 → 首调路径

        await ReActCoreMiddleware().on_llm_invoke(ctx)

        assert ctx.interrupted is True
        assert ctx.exit_reason == "llm_unavailable_suspended", (
            f"首调超时必须挂起 (可重派), 不能判死: {ctx.exit_reason!r}")
        assert getattr(ctx, "_llm_suspended_cause", "") == "first_call_timeout"
        assert "可重派" in (ctx.last_error or ""), ctx.last_error
        # 在飞计数必须回零, 否则后续预算会虚高
        assert react_core_mod._LLM_INFLIGHT == 0


class TestSuspensionVerdict:
    def test_suspended_is_failure_class(self):
        # 挂起不是完成 — 主代理不能把它当成功结果
        assert "llm_unavailable_suspended" in react_core_mod._FAILURE_EXIT_REASONS
        assert react_core_mod._result_success("", "llm_unavailable_suspended") is False
        assert react_core_mod._result_success("半截总结", "llm_unavailable_suspended") is False

    def test_legacy_stall_reason_still_failure_class(self):
        # 兼容: 老 partial / 老快照仍带 subagent_first_call_stall
        assert "subagent_first_call_stall" in react_core_mod._FAILURE_EXIT_REASONS
        assert react_core_mod._result_success("", "subagent_first_call_stall") is False
        assert react_core_mod._result_success("半截总结", "subagent_first_call_stall") is False


class TestSpawnSuspendBranch:
    def test_spawn_maps_suspended_to_interrupted_resumable(self):
        src = inspect.getsource(spawn_mod.spawn_subagent)
        i = src.find('result.get("exit_reason") == "llm_unavailable_suspended"')
        assert i != -1, "spawn 缺少 llm_unavailable_suspended 分支"
        seg = src[i:i + 2500]
        assert 'session.state = "interrupted"' in seg, "挂起必须是 interrupted, 不是 error"
        assert 'session.metadata["_llm_suspended"]' in seg
        assert '"resumable": True' in seg
        assert '"cause": _susp_cause' in seg

    def test_first_call_cause_is_actionable(self):
        src = inspect.getsource(spawn_mod.spawn_subagent)
        assert 'if _susp_cause == "first_call_timeout"' in src
        assert "可重派" in src, "首调超时文案必须告诉主代理可重派/自行批量读"

    def test_suspend_branch_sits_before_success_path(self):
        src = inspect.getsource(spawn_mod.spawn_subagent)
        i_susp = src.find('"llm_unavailable_suspended"')
        i_ok = src.find("elif success and output")
        assert i_susp != -1 and i_ok != -1
        assert i_susp < i_ok, "挂起判定必须前置于成功路径"


class TestPhaseMachineSuspended:
    def test_suspended_maps_to_blocked(self):
        assert _PHASE_TARGETS["llm_unavailable_suspended"] == PHASE_BLOCKED

    def test_next_phase_walks_to_blocked(self):
        from core.multi_agent_v2.agents.subagent.phase_machine import next_phase
        assert next_phase("acting", "llm_unavailable_suspended") == PHASE_BLOCKED

    def test_suspended_is_unfinished_class(self):
        from core.memory.task_continuation import (
            _COMPLETED_EXIT_REASONS,
            _is_unfinished_exit_reason,
        )
        assert "llm_unavailable_suspended" not in _COMPLETED_EXIT_REASONS
        assert _is_unfinished_exit_reason("llm_unavailable_suspended") is True


class TestLegacyStallCompatibility:
    """旧 reason 的契约保持 (老 partial / 老会话续接)。"""

    def test_legacy_stall_still_blocked(self):
        assert "subagent_first_call_stall" in _PHASE_TARGETS
        assert _PHASE_TARGETS["subagent_first_call_stall"] == PHASE_BLOCKED

    def test_legacy_stall_is_unfinished(self):
        from core.memory.task_continuation import (
            _COMPLETED_EXIT_REASONS,
            _is_unfinished_exit_reason,
        )
        assert "subagent_first_call_stall" not in _COMPLETED_EXIT_REASONS
        assert _is_unfinished_exit_reason("subagent_first_call_stall") is True

    def test_legacy_spawn_branch_kept(self):
        # 老快照恢复时仍可能带这个 reason, 分支不能删
        src = inspect.getsource(spawn_mod.spawn_subagent)
        assert 'result.get("exit_reason") == "subagent_first_call_stall"' in src


class TestW2AnalyzeSkillMethodology:
    """W2: analyze SKILL.md body 含委派优先方法论 — 让模型敢选并行子代理。"""

    @staticmethod
    def _skill_body() -> str:
        # react_core.py = <root>/core/multi_agent_v2/agents/react_core.py → 需上溯 4 级到 repo 根
        _root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(react_core_mod.__file__)))))
        path = os.path.join(_root, "skills", "analysis", "analyze", "SKILL.md")
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        # 剥离 frontmatter, 只断言 body (frontmatter 走顶层 k:v, body 是自由文本)
        parts = content.split("---", 2)
        return parts[2] if len(parts) >= 3 else content

    def test_delegation_first_rule_present(self):
        body = self._skill_body()
        # 触发条件: 50 文件 / 跨目录 / 高耗时 之一即委派
        assert "50" in body
        assert "orchestrate" in body, "W2 必须补 orchestrate (旧版只有 task)"
        assert "task" in body
        # 明确禁止串行 read_file 逐文件推进
        assert "read_file" in body
        assert "串行" in body or "serial" in body.lower()

    def test_parallel_subagent_range_documented(self):
        body = self._skill_body()
        # 3-8 个并行子代理的组织口径
        assert "3" in body and "8" in body


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-v"]))
