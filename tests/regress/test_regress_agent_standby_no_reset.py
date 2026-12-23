"""回归守卫: T5 节点不死 standby — 成功节点不 reset / 保 mailbox / 可唤醒同实例 (2026-11-05)

来源: docs/TECH_SPEC_sharedbus_comm.md 板块 T5（生命周期最高危）。
用户拍板: 「执行完了不让他们死，哪怕说不运行了，也不要让他们死了」——
workflow 节点任务完成后 agent 不 reset、不打回通用池、mailbox 不终态释放,
进带 TTL 的 standby 架, 可被消息唤醒**复用同一实例**续跑; 长时间不唤醒
TTL 到期自动回收归还通用池防泄漏。env 门控, 默认不破坏既有池语义。

守卫点:
  1. standby=True 不 reset（work_history/role/personality 全保留）、不进通用池;
  2. standby 时该 agent_id 的 mailbox 被登记/保留（终态前不 release_mailbox）;
  3. 唤醒链: followup_task 入队 → wait_mailbox_update 命中 → claim_standby
     返回**同一实例**（非新建）, 记忆保留;
  4. TTL 到期自动回收: gc_standby / 过期 claim → reset + 回灌通用池 +
     终态 release_mailbox（有界不泄漏）;
  5. 门控关（默认 auto / 未设）= 老行为不变（负向）: 节点结束走旧
     reset + release(standby=False); 失败节点即使门控开也走旧语义;
  6. 修复 #019 归还语义不破坏: reset 抛异常仍把 agent 归还通用池。
"""
import asyncio
import os

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch
from core.multi_agent_v2.agents.subagent import mailbox as mb


# ──────────────────────────────────────────────────────────────────────
# 测试替身
# ──────────────────────────────────────────────────────────────────────

class _StandbyFakeAgent:
    """记录 reset 调用次数的假 agent（池归还所需属性齐备）。"""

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
        self._model_override = ""
        self.last_activity_ref = None
        self.last_write_ref = None


def _make_pool(size=2):
    pool = orch.AgentPool(size=size)
    return pool


# ──────────────────────────────────────────────────────────────────────
# 门控 / TTL env 语义
# ──────────────────────────────────────────────────────────────────────

class TestStandbyGate:
    def test_default_on_and_off_forms(self, monkeypatch):
        """2026-11-20 迁移: 默认 auto→on（未设即开）; auto/0/off 仍关。

        进架判定 2 参版（可回炉失败也进架）的完整语义在
        test_regress_standby_admits_reworkable_fail.py 钉住, 此处只钉门控 env。
        """
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY", raising=False)
        assert orch.agent_standby_enabled()
        for v in ("auto", "0", "off", "OFF", " 0 "):
            monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", v)
            assert not orch.agent_standby_enabled(), v

    def test_on_forms_enabled(self, monkeypatch):
        for v in ("on", "1", "true", "ON"):
            monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", v)
            assert orch.agent_standby_enabled(), v

    def test_ttl_default_3600_and_env_override(self, monkeypatch):
        """2026-11-20 迁移: TTL 默认 600→3600s, 降级为「内存泄漏上限」而非死亡点
        (死亡 = run 结束 + XIAOLEI_AGENT_STANDBY_RUN_GRACE 宽限, 见 run_end_grace 守卫)。"""
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_TTL", raising=False)
        assert orch.agent_standby_ttl() == 3600.0
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "30")
        assert orch.agent_standby_ttl() == 30.0
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "garbage")
        assert orch.agent_standby_ttl() == 3600.0  # 坏值回默认, 不炸

    def test_release_decision_success_gating(self, monkeypatch):
        """门控开 + 成功 → standby; 门控开 + 失败(单参, 非 REWORK) / 门控关 → 旧回收。

        2026-11-20 迁移: 默认 auto→on, 末行 delenv 断言由 False 翻 True;
        可回炉失败 2 参语义 (quality_check_failed 也进架) 在
        test_regress_standby_admits_reworkable_fail.py 钉住。
        """
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        assert orch._standby_release_decided(True) is True
        assert orch._standby_release_decided(False) is False
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY", raising=False)
        assert orch._standby_release_decided(True) is True  # 默认已 on
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "0")
        assert orch._standby_release_decided(True) is False


# ──────────────────────────────────────────────────────────────────────
# 1) standby=True 不 reset / 不进通用池; 2) mailbox 保留
# ──────────────────────────────────────────────────────────────────────

class TestStandbyRelease:
    def test_standby_release_keeps_state_and_mailbox(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        pool = _make_pool()

        async def run():
            await pool.acquire()  # _ensure: 通用池有实体, available 可观测
            avail_before = pool.available
            a = _StandbyFakeAgent("ex_tb_001")
            pool.release(a, standby=True, label="lbl")
            # 不 reset: 记忆/角色全保留
            assert a.reset_called == 0
            assert a.role == "architect" and a.personality == "careful"
            assert a.work_history == [{"task_id": "t1", "success": True}]
            # 不进通用池: available 不变, 且在架
            assert pool.available == avail_before
            assert pool.has_standby("ex_tb_001")
            assert pool._standby["ex_tb_001"].agent is a
            # mailbox 登记/保留（终态前不 release_mailbox）
            assert mb.is_mailbox_session("ex_tb_001")

        asyncio.run(run())

    def test_standby_release_unkeyed_falls_back_to_old(self, monkeypatch):
        """无 agent_id/agent_name → 无法被唤醒原语寻址 → 退回旧回收（宁漏不挂无名架子）。"""
        pool = _make_pool()

        class _Nameless:
            agent_id = ""
            agent_name = ""
            _pool_original_id = "pool_000"
            _pool_original_name = "worker_0"
            reset_called = 0

            def reset(self):
                self.reset_called += 1

        async def run():
            await pool.acquire()
            n = _Nameless()
            pool.release(n, standby=True)
            assert n.reset_called == 1
            assert not pool._standby

        asyncio.run(run())

    def test_standby_overflow_evicts_oldest_to_pool(self, monkeypatch):
        """超 _STANDBY_MAX → 踢最旧终态回收（有界不泄漏）。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0")  # 永不过期, 纯靠上限
        old_max = orch._STANDBY_MAX
        orch._STANDBY_MAX = 2
        try:
            pool = _make_pool()

            async def run():
                await pool.acquire()
                a1, a2, a3 = (_StandbyFakeAgent(f"ex_ov_{i}") for i in range(3))
                pool.release(a1, standby=True)
                pool.release(a2, standby=True)
                pool.release(a3, standby=True)
                assert pool.standby_ids() == ["ex_ov_1", "ex_ov_2"]
                assert a1.reset_called == 1  # 最旧被终态回收
                assert not mb.is_mailbox_session("ex_ov_0")

            asyncio.run(run())
        finally:
            orch._STANDBY_MAX = old_max
            monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_TTL", raising=False)


# ──────────────────────────────────────────────────────────────────────
# 3) 唤醒链: followup_task → wait_mailbox_update → 同一实例
# ──────────────────────────────────────────────────────────────────────

class TestStandbyWake:
    def test_followup_wakes_same_instance(self, monkeypatch):
        """standby agent 被 followup_task 入队 → wait_mailbox_update 命中 →
        claim_standby 拿回同一实例（非新建）, 记忆保留。"""
        from core.multi_agent_v2.agents.subagent import spawn as sp

        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0")  # 测试期内不过期
        pool = _make_pool()
        a = _StandbyFakeAgent("ex_wk_001")

        async def run():
            await pool.acquire()
            pool.release(a, standby=True, label="arch")
            # 唤醒原语复用（不新造）: followup_task 入队 + TRIGGER
            r = await sp.followup_task("ex_wk_001", "补一个接口", trigger=True)
            assert r["success"], r
            hit, timed = await mb.wait_mailbox_update(["ex_wk_001"], 5.0)
            assert any(str(h) == "ex_wk_001" for h in hit), (hit, timed)
            woken = pool.claim_standby("ex_wk_001")
            assert woken is a, "唤醒必须是同一实例, 不许新建"
            assert woken.role == "architect" and woken.work_history
            assert not pool.has_standby("ex_wk_001")

        asyncio.run(run())
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_TTL", raising=False)

    def test_claim_unknown_or_expired_returns_none(self, monkeypatch):
        """不存在的 key / 已过期的 key → None（调用方退回 acquire 新建, 不复用被回收实例）。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0.1")
        pool = _make_pool()

        async def run():
            await pool.acquire()
            assert pool.claim_standby("ex_ghost") is None
            b = _StandbyFakeAgent("ex_wk_002")
            pool.release(b, standby=True)
            await asyncio.sleep(0.15)
            assert pool.claim_standby("ex_wk_002") is None
            assert b.reset_called == 1  # 过期 = 终态回收

        asyncio.run(run())
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_TTL", raising=False)


# ──────────────────────────────────────────────────────────────────────
# 4) TTL 到期自动回收归还通用池
# ──────────────────────────────────────────────────────────────────────

class TestStandbyTtlReclaim:
    def test_gc_reclaims_expired_back_to_general_pool(self, monkeypatch):
        """TTL 到期 → gc_standby: reset + 回灌通用池 + 终态 release_mailbox。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0.2")
        pool = _make_pool()

        async def run():
            await pool.acquire()
            avail_before = pool.available
            b = _StandbyFakeAgent("ex_ttl_001")
            pool.release(b, standby=True)
            assert mb.is_mailbox_session("ex_ttl_001")  # standby 登记了
            await asyncio.sleep(0.25)
            assert pool.gc_standby() == 1
            assert b.reset_called == 1 and not pool.has_standby("ex_ttl_001")
            assert not mb.is_mailbox_session("ex_ttl_001"), "终态才释放 mailbox"
            # 回灌通用池: 通用池实例数 +1（acquire 也会触发 gc 顺带扫）
            assert pool.available == avail_before + 1
            # gc 幂等: 再扫是 0
            assert pool.gc_standby() == 0

        asyncio.run(run())
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_TTL", raising=False)

    def test_acquire_triggers_gc_sweep(self, monkeypatch):
        """acquire 顺带扫过期 standby — 即使后续再没有 release 也自动回收。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY_TTL", "0.2")
        pool = _make_pool()

        async def run():
            a = await pool.acquire()
            b = _StandbyFakeAgent("ex_ttl_002")
            pool.release(b, standby=True)
            assert pool.has_standby("ex_ttl_002")
            await asyncio.sleep(0.25)
            await pool.acquire()
            assert not pool.has_standby("ex_ttl_002")
            assert b.reset_called == 1

        asyncio.run(run())
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_TTL", raising=False)


# ──────────────────────────────────────────────────────────────────────
# 5) 门控关 = 老行为不变（负向）+ 节点结束分支决策
# ──────────────────────────────────────────────────────────────────────

class _ExecFakeAgent:
    """_execute_agent 用: execute 立即成功（不走真 LLM）, 记录 reset。"""

    def __init__(self):
        self.agent_id = "pool_000"
        self.agent_name = "worker_0"
        self._pool_original_id = "pool_000"
        self._pool_original_name = "worker_0"
        self._agent_label = ""
        self._model_override = ""
        self.personality = ""
        self.role = ""
        self.reset_called = 0
        self.last_activity_ref = None
        self.last_write_ref = None

    def execute(self, task):
        from core.multi_agent_v2.agents.base.models import ActionResult

        async def _ret():
            await asyncio.sleep(0)
            return ActionResult(success=True, output="ok", metadata={})
        return asyncio.ensure_future(_ret())

    def reset(self):
        self.reset_called += 1


def _patch_pool_record_releases(monkeypatch, agent):
    """池 acquire 返回假 agent; release 记录 (standby, label) 实参。"""
    calls = []

    async def _acquire(label=""):
        return agent

    def _release(a, standby=False, label=""):
        calls.append((standby, label, a))

    monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
    monkeypatch.setattr(orch._agent_pool, "release", _release)
    return calls


class TestNodeEndBranch:
    """_execute_agent 节点结束处（原 L1598-1607 finally）按门控分流。"""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY", raising=False)
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY_TTL", raising=False)
        monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
        monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")
        yield

    def test_gate_off_node_end_uses_old_release(self, monkeypatch):
        """门控关: 节点成功结束仍走旧 reset + release(standby=False)。

        2026-11-20 迁移: 默认 auto→on 后, 「门控关」分支必须显式 setenv 0
        （`_clean_env` 的 delenv 现在是开, 不再是关）。
        """
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "0")
        fake = _ExecFakeAgent()
        calls = _patch_pool_record_releases(monkeypatch, fake)

        ar = asyncio.run(orch._execute_agent("t", "lbl", 30, {"timeout": 30}))
        assert ar.success
        # 旧语义: release 单参调用（standby=False, label 缺省）
        assert calls == [(False, "", fake)], f"门控关必须旧语义: {calls}"
        assert fake.reset_called == 1

    def test_gate_on_success_node_end_goes_standby(self, monkeypatch):
        """门控开 + 成功: release(standby=True, label) 且**不** reset。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        fake = _ExecFakeAgent()
        calls = _patch_pool_record_releases(monkeypatch, fake)

        ar = asyncio.run(orch._execute_agent("t", "lbl", 30, {"timeout": 30}))
        assert ar.success
        assert calls == [(True, "lbl", fake)], f"门控开+成功必须 standby: {calls}"
        assert fake.reset_called == 0, "standby 分支不许 reset（记忆保留）"


# ──────────────────────────────────────────────────────────────────────
# 6) 修复 #019 归还语义不破坏
# ──────────────────────────────────────────────────────────────────────

class TestFix019StillHolds:
    def test_reset_failure_still_returns_agent_to_pool(self):
        """旧 release 路径: reset 抛异常必须吞掉并把 agent 归还池（池不泄漏）。"""
        pool = _make_pool()

        async def run():
            await pool.acquire()
            avail_before = pool.available
            a = _StandbyFakeAgent("ex_019")

            def _boom():
                raise RuntimeError("reset 炸了")
            a.reset = _boom
            pool.release(a)  # 不得抛（reset 异常内部吞掉仍归还）
            assert pool.available == avail_before + 1, "reset 失败仍要归还池"
            assert not pool._standby

        asyncio.run(run())

    def test_default_param_is_old_semantics(self):
        """release(agent) 单参调用 = 老语义: reset + 进通用池, 不上 standby 架。"""
        pool = _make_pool()

        async def run():
            await pool.acquire()
            a = _StandbyFakeAgent("ex_def")
            pool.release(a)
            assert a.reset_called == 1
            assert not pool.has_standby("ex_def")

        asyncio.run(run())
