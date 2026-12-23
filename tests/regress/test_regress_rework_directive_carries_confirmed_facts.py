# tests/regress/test_regress_rework_directive_carries_confirmed_facts.py
"""回归守卫: T1b (P0-6 QC 回炉指令携带已确认事实清单, 2026-11-30)。

来源: ARC-14 取证 §4 + 交接报告 T1② — 质检回炉/重派时, 判词只说「哪里不对」,
上轮已确认的事实 (坐标清单/验证结论) 没递过去 → 回炉 agent 从头重推, 撞同一堵墙。

修复:
  - text_utils.extract_fact_anchors 抽「坐标结构行+结论行」(单源, T1a 同款);
  - orchestrator._extract_rework_facts(output) 把上轮 AgentResult.output 抽成事实卡片;
  - repair_peer(facts=…) / _with_retry_directive(…, facts=…) 把卡片附进回炉/重派
    prompt (【已确认事实 — 上轮结论, 直接引用不重推】块);
  - js_workflow 两处 _qc_failed_nodes 登记加 "output" 字段 → sweep 有数据源;
  - 质检回炉重派调用点只对 quality_check_failed 带卡片 (其它 reason 行为不变)。

守卫点:
  1. _extract_rework_facts: ARC 风格正文 → 非空且含坐标; 空/无发现 → "";
  2. _with_retry_directive: 带 facts → 出现事实块; 不带 → 无 (老行为);
     未知 reason 仍原样返回 base_prompt;
  3. repair_peer: facts 进 prompt; facts 空不进 (向后兼容);
  4. 结构守卫: sweep 传 facts / 重派调用点抽 facts / js_workflow 登记 output —
     三个消费点都在 (防孤儿接线回归)。
"""
import asyncio
import uuid
from types import SimpleNamespace

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch

_ARC_OUTPUT = """
== 对照检查完成 ==
旧答案与标准答案 DIFF 12 格: (0,13) (0,14) (0,15) (1,13) (1,14)
验证结果: 9/10 通过
"""


class TestExtractReworkFacts:
    def test_arc_style_output_has_facts(self):
        facts = orch._extract_rework_facts(_ARC_OUTPUT)
        assert facts, "ARC 风格结论正文必须抽得出事实卡片"
        assert "(0,13)" in facts

    def test_empty_output_empty_facts(self):
        assert orch._extract_rework_facts("") == ""
        assert orch._extract_rework_facts(None) == ""  # type: ignore[arg-type]

    def test_plain_prose_no_facts(self):
        assert orch._extract_rework_facts("部署说明已写好, 包含三步操作。") == ""

    def test_cap_respected(self):
        text = "\n".join(f"DIFF #{i}: (0,{i}) (1,{i}) (2,{i}) (3,{i}) 验证 {i}/10"
                         for i in range(30))
        out = orch._extract_rework_facts(text)
        assert out, "60 行发现里必须抽得出事实卡片"
        assert len(out) <= 500, "事实卡片必须受预算上限约束 (不灌爆 prompt)"


class TestWithRetryDirectiveFacts:
    def _ar(self):
        return SimpleNamespace(
            exit_reason="quality_check_failed",
            diagnostic="质检未通过: 12 格 DIFF 位置不对",
            error="质检未通过: 12 格 DIFF 位置不对",
        )

    def test_facts_block_attached(self):
        out = orch._with_retry_directive("原任务", self._ar(),
                                         facts="DIFF 12 格: (0,13) (0,14)")
        assert "【已确认事实" in out
        assert "DIFF 12 格: (0,13) (0,14)" in out
        assert "直接引用不重推" in out

    def test_no_facts_keeps_old_shape(self):
        out = orch._with_retry_directive("原任务", self._ar())
        assert "【已确认事实" not in out
        # 老行为不回归: 判词实体仍在
        assert "上轮质检判词: 12 格 DIFF 位置不对" in out

    def test_unknown_reason_untouched(self):
        ar = SimpleNamespace(exit_reason="llm_crash", diagnostic="", error="")
        assert orch._with_retry_directive("base", ar, facts="x") == "base"


class _AR:
    def __init__(self, success, output="", error="", diagnostic="", exit_reason=""):
        self.success, self.output = success, output
        self.error, self.diagnostic = error, diagnostic
        self.exit_reason, self.execution_time = exit_reason, 0.1
        self.metadata = {}


class _RackFake:
    def __init__(self, sid):
        self.agent_id = sid
        self.agent_name = "rk"
        self._pool_original_id = sid
        self._pool_original_name = "rk"
        self.reset_called = 0
        self.calls = []

    def execute(self, task):
        self.calls.append(task.description)
        return asyncio.ensure_future(self._ret(_AR(True, output="修好")))

    async def _ret(self, r):
        await asyncio.sleep(0)
        return r

    def reset(self):
        self.reset_called += 1


class TestRepairPeerFacts:
    """repair_peer 的 facts 进回炉 prompt (fake rack 同 test_regress_rack_wake_repair_peer 手法)。"""

    def test_facts_in_rework_prompt(self, monkeypatch):
        fake = _RackFake("ex_rk_1")
        monkeypatch.setattr(orch._agent_pool, "claim_standby", lambda sid: fake)
        monkeypatch.setattr(orch._agent_pool, "release", lambda agent, **kw: None)

        async def run():
            return await orch.repair_peer(
                "ex_rk_1", "判词: 位置不对", task_description="解 ARC 题",
                facts="DIFF 12 格: (0,13) (0,14)\n验证结果: 9/10 通过")
        ar = asyncio.run(run())
        assert ar.success
        p = fake.calls[0]
        assert "【质检回炉指令】" in p
        assert "【已确认事实" in p, "facts 必须进回炉 prompt"
        assert "(0,13)" in p

    def test_no_facts_no_block(self, monkeypatch):
        fake = _RackFake("ex_rk_2")
        monkeypatch.setattr(orch._agent_pool, "claim_standby", lambda sid: fake)
        monkeypatch.setattr(orch._agent_pool, "release", lambda agent, **kw: None)

        async def run():
            return await orch.repair_peer("ex_rk_2", "判词", task_description="解 ARC 题")
        ar = asyncio.run(run())
        assert ar.success
        assert "【已确认事实" not in fake.calls[0], "facts 空不得附块 (向后兼容)"


class TestWiringStructure:
    """三个消费点源码守卫 — 防接线被并行工作线抹掉。"""

    def test_sweep_passes_facts(self):
        src = open(orch.__file__, encoding="utf-8").read()
        assert "facts=_node_facts" in src, "sweep 必须把节点 output 抽的事实传给 repair_peer"

    def test_redispatch_call_site_extracts_facts(self):
        src = open(orch.__file__, encoding="utf-8").read()
        assert "_retry_facts" in src and "_extract_rework_facts(" in src, \
            "质检回炉重派调用点必须抽 facts 并传入 _with_retry_directive"

    def test_js_workflow_records_output(self):
        src = open("core/multi_agent_v2/workflow/js_workflow.py", encoding="utf-8").read()
        assert src.count('"output":') >= 2, \
            "单 agent + batch 两处 _qc_failed_nodes 登记都必须带 output (sweep 数据源)"
