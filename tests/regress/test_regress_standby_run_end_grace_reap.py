# tests/regress/test_regress_standby_run_end_grace_reap.py
"""回归守卫: run 边界 TTL 免疫 + run 结束宽限 (方案动作 2, 2026-11-20)。

来源: 用户拍板「只要在任务结束过后才能死……平常状态不死，就是静默等待，
直到任务完成结束」(方案见 Hermes执行记录/2026-11-20-节点Agent静默待机与
质检判词自修方案.md, 动作 2)。

根因 (T5 四洞之③④): 旧 600s TTL 是「死亡点」—— run 还在跑，在架 agent 到点
就被 gc 回收 reset；一次长编排 (国际象棋级 38min 写入) 的「静默待机 agent」
全被 T5 自己的 TTL 沿途杀光。
修法:
  - AgentPool._run_depth / on_run_start() / on_run_end() (单一来源在 js_workflow
    ClaudeCodeWorkflow.run 最外层 wrapper; 嵌套 workflow() 同实例深度 +1/-1):
    · 深度非零期间 gc_standby 不扫到期 (**run 内 TTL 免疫**);
    · 最外层 run 结束 (深度回零) → 全架有限 TTL 条目 expires_at 统一覆写
      now + XIAOLEI_AGENT_STANDBY_RUN_GRACE (默认 300s) 后才可被回收;
    · float("inf") 条目 (TTL<=0 调试「永不过期」) 不覆写;
    · 宽限 <=0 → run 结束原地全收 (回滚路径)。
  - claim_standby run 期间不做过期判定 (在架实例 run 内随时可被唤醒)。
  - 注意: _STANDBY_MAX 溢出淘汰不走 gc_standby, 仍照常兜底 (内存上限不是死亡点)。
"""
import time
import uuid

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch


class _FakeAgent:
    """记录 reset 调用次数的假 agent（池归还所需属性齐备, 同 no_reset 守卫）。"""

    def __init__(self, sid: str):
        self.agent_id = sid
        self.agent_name = "w"
        self._pool_original_id = sid
        self._pool_original_name = "w"
        self.role = "architect"
        self.personality = "careful"
        self.work_history = [{"task_id": "t1", "success": True}]
        self.reset_called = 0

    def reset(self):
        self.reset_called += 1
        self.role = ""
        self.personality = ""
        self.work_history = []


def _sid(prefix="ex_gr"):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _pool():
    return orch.AgentPool(size=2)


def _rack(pool, fake, label="lbl"):
    """直接 release(standby=True) 进架（绕开 _execute_agent 决策, 纯池语义）。"""
    pool.release(fake, standby=True, label=label)


# ──────────────────────────────────────────────────────────────────────
# XIAOLEI_AGENT_STANDBY_RUN_GRACE env 语义
# ──────────────────────────────────────────────────────────────────────

class TestRunGraceEnv:
    def test_default_300_and_env_override(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_RUN_GRACE", raising=False)
        assert orch.agent_standby_run_grace() == 300.0
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_RUN_GRACE", "12")
        assert orch.agent_standby_run_grace() == 12.0
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_RUN_GRACE", "garbage")
        assert orch.agent_standby_run_grace() == 300.0  # 坏值回默认, 不炸


# ──────────────────────────────────────────────────────────────────────
# run 深度计数
# ──────────────────────────────────────────────────────────────────────

class TestRunDepth:
    def test_fresh_pool_depth_zero(self):
        assert _pool()._run_depth == 0

    def test_start_end_balance(self):
        pool = _pool()
        pool.on_run_start()
        pool.on_run_start()
        assert pool._run_depth == 2
        pool.on_run_end()
        assert pool._run_depth == 1
        pool.on_run_end()
        assert pool._run_depth == 0

    def test_end_not_below_zero(self):
        """无配对的 on_run_end 不许把深度打成负数 (误标宽限的源头)。"""
        pool = _pool()
        pool.on_run_end()
        pool.on_run_end()
        assert pool._run_depth == 0


# ──────────────────────────────────────────────────────────────────────
# run 内 TTL 免疫
# ──────────────────────────────────────────────────────────────────────

class TestGcImmunityDuringRun:
    def test_gc_noop_during_run(self, monkeypatch):
        """run 期间即使 TTL 名义上已过期, gc 也不扫、实例不被 reset。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0.05")
        pool = _pool()
        fake = _FakeAgent(_sid())
        pool.on_run_start()
        _rack(pool, fake)
        time.sleep(0.06)
        assert pool.gc_standby() == 0, "run 期间 gc 必须免 TTL"
        assert pool.has_standby(fake.agent_id), "名义过期也不许被扫走"
        assert fake.reset_called == 0
        pool.on_run_end()  # 宽限默认 300s → 结束后仍在架
        assert pool.has_standby(fake.agent_id)

    def test_gc_still_reclaims_outside_run(self, monkeypatch):
        """深度 0 (无 run) 时旧 TTL 回收语义不破坏 (负向对照)。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0.05")
        pool = _pool()
        fake = _FakeAgent(_sid())
        _rack(pool, fake)
        time.sleep(0.06)
        assert pool.gc_standby() == 1
        assert not pool.has_standby(fake.agent_id)
        assert fake.reset_called == 1


# ──────────────────────────────────────────────────────────────────────
# run 结束标宽限 (死亡点 = run 结束 + grace)
# ──────────────────────────────────────────────────────────────────────

class TestRunEndGraceMark:
    def test_finite_entries_marked_now_plus_grace(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "10")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_RUN_GRACE", "50")
        pool = _pool()
        fakes = [_FakeAgent(_sid()) for _ in range(2)]
        for f in fakes:
            _rack(pool, f)
        pool.on_run_start()
        pool.on_run_end()
        _now = time.monotonic()
        for f in fakes:
            e = pool._standby[f.agent_id]
            assert abs(e.expires_at - (_now + 50)) < 1.0, \
                f"run 结束必须标 now+grace, got {e.expires_at:.3f} vs {_now + 50:.3f}"
        assert all(f.reset_called == 0 for f in fakes), "标宽限 ≠ 回收, 不许 reset"

    def test_inf_entries_untouched(self, monkeypatch):
        """TTL<=0 (inf, 调试「永不过期」) 条目 run 结束不被覆写。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_RUN_GRACE", "50")
        pool = _pool()
        fin_inf = _FakeAgent(_sid())
        _rack(pool, fin_inf)  # TTL=0 → inf
        assert pool._standby[fin_inf.agent_id].expires_at == float("inf")
        pool.on_run_start()
        pool.on_run_end()
        assert pool._standby[fin_inf.agent_id].expires_at == float("inf"), \
            "inf 条目不许被宽限覆写 (调试语义保留)"

    def test_nested_run_only_marks_at_zero(self, monkeypatch):
        """嵌套 workflow(): 内层 run 结束 (深度 1) 不标宽限, 外层回零才标。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "10")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_RUN_GRACE", "50")
        pool = _pool()
        fake = _FakeAgent(_sid())
        _rack(pool, fake)
        pool.on_run_start()  # 外层
        pool.on_run_start()  # 嵌套
        pool.on_run_end()    # 嵌套结束 → 深度 1
        _t1 = time.monotonic()
        assert abs(pool._standby[fake.agent_id].expires_at - (_t1 + 10)) < 1.0, \
            "深度未回零不许标宽限 (嵌套 run 里节点刚完成, 外层还在跑)"
        pool.on_run_end()    # 外层结束 → 深度 0
        _t2 = time.monotonic()
        assert abs(pool._standby[fake.agent_id].expires_at - (_t2 + 50)) < 1.0

    def test_grace_zero_reaps_immediately_at_run_end(self, monkeypatch):
        """宽限 <=0: run 结束原地全收 (回滚路径, 等价旧「到点就死」)。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "10")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_RUN_GRACE", "0")
        pool = _pool()
        fake = _FakeAgent(_sid())
        pool.on_run_start()
        _rack(pool, fake)
        pool.on_run_end()
        assert not pool.has_standby(fake.agent_id), "grace=0 必须 run 结束立即回收"
        assert fake.reset_called == 1


# ──────────────────────────────────────────────────────────────────────
# claim_standby run 内免过期判定
# ──────────────────────────────────────────────────────────────────────

class TestClaimStandbyImmunity:
    def test_claim_no_expiry_check_during_run(self, monkeypatch):
        """run 期间名义过期的在架实例仍可被 claim 唤醒 (同一实例, 不 reset)。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0.05")
        pool = _pool()
        fake = _FakeAgent(_sid())
        pool.on_run_start()
        _rack(pool, fake)
        time.sleep(0.06)
        got = pool.claim_standby(fake.agent_id)
        assert got is fake, "run 期间 claim 必须返回同一在架实例"
        assert fake.reset_called == 0
        assert not pool.has_standby(fake.agent_id)  # claim 弹出

    def test_claim_expired_at_depth_zero(self, monkeypatch):
        """深度 0 时 claim 过期条目 → None + 终态回收 (旧语义不破坏)。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0.05")
        pool = _pool()
        fake = _FakeAgent(_sid())
        _rack(pool, fake)
        time.sleep(0.06)
        assert pool.claim_standby(fake.agent_id) is None
        assert fake.reset_called == 1


# ──────────────────────────────────────────────────────────────────────
# js_workflow.run wrapper 接线 (run 边界单一来源)
# ──────────────────────────────────────────────────────────────────────

class TestRunWrapperWiring:
    def test_wrapper_calls_pool_boundary_and_init_qc_list(self):
        """ClaudeCodeWorkflow.run 必须是「on_run_start → _run_impl → on_run_end」
        最外层 wrapper, 且懒初始化 _qc_failed_nodes (动作 4 sweep 的输入)。"""
        import inspect
        import core.multi_agent_v2.workflow.js_workflow as jsw
        src = inspect.getsource(jsw.ClaudeCodeWorkflow.run)
        for needle in ("on_run_start", "on_run_end", "_run_impl", "_qc_failed_nodes"):
            assert needle in src, f"run wrapper 必须含 {needle!r}"
        assert "try:" in src and "finally:" in src, \
            "on_run_end 必须走 finally (异常路径也放行 run 边界)"
        # 真实实现体不许留在 run 名下 (必须改名 _run_impl)
        assert "async def _run_impl" in inspect.getsource(jsw.ClaudeCodeWorkflow)

    def test_qc_failure_recording_present_both_paths(self):
        """单 agent + batch 两条 IPC 路径都必须登记 _qc_failed_nodes (各 1 处 append)。"""
        import core.multi_agent_v2.workflow.js_workflow as jsw
        import inspect
        src = inspect.getsource(jsw)
        n = src.count("self._qc_failed_nodes.append(")
        assert n == 2, f"单 agent + batch 共须 2 处登记, got {n}"
        assert src.count('"quality_check_failed"') >= 1


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
