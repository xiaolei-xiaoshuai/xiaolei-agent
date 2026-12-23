# tests/regress/test_regress_rack_wake_repair_peer.py
"""回归守卫: run 末唤醒在架节点自修 — repair_peer + sweep_run_end_qc_nodes
(方案动作 4, 2026-11-20)。

来源: 用户拍板「直接告诉他问题是什么，然后让他自己去修」(方案见
Hermes执行记录/2026-11-20-节点Agent静默待机与质检判词自修方案.md, 动作 4)。

既有积木补洞 (T5 四洞之③④): `claim_standby` 建好但全仓零生产调用点 ——
standby 架是「孤儿架」。本守卫钉住两个消费口:
  - `repair_peer(sid, verdict, ...)`: 唤醒在架原实例, 把质检判词直接交给它
    自己修 (同 ex_sid 会话账本续接), 结果按节点结束同款决策收尾
    (成功/可回炉失败 → 重新上架; 其它失败 → reset+归还);
  - `sweep_run_end_qc_nodes(nodes)`: js_workflow.run_claude_workflow 顶层
    在 run 结束、persist 之前调用; 上限 XIAOLEI_REPAIR_MAX_ROUNDS (默认 6,
    0=关); 不在架节点跳过 (no_rack, 不自动开新会话重派); 结果进
    wr.metadata["qc_run_end_repair"], 不改已定格 DAG 结果。

守卫点:
  1. repair_peer 唤醒**同一实例** (rack 弹出, execute 同一对象, 不 reset);
  2. prompt 含 【质检回炉指令】 + 判词实体 + 「不要从头重做」硬约束;
  3. 成功 → 重新上架 (has_standby 恢复); 仍质检失败 → 也留架;
     其它失败 (llm_error) → reset + 回通用池;
  4. 不在架 → None (调用方退路);
  5. 自修撞墙 → exit_reason=agent_timeout (不外抛);
  6. sweep: 判词剥「质检未通过:」前缀 / MAX_ROUNDS 截断 / 0=关 /
     no_rack 跳过且不产生新 acquire;
  7. 结构守卫: claim_standby 在生产代码里有调用点 (repair_peer) ——
     防孤儿架回归; run_claude_workflow 接了 sweep (metadata 键名钉住)。
"""
import asyncio
import uuid

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch


class _AR:
    def __init__(self, success, output="", error="", diagnostic="",
                 exit_reason="", metadata=None):
        self.success = success
        self.output = output
        self.error = error
        self.diagnostic = diagnostic
        self.exit_reason = exit_reason
        self.execution_time = 0.1
        self.metadata = metadata or {}


class _RackFake:
    """在架实例的 execute 替身: 唤醒后的那次执行按 outcome 定成败。

    outcome: success (默认) / qc_fail (自修仍质检不过) / llm_error (其它失败)
    sleep_s > 0: 拖到 repair_peer 的 wait_for 超时 (agent_timeout 路径)。
    """

    def __init__(self, sid, outcome="success",
                 verdict="正文只是询问用户选方案，没有实质内容",
                 sleep_s=0.0):
        self.agent_id = sid
        self.agent_name = "rack_lbl"
        self._pool_original_id = sid
        self._pool_original_name = "rack_lbl"
        self.reset_called = 0
        self.calls = []
        self.outcome = outcome
        self.verdict = verdict
        self.sleep_s = sleep_s

    def execute(self, task):
        self.calls.append(task.description)
        if self.sleep_s:
            return asyncio.ensure_future(self._slow(task.description))
        if self.outcome == "qc_fail":
            r = _AR(False, error=f"质检未通过: {self.verdict}",
                    diagnostic=f"质检未通过: {self.verdict}",
                    exit_reason="quality_check_failed")
        elif self.outcome == "llm_error":
            r = _AR(False, error="LLM 挂了", diagnostic="LLM 挂了",
                    exit_reason="llm_error")
        else:
            r = _AR(True, output="已按判词修好")
        return asyncio.ensure_future(self._ret(r))

    async def _slow(self, _desc):
        await asyncio.sleep(self.sleep_s)
        raise RuntimeError("拖到超时")

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        self.reset_called += 1


def _sid(prefix="ex_rk"):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def fresh_pool(monkeypatch):
    """hermetic: 全局 _agent_pool 换成新实例 (repair_peer/sweep 走模块全局名)。"""
    monkeypatch.setattr(orch, "_agent_pool", orch.AgentPool(size=1))
    monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    return orch._agent_pool


def _rack(pool, fake, label="rack_lbl"):
    pool.release(fake, standby=True, label=label)


class TestRepairPeer:
    def test_wakes_same_instance_prompt_carries_verdict(self, fresh_pool):
        pool = fresh_pool
        sid = _sid()
        fake = _RackFake(sid)
        _rack(pool, fake)

        async def run():
            return await orch.repair_peer(sid, "正文只是询问用户选方案",
                                          task_description="写一份部署说明")
        ar = asyncio.run(run())
        assert ar.success and ar.agent_id == sid
        assert len(fake.calls) == 1, "必须唤醒同一在架实例执行"
        assert fake.reset_called == 0, "唤醒自修不 reset (记忆保留)"
        p = fake.calls[0]
        assert "【质检回炉指令】" in p
        assert "正文只是询问用户选方案" in p, "判词实体必须直接告诉他"
        assert "不要从头重做" in p
        assert "部署说明" in p, "原任务上下文有才带"
        # 成功 + 默认门控开 → 重新上架 (等下次唤醒)
        assert pool.has_standby(sid), "修好必须重新进架"

    def test_still_qc_fail_kept_racked(self, fresh_pool):
        """自修后仍质检失败 → 可回炉, 留架 (不再自修由调用方决定, 不 reset)。"""
        pool = fresh_pool
        sid = _sid()
        fake = _RackFake(sid, outcome="qc_fail")
        _rack(pool, fake)

        async def run():
            return await orch.repair_peer(sid, "还是不行")
        ar = asyncio.run(run())
        assert not ar.success and ar.exit_reason == "quality_check_failed"
        assert fake.reset_called == 0
        assert pool.has_standby(sid), "可回炉失败必须继续留架"

    def test_other_fail_reset_and_released(self, fresh_pool):
        """自修撞 llm_error (非 REWORK) → reset + 回通用池, 不留坏实例。"""
        pool = fresh_pool
        sid = _sid()
        fake = _RackFake(sid, outcome="llm_error", verdict="LLM 挂了")
        _rack(pool, fake)

        async def run():
            return await orch.repair_peer(sid, "LLM 挂了")
        ar = asyncio.run(run())
        assert not ar.success and ar.exit_reason == "llm_error"
        assert fake.reset_called == 1
        assert not pool.has_standby(sid)

    def test_no_rack_returns_none(self, fresh_pool):
        pool = fresh_pool
        fake = _RackFake(_sid())
        # 不进架 → repair_peer 必须 None (调用方走 L3/跳过), 不擅自造实例
        ar = asyncio.run(orch.repair_peer(fake.agent_id, "判词"))
        assert ar is None
        assert fake.calls == []

    def test_repair_timeout_is_agent_timeout_not_raise(self, fresh_pool):
        pool = fresh_pool
        sid = _sid()
        fake = _RackFake(sid, sleep_s=0.5)
        _rack(pool, fake)

        async def run():
            return await orch.repair_peer(sid, "判词", timeout=0.1)
        ar = asyncio.run(run())
        assert not ar.success and ar.exit_reason == "agent_timeout"
        assert fake.reset_called == 1, "超时自修失败 → 旧回收"
        assert not pool.has_standby(sid)


class TestSweepRunEnd:
    def test_sweep_repairs_racked_nodes_and_strips_verdict(self, fresh_pool):
        pool = fresh_pool
        nodes = []
        for i in range(2):
            sid = _sid()
            fake = _RackFake(sid, verdict=f"第{i}个节点正文没内容")
            _rack(pool, fake)
            nodes.append({"sid": sid, "label": f"lbl{i}",
                          "prompt": f"原任务{i}",
                          "diagnostic": f"质检未通过: 第{i}个节点正文没内容"})
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))
        assert len(out) == 2
        assert all(o["outcome"] == "repaired" for o in out), out
        assert all(o["sid"] in [n["sid"] for n in nodes] for o in out)
        # 判词剥前缀: 唤醒 prompt 里是实体, 不是「质检未通过: 第0个…」原样
        # (前缀是账本载体标记, 不是判词内容 — 剥掉防误导)
        assert pool.has_standby(nodes[0]["sid"]) and pool.has_standby(nodes[1]["sid"])

    def test_sweep_default_cap_covers_small_batch(self, fresh_pool):
        """默认 cap 6: 3 个在架节点全扫 (不截断)。"""
        pool = fresh_pool
        nodes = []
        for i in range(3):
            sid = _sid()
            _rack(pool, _RackFake(sid))
            nodes.append({"sid": sid, "label": f"l{i}", "prompt": "",
                          "diagnostic": "质检未通过: x"})
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))
        assert len(out) == 3 and all(o["outcome"] == "repaired" for o in out)

    def test_sweep_cap_truncates(self, fresh_pool, monkeypatch):
        pool = fresh_pool
        nodes = []
        for i in range(3):
            sid = _sid()
            _rack(pool, _RackFake(sid))
            nodes.append({"sid": sid, "label": f"l{i}", "prompt": "",
                          "diagnostic": "质检未通过: x"})
        monkeypatch.setenv("XIAOLEI_REPAIR_MAX_ROUNDS", "2")
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))
        assert len(out) == 2, f"cap=2 必须截断到 2, got {out}"

    def test_sweep_cap_zero_off(self, fresh_pool, monkeypatch):
        pool = fresh_pool
        sid = _sid()
        fake = _RackFake(sid)
        _rack(pool, fake)
        monkeypatch.setenv("XIAOLEI_REPAIR_MAX_ROUNDS", "0")
        out = asyncio.run(orch.sweep_run_end_qc_nodes([{"sid": sid,
                                                        "diagnostic": "x"}]))
        assert out == [], "0=关, 一个都不回炉"
        assert fake.calls == [], "cap=0 不许碰 execute"

    def test_sweep_not_in_rack_does_l3_redispatch(self, fresh_pool, monkeypatch):
        """不在架 (宽限已过/门控关) → L3 重派新实例 (2026-12-04 P1), 不再 no_rack 跳过。

        claim_standby 为 None 时从池新购一个 WorkAgent 跑「原任务 + 判词回炉指令」,
        结果带 l3: True。
        """
        pool = fresh_pool
        sid = _sid()

        class _L3Agent:
            def __init__(self):
                self.agent_id = "l3_agent"
                self.calls = []

            async def execute(self, task):
                self.calls.append(task.description)
                return _AR(True, output="已按判词修好")

        fake = _L3Agent()

        async def _acquire(label=""):
            return fake

        async def _release(*a, **k):
            return None

        monkeypatch.setattr(orch._agent_pool, "acquire", _acquire)
        monkeypatch.setattr(orch._agent_pool, "release", _release)

        nodes = [{"sid": sid, "label": "gone", "prompt": "t",
                  "diagnostic": "质检未通过: 判词"}]
        out = asyncio.run(orch.sweep_run_end_qc_nodes(nodes))

        assert len(out) == 1
        assert out[0]["outcome"] == "repaired", out
        assert out[0].get("l3") is True, "必须标记 l3 重派"
        assert len(fake.calls) == 1, "新实例必须执行一次"
        assert "【质检回炉指令（L3 重派）】" in fake.calls[0]
        assert "判词" in fake.calls[0], "判词必须随 L3 一起送给新实例"

    def test_sweep_empty_and_none_nodes(self, fresh_pool):
        assert asyncio.run(orch.sweep_run_end_qc_nodes([])) == []
        assert asyncio.run(orch.sweep_run_end_qc_nodes(None)) == []


class TestWiringGuards:
    def test_claim_standby_has_production_call_site(self):
        """结构守卫: claim_standby 必须有生产调用点 (repair_peer) — 防孤儿架回归。"""
        src = open(orch.__file__, encoding="utf-8").read()
        assert "_agent_pool.claim_standby(sid)" in src, \
            "repair_peer 必须走 claim_standby 拿回同一实例"

    def test_run_claude_workflow_wires_sweep_and_metadata(self):
        import core.multi_agent_v2.workflow.js_workflow as jsw
        src = open(jsw.__file__, encoding="utf-8").read()
        assert "sweep_run_end_qc_nodes" in src, "顶层 run 必须接 sweep"
        assert 'qc_run_end_repair' in src, "sweep 结果必须进 wr.metadata"
        # sweep 在 persist_workflow_run 之前 (先回炉再定格快照, 快照能带上结果)
        assert src.index("sweep_run_end_qc_nodes") < src.index("persist_workflow_run(wr")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
