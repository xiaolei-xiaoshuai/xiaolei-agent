# tests/regress/test_regress_quality_fail_inplace_selfrepair.py
"""回归守卫: 质检失败 → L1 failover 原地自修 (方案动作 3, 2026-11-20)。

来源: 用户拍板「直接告诉他问题是什么，然后让他自己去修」(方案见
Hermes执行记录/2026-11-20-节点Agent静默待机与质检判词自修方案.md, 动作 3)。

根因: P1 把 quality_check_failed 接进契约 failover 后, 重派仍是
`acquire` 新实例 + 新 ex_sid + reset 原实例回灌池 —— 原 agent 的会话账本 /
记忆 / 交付上下文全丢, 新会话只能靠 prompt 里随行的判词盲补。
修法 (L1 原地自修, run 内行为): 质检 (∈ _REWORK_STANDBY_REASONS) 契约失败
→ 复用原实例 pool_agent, **不 reset、不换 ex_sid** (同 sid 下 C4 会话账本
恢复, 原 agent「记得」自己上一轮干了什么), 只把「质检判词 + 不要从头重做」
指令随 `_with_retry_directive` 交还给它自己修。
  - 门控无关: XIAOLEI_AGENT_STANDBY=0 时 run 内照旧原地自修 (门控只决定
    run 结束后实例留不留架, 不动 run 内行为)。
  - 重试 finally 不 reset/release —— 最终决策由外层 finally 按最终 ar 做。

守卫点:
  1. QC 失败 → 同实例再跑 (execute 两次同一对象, acquire 只 1 次);
  2. ex_sid 不变 (ar.agent_id == 起跑时 _execute_agent 分配的 sid);
  3. 第二次 prompt 含判词实体 + 「重派指令 / 不要从头重做」约束;
  4. 原地路径全程不 reset;
  5. 外层 finally: 默认门控开 + 成功 → standby 释放;
  6. 门控关 (0) → 仍原地自修, 外层 finally 走旧 reset+release;
  7. 负向对照: 非 REWORK 契约 reason (completion_contract_unmet) 照旧
     新 acquire + 新 sid + reset。
"""
import asyncio

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch


class _AR:
    """execute 返回值替身 (orchestrator 只读这 6 个属性)。"""

    def __init__(self, success, output="", error="", diagnostic="",
                 exit_reason="", metadata=None):
        self.success = success
        self.output = output
        self.error = error
        self.diagnostic = diagnostic
        self.exit_reason = exit_reason
        self.execution_time = 0.1
        self.metadata = metadata or {}


class _QCFakeAgent:
    """第 1 次 execute 按 first_reason 失败, 第 2 次起成功。"""

    def __init__(self, first_reason="quality_check_failed",
                 verdict="正文没有实质内容，只是在询问用户选方案"):
        self.agent_id = "ex_unset"
        self.agent_name = ""
        self._agent_label = ""
        self.last_activity_ref = None
        self.last_write_ref = None
        self.execute_calls = []   # 每次 execute 的 task.description
        self.seen_sids = []       # 每次 execute 时刻的 agent_id
        self.reset_called = 0
        self.first_reason = first_reason
        self.verdict = verdict

    def execute(self, task):
        self.execute_calls.append(task.description)
        self.seen_sids.append(self.agent_id)
        if len(self.execute_calls) == 1:
            r = _AR(False, error=f"质检未通过: {self.verdict}",
                    diagnostic=f"质检未通过: {self.verdict}",
                    exit_reason=self.first_reason)
        else:
            r = _AR(True, output="ok (原地修好了)")
        return asyncio.ensure_future(self._ret(r))

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        self.reset_called += 1


def _patch_pool(monkeypatch, fake):
    acquires, releases = [], []

    async def _acquire(label=""):
        acquires.append(label)
        return fake

    def _release(a, standby=False, label=""):
        releases.append((standby, label, a))

    monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
    monkeypatch.setattr(orch._agent_pool, "release", _release)
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    monkeypatch.setenv("XIAOLEI_AGENT_STALL_MS", "0")  # 回滚固定墙路径 (fake 无 activity ref)
    return acquires, releases


def _run(monkeypatch, fake, gate=None):
    if gate is not None:
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", gate)
    else:
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY", raising=False)
    acquires, releases = _patch_pool(monkeypatch, fake)
    ar = asyncio.run(orch._execute_agent("写一段 100 字的说明", "lbl_qc", 30, {"timeout": 30}))
    return ar, acquires, releases


class TestInplaceSelfRepair:
    def test_qc_fail_retried_inplace_same_instance_same_sid(self, monkeypatch):
        """核心: QC 失败 → 同实例原 sid 再跑, 不 reset, 判词随行。"""
        fake = _QCFakeAgent()
        ar, acquires, releases = _run(monkeypatch, fake)
        assert ar.success
        assert len(fake.execute_calls) == 2, "必须原地再跑一次"
        assert len(acquires) == 1, f"原地自修不许重新 acquire, got {acquires}"
        assert fake.seen_sids[0] == fake.seen_sids[1], "ex_sid 必须不变"
        assert ar.agent_id == fake.seen_sids[0], "结果 sid = 起跑 sid"
        assert fake.reset_called == 0, "原地路径全程不 reset"
        # 第二次 prompt: 判词实体 + 重派指令 + 不从头重做约束
        p2 = fake.execute_calls[1]
        assert fake.verdict in p2, "质检判词必须随行进第二次 prompt"
        assert "重派指令" in p2 and "quality_check_failed" in p2
        assert "不要从头重做" in p2
        # 外层 finally: 默认门控开 + 成功 → standby 释放 (不 reset)
        assert releases == [(True, "lbl_qc", fake)], f"默认 on + 成功必须 standby: {releases}"

    def test_inplace_works_when_gate_off(self, monkeypatch):
        """门控关 (0): run 内仍原地自修 (门控只决定 run 后留不留架),
        外层 finally 走旧 reset+release。"""
        fake = _QCFakeAgent()
        ar, acquires, releases = _run(monkeypatch, fake, gate="0")
        assert ar.success
        assert len(fake.execute_calls) == 2 and len(acquires) == 1, "原地自修与门控无关"
        assert releases == [(False, "", fake)], f"门控关必须旧回收: {releases}"
        assert fake.reset_called == 1, "旧回收路径要 reset"


class TestNonReworkStillNewAcquire:
    def test_contract_unmet_uses_new_instance(self, monkeypatch):
        """负向对照: completion_contract_unmet (不在 REWORK 集) 照旧新 acquire + 新 sid。"""
        fake = _QCFakeAgent(first_reason="completion_contract_unmet",
                            verdict="尚未运行任务要求的测试: pytest")
        ar, acquires, releases = _run(monkeypatch, fake)
        assert ar.success
        assert len(acquires) == 2, f"非 REWORK 契约失败必须重新 acquire: {acquires}"
        assert fake.seen_sids[0] != fake.seen_sids[1], "必须换新 ex_sid"
        assert fake.reset_called == 1, "新借实例用完照旧 reset (外层 standby 分支不再 reset)"
        assert releases == [(False, "", fake), (True, "lbl_qc", fake)], \
            f"重试 finally 旧回收 + 外层成功 standby: {releases}"


class TestSourceWiring:
    def test_inplace_branch_guarded_by_rework_set(self):
        """结构守卫: 原地自修分支必须由 _REWORK_STANDBY_REASONS 判定 (防回归成
        「所有契约失败都原地」或「原地逻辑被摘掉」)。"""
        src = open(orch.__file__, encoding="utf-8").read()
        assert "_inplace = _reason_is_contract and ar.exit_reason in _REWORK_STANDBY_REASONS" in src
        assert "质检回炉 → 原地自修" in src, "原地自修的现场提示行不许丢"
        # 重试 finally 必须保留 _inplace 分流 (防「原地实例被顺手 reset+release 回灌池」)
        assert "failover 重派 reset 失败" in src
        assert src.count("if _inplace:") == 2, "分流点应有两处: 重派取实例 + 重试 finally"
        idx = src.index("if _inplace:", src.index("if _inplace:") + 1)
        assert "pass" in src[idx:idx + 400], "finally 的原地分支必须显式跳过 reset/release"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
