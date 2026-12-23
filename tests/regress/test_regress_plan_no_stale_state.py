"""回归守卫: 计划去腐化 + 显式修订流程 + 单一真相源 (2026-12-05)。

用户报告: 执行任务时不断改 todo/计划, 进度标不准。根因之一 —— 规划轮(只读探查)
把「已核实现状表」(其实是推测) 写进计划; 执行轮 build_execution_request 把计划
原样冻结, 只附软话「发现有误先说明再调整」, 导致执行时一动手就发现计划错, 却
被要求别重规划, 只能偷偷重建 todo → 清单换三次、进度标不准。

本文件固化第二层修复的三个守卫:
  (a) 规划收尾提示词含去腐化引导 (计划只写验收标准/步骤意图/决策约束, 现状由执行轮
      现场核对, 禁止把只读推测标注为「已核实事实」);
  (b) 执行请求含显式修订硬流程 (先声明「计划修订 vN + 理由」再调 todo, 禁止静默重建);
  (c) 单一真相源表述 (write_todos 唯一进度载体, 计划只做意图参考, spec 只做验收基准)。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from cli import plan_gate
from core.multi_agent_v2.agents import plan_mode_gate as pmg


def _ctx_plan_missing():
    """规划轮收尾、但计划未落盘 → 完成门应注入含去腐化引导的催改指令。"""
    return SimpleNamespace(
        plan_only_mode=True,
        session_id="ws_guard",
        tool_results=[],
        forced_instructions=None,
        final_answer="收尾",
        _agent_declared_complete=False,
    )


# ── (a) 规划提示词含去腐化引导 ────────────────────────────────────────────

class TestPlanDecorruption:
    def test_plan_wrapup_prompt_has_decorruption_guidance(self):
        p = pmg.plan_mode_wrapup_prompt()
        for kw in ("验收标准", "步骤意图", "决策约束", "现场核对",
                   "已核实事实", "只读探查"):
            assert kw in p, f"规划收尾提示词缺去腐化关键词: {kw}"

    def test_completion_gate_injects_decorruption_prompt(self):
        ctx = _ctx_plan_missing()
        blocked, reason = pmg.plan_mode_completion_gate(ctx)
        assert blocked is True and reason == "plan_not_written"
        assert "已核实事实" in ctx.forced_instructions
        assert "现场核对" in ctx.forced_instructions


# ── (b) 执行请求含显式修订指引 ────────────────────────────────────────────

class TestExplicitRevisionFlow:
    def test_execution_request_has_hard_revision_flow(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        req = plan_gate.build_execution_request("用户原始需求", "ws_guard")
        for kw in ("计划修订", "vN", "计划修订版本", "理由",
                   "禁止静默重建", "write_todos"):
            assert kw in req, f"执行请求缺显式修订关键词: {kw}"
        assert "先说明再调整" not in req, "旧软话应被硬流程替换"


# ── (c) 单一真相源表述 ────────────────────────────────────────────────────

class TestSingleSourceOfTruth:
    def test_both_prompts_name_single_progress_source(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        texts = (
            (pmg.plan_mode_wrapup_prompt(), "规划收尾提示词"),
            (plan_gate.build_execution_request("任务", "ws_guard"), "执行请求"),
        )
        for text, label in texts:
            assert "write_todos" in text, f"{label}缺 write_todos"
            assert "唯一进度载体" in text, f"{label}缺单一进度载体"
            assert "意图参考" in text, f"{label}缺「计划只做意图参考」"
            assert "验收基准" in text, f"{label}缺「spec 只做验收基准」"
