# tests/regress/test_regress_invariant_gate_blocks_inconsistent_answer.py
"""回归守卫: T2 · P1-1 不变量自检门 (2026-11-30)。

来源: 交接报告 §T2 + `2026-11-29-ARC解题能力改进思路` P1-1 节 —
16 号 38 格 near-miss「答案违背 agent 自己声明的规律」旧链路不可检出。

机制 (单源 verify_claim.invariant_issue, 样式沿用 2026-10-24 验证器证据门):
  - self_check 工具登记逐格判定式 → ctx._declared_invariants;
  - 完成门 (react_core._verification_evidence_gate / update_goal complete 驳回口)
    在交付网格上逐格求值, 违例 → hard issue + **反例坐标** →
    exit_reason=invariant_violation → orchestrator 质检回炉链
    (_REWORK_STANDBY_REASONS / _CONTRACT_FAILOVER_REASONS / _RETRY_DIRECTIVES)。
  - 回滚: XIAOLEI_INVARIANT_GATE=0。宁缺勿误杀: 无声明/网格读不到/谓词写挂 → 放行。

守卫点:
  1. invariant_issue: 违例 → kind/反例坐标; 满足/无声明/门控关/网格缺失/谓词错 → None;
  2. _handle_self_check: 登记入 ctx; 违例即时反馈 err; 通过 ok 回执; ctx=None 不崩;
  3. update_goal complete: 违例驳回 (err, 不置 _agent_declared_complete);
  4. react_core: kind 映射 invariant_violated→invariant_violation (完成门 + 收尾兜底
     两处消费点源码守卫);
  5. orchestrator 回炉链四件套接线 (REWORK 集合 / 契约重派白名单 / 分类台账 / 重派指令)。
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents import verify_claim
from core.multi_agent_v2.agents.verify_claim import invariant_issue
from core.multi_agent_v2.tools.tool_result import is_ok

_NONSYMMETRIC = [
    [0, 1, 0],
    [0, 0, 0],
    [0, 0, 1],
]
_SYMMETRIC = [
    [0, 1, 0],
    [1, 0, 1],
    [0, 1, 0],
]


def _ctx_with(tmp_path, grid, decls):
    grid_file = tmp_path / "answer.json"
    grid_file.write_text(json.dumps(grid), encoding="utf-8")
    for d in decls:
        d = dict(d)
        d.setdefault("data_file", str(grid_file))
    ctx = SimpleNamespace(tool_results=[])
    if decls:
        ctx._declared_invariants = [dict(d, data_file=str(grid_file)) for d in decls]
    return ctx


class TestInvariantIssue:
    def test_violation_returns_counter_examples(self, tmp_path):
        ctx = _ctx_with(tmp_path, _NONSYMMETRIC,
                       [{"expr": "sol[r][c] == sol[c][r]", "name": "转置对称"}])
        issue = invariant_issue(ctx)
        assert issue is not None
        assert issue["kind"] == "invariant_violated"
        assert issue["severity"] == "hard"
        assert "(0,1)" in issue["message"], "反例坐标必须在 message 里"
        assert "(1,0)" in issue["message"], "非对称的另一侧也要报"

    def test_satisfied_grid_passes(self, tmp_path):
        ctx = _ctx_with(tmp_path, _SYMMETRIC,
                        [{"expr": "sol[r][c] == sol[c][r]"}])
        assert invariant_issue(ctx) is None

    def test_no_declaration_passes(self, tmp_path):
        ctx = SimpleNamespace(tool_results=[])
        assert invariant_issue(ctx) is None

    def test_env_off_rollback(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_INVARIANT_GATE", "0")
        ctx = _ctx_with(tmp_path, _NONSYMMETRIC, [{"expr": "sol[r][c] == sol[c][r]"}])
        assert invariant_issue(ctx) is None, "XIAOLEI_INVARIANT_GATE=0 必须回滚老行为"

    def test_missing_grid_file_passes(self, tmp_path):
        """网格读不到 → 宁缺勿误杀 (放行)。"""
        ctx = SimpleNamespace(tool_results=[])
        ctx._declared_invariants = [
            {"expr": "sol[r][c] == sol[c][r]", "data_file": str(tmp_path / "nope.json")}
        ]
        assert invariant_issue(ctx) is None

    def test_broken_expression_passes(self, tmp_path):
        """谓词写挂 (NameError 等) → 不拦, agent 下一轮自己修。"""
        ctx = _ctx_with(tmp_path, _NONSYMMETRIC,
                        [{"expr": "no_such_var == 1"}])
        assert invariant_issue(ctx) is None

    def test_helpers_available_in_namespace(self, tmp_path):
        """sum/len 等纯函数必须可用 (合法谓词不 NameError)。"""
        grid = [[1, 1], [1, 1]]
        ctx = _ctx_with(tmp_path, grid, [{"expr": "sum(sol[r]) == 2"}])
        assert invariant_issue(ctx) is None


class TestSelfCheckTool:
    def test_registers_declaration(self, tmp_path):
        from core.multi_agent_v2.tools.tool_registry import _handle_self_check
        ctx = SimpleNamespace(tool_results=[])
        r = asyncio.run(_handle_self_check(
            {"expression": "sol[r][c] == sol[c][r]", "name": "转置对称",
             "data_file": ""}, ctx))
        assert is_ok(r)
        assert ctx._declared_invariants[0]["expr"] == "sol[r][c] == sol[c][r]"

    def test_missing_expression_rejected(self):
        from core.multi_agent_v2.tools.tool_registry import _handle_self_check
        r = asyncio.run(_handle_self_check({"expression": ""}))
        assert not is_ok(r)

    def test_violation_immediate_feedback(self, tmp_path):
        from core.multi_agent_v2.tools.tool_registry import _handle_self_check
        grid_file = tmp_path / "answer.json"
        grid_file.write_text(json.dumps(_NONSYMMETRIC), encoding="utf-8")
        ctx = SimpleNamespace(tool_results=[])
        r = asyncio.run(_handle_self_check(
            {"expression": "sol[r][c] == sol[c][r]", "name": "转置对称",
             "data_file": str(grid_file)}, ctx))
        assert not is_ok(r), "当场试评违例必须 err 反馈"
        assert "(0,1)" in str(r.get("error") or "")

    def test_ctx_none_no_crash(self):
        from core.multi_agent_v2.tools.tool_registry import _handle_self_check
        r = asyncio.run(_handle_self_check({"expression": "sol[r][c] == sol[c][r]"}))
        assert is_ok(r)


class TestUpdateGoalRejection:
    def test_complete_rejected_on_violation(self, tmp_path):
        from core.multi_agent_v2.tools.tool_registry import _handle_update_goal
        ctx = _ctx_with(tmp_path, _NONSYMMETRIC,
                        [{"expr": "sol[r][c] == sol[c][r]", "name": "转置对称"}])
        r = asyncio.run(_handle_update_goal(
            {"action": "complete", "reason": "解完了"}, ctx))
        assert not is_ok(r), "不变量违例必须驳回完成声明"
        assert getattr(ctx, "_agent_declared_complete", None) is not True
        blob = str(r.get("error") or r.get("data") or "")
        assert "(0,1)" in blob, "反例坐标必须直接告诉他"

    def test_complete_passes_when_satisfied(self, tmp_path, monkeypatch):
        """满足 → 不变量门放行 (验证器证据门在空 ctx 上可能拦, 这里只钉不变量语义):
        对照非对称驳回, 对称放行。"""
        from core.multi_agent_v2.tools.tool_registry import _handle_update_goal
        ctx = _ctx_with(tmp_path, _SYMMETRIC,
                        [{"expr": "sol[r][c] == sol[c][r]"}])
        r = asyncio.run(_handle_update_goal(
            {"action": "complete", "reason": "解完了"}, ctx))
        # 不变量门不得驳回 (message 无「不变量自检不通过」)
        blob = str(r.get("error") or "")
        assert "不变量" not in blob, f"对称网格不应被不变量门驳回: {blob[:200]}"
        # 对照语义钉死: 驳回只可能是验证器证据门 (空 ctx 无交付物), 不是不变量
        assert is_ok(r) or "不变量" not in blob


class TestWiringStructure:
    def test_react_core_kind_mapping(self):
        import core.multi_agent_v2.agents.react_core as rc
        assert rc._VERIFICATION_HARD_KINDS.get("invariant_violated") == "invariant_violation"
        src = open(rc.__file__, encoding="utf-8").read()
        assert "invariant_issue(ctx)" in src, "完成门/收尾兜底必须消费 invariant_issue"

    def test_orchestrator_rework_wiring(self):
        import core.multi_agent_v2.orchestration.orchestrator as orch
        assert "invariant_violation" in orch._REWORK_STANDBY_REASONS
        assert "invariant_violation" in orch._CONTRACT_FAILOVER_REASONS
        assert orch._FAILURE_CLASS_BY_REASON.get("invariant_violation") == \
            "artifact_verification_failed"
        assert "invariant_violation" in orch._RETRY_DIRECTIVES

    def test_no_degrade_exemption(self):
        import core.multi_agent_v2.agents.tool_executor as te
        assert "self_check" in te._NO_DEGRADE_TOOLS, \
            "self_check 违例是系统拒绝不是工具坏了, 不得降级 execute_python"
