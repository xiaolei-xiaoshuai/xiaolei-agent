"""回归守卫: ⑬ 规格交叉核验必做缺项 verdict + 完成门 (_spec_completeness_gate)。

场景 (S7 实现天花板现场): 任务书点名 10 项要求（跑 `npx skills find`、
`python3 xxx.py` 自测、pytest 全绿等），agent 只做了 5 条且做得都对 →
三道考官全绿（只查「做没做坏」，不查「该做的全做没做」）→ 假 all_done。

根因两层:
  1. spec_verify 对 origin=task 点名的 command/test 准则在**零执行证据**时返
     None（「宁漏勿误杀」本是给 LLM 转述值留的口子）→ 不进 FAIL 分子；
  2. 规格交叉核验只当工具跑（update_goal / spec_reconcile），agent 从不调用 →
     确定性完成门 _postcondition_gate 上是盲区。

修法 (2026-12-12, 分支 fix/spec-crosscheck-quality-patrol):
  1. spec_evidence: origin=task 点名的 command/test 准则零执行证据 →
     entry `mandatory_missing=True`（found 保持 None 诚实表示「没跑到」），
     verdict FAIL 分子 + category=mandatory_missing（不再被 criteria_unverifiable
     吞掉）；spec_progress.missing 含它。
  2. react_core: 新 `_spec_completeness_gate` 进 `_postcondition_gate` 链
     （契约门之后）—— 有界催改 ≤2（判词 → forced_instructions）；耗尽
     exit_reason=quality_check_failed + last_error「质检未通过: {判词}」
     （自动接编排层 L1 原地自修 / L2 架唤醒，主代理出口弹窗由
     _mount_quality_check_confirm 统一挂，零新增接线）。
  3. tool_registry: update_goal 规格门硬缺项判据并入 mandatory_missing（工具面
     同口径）；spec_reconcile FAIL 文案单独一段「必做项缺席」+ metadata 键。
  4. 回滚开关: XIAOLEI_SPEC_CROSSCHECK=off → mandatory_missing 恒 False，
     全量回到修复前 P2/P3 语义。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

import core.multi_agent_v2.agents.spec_evidence as se  # noqa: E402
from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    SpecEvidence,
    spec_progress,
    spec_verify,
)


@pytest.fixture(autouse=True)
def _env_on(monkeypatch):
    """默认开（auto）；个别用例显式 monkeypatch 成 off。"""
    monkeypatch.setenv("XIAOLEI_SPEC_CROSSCHECK", "auto")
    monkeypatch.setenv("XIAOLEI_SPEC_EVIDENCE", "auto")
    yield


def _run(command, text="OK: 5/5 checks passed", success=True, exit_note="返回码 0"):
    """execute_shell 单条 tool_result（result 文本 + 退出码回显，verify_claim 口径）。"""
    result = text if not exit_note else f"{text}\n{exit_note}"
    if not success:
        result = f"{result}\n命令执行失败"
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": result,
    }


def _crit(kind, value, origin="task"):
    return {
        "id": f"{kind}:{value}".lower(),
        "kind": kind,
        "value": value,
        "origin": origin,
        "quote": value,
        "why": "任务书点名",
    }


def _snap(*crits):
    return {"raw": "任务书原文", "version": 1, "criteria": list(crits)}


def _ev(*results):
    return SpecEvidence(
        tool_results=list(results),
        written_paths=set(),
        git_changed=None,
        repo_root=None,
    )


# ── spec_verify verdict 层 ─────────────────────────────────────────────────


class TestMandatoryMissingVerdict:
    def test_task_command_not_run_is_fail(self):
        """任务书点名的 command 零执行记录 → mandatory_missing → FAIL。"""
        rep = spec_verify(_snap(_crit("command", "npx skills find")), _ev(), "交付物", None)
        assert rep["verdict"] == "FAIL"
        e = rep["criteria"][0]
        assert e["found"] is None  # 诚实：没跑到，不是矛盾证据
        assert e["mandatory_missing"] is True
        assert e["category"] == "mandatory_missing"
        assert all(x is not e for x in rep["criteria_unverifiable"])

    def test_context_command_not_run_still_pass(self):
        """context 来源（非任务书点名）零执行记录 → 旧 None 语义，不 FAIL。"""
        rep = spec_verify(
            _snap(_crit("command", "npx skills find", origin="context")), _ev(), "交付物", None
        )
        assert rep["verdict"] == "PASS"
        e = rep["criteria"][0]
        assert e["found"] is None
        assert e["mandatory_missing"] is False
        assert e["category"] == "unverifiable"
        assert e in rep["criteria_unverifiable"]

    def test_task_command_ran_pass(self):
        """点名 command 跑过且成功 → found=True，PASS。"""
        rep = spec_verify(
            _snap(_crit("command", "npx skills find")),
            _ev(_run("npx skills find")),
            "交付物",
            None,
        )
        assert rep["verdict"] == "PASS"
        assert rep["criteria"][0]["found"] is True
        assert rep["criteria"][0]["mandatory_missing"] is False

    def test_task_command_ran_failed_is_fail(self):
        """点名 command 跑了但失败 → found=False → FAIL（旧语义不变）。"""
        rep = spec_verify(
            _snap(_crit("command", "npx skills find")),
            _ev(_run("npx skills find", success=False)),
            "交付物",
            None,
        )
        assert rep["verdict"] == "FAIL"
        assert rep["criteria"][0]["found"] is False
        assert rep["criteria"][0]["mandatory_missing"] is False

    def test_task_test_zero_verifier_runs_mandatory(self):
        """点名 test 准则零验证器 run → 必做缺席 → FAIL。"""
        rep = spec_verify(
            _snap(_crit("test", "tests/test_sort.py")), _ev(), "交付物", None
        )
        assert rep["verdict"] == "FAIL"
        e = rep["criteria"][0]
        assert e["found"] is None
        assert e["mandatory_missing"] is True

    def test_task_test_named_target_never_ran_mandatory(self):
        """跑了全量 pytest，但点名的 test 文件从没跑过 → 必做缺席 → FAIL。"""
        rep = spec_verify(
            _snap(_crit("test", "tests/test_sort.py")),
            _ev(_run("pytest")),
            "交付物",
            None,
        )
        assert rep["verdict"] == "FAIL"
        assert rep["criteria"][0]["mandatory_missing"] is True

    def test_test_all_unknown_not_mandatory(self):
        """跑过但全 unknown（判不出 pass/fail）→ 不误杀，旧 None 语义。"""
        rep = spec_verify(
            _snap(_crit("test", "tests/test_sort.py")),
            _ev(_run("python3 util.py", text="done", exit_note="")),
            "交付物",
            None,
        )
        e = rep["criteria"][0]
        assert e["found"] is None
        assert e["mandatory_missing"] is False
        assert rep["verdict"] == "PASS"

    def test_env_off_rolls_back(self, monkeypatch):
        """XIAOLEI_SPEC_CROSSCHECK=off → 全量回滚修复前语义（PASS + unverifiable）。"""
        monkeypatch.setenv("XIAOLEI_SPEC_CROSSCHECK", "off")
        rep = spec_verify(_snap(_crit("command", "npx skills find")), _ev(), "交付物", None)
        assert rep["verdict"] == "PASS"
        e = rep["criteria"][0]
        assert e["mandatory_missing"] is False
        assert e["category"] == "unverifiable"
        assert e in rep["criteria_unverifiable"]

    def test_spec_progress_missing_includes_mandatory(self):
        """spec_progress.missing 含必做缺席项（found 非 True 即 missing）。"""
        out = spec_progress(
            _snap(_crit("command", "npx skills find")), "交付物", None, _ev()
        )
        assert out["missing"] == ["npx skills find"]
        assert out["ratio"] == 0.0


# ── react_core 完成门层 ────────────────────────────────────────────────────


def _ctx(criteria=(), tool_results=(), subagent=False, blocks=0, final_answer="已交付"):
    ctx = SimpleNamespace()
    ctx.tool_results = list(tool_results)
    ctx._written_file_paths = []
    ctx.spec_snapshot = _snap(*criteria) if criteria else {"raw": "", "version": 1}
    ctx.final_answer = final_answer
    ctx._agent_declared_complete = False
    ctx.forced_instructions = ""
    ctx.plan_only_mode = False
    ctx._verification_blocked = False
    ctx._is_subagent = subagent
    ctx._spec_crosscheck_blocks = blocks
    ctx.last_error = None
    ctx.exit_reason = None
    ctx.interrupted = False
    ctx._spec_unverified = False
    ctx.clarification_options = []
    ctx.clarification_question = ""
    ctx._goal_round_active = False
    ctx.exit_reasons = []
    return ctx


class TestSpecCompletenessGate:
    @pytest.fixture(autouse=True)
    def _gate(self):
        from core.multi_agent_v2.agents import react_core as rc

        self.rc = rc
        self.gate = rc._spec_completeness_gate

    def test_noop_no_criteria(self):
        ctx = _ctx()
        assert self.gate(ctx) == (False, "")
        assert ctx.exit_reason is None

    def test_noop_env_off(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SPEC_CROSSCHECK", "off")
        ctx = _ctx(criteria=[_crit("command", "npx skills find")])
        assert self.gate(ctx) == (False, "")
        assert ctx.exit_reason is None

    def test_noop_mid_round_not_close_path(self):
        ctx = _ctx(criteria=[_crit("command", "npx skills find")], final_answer=None)
        assert self.gate(ctx) == (False, "")
        assert ctx.exit_reason is None

    def test_noop_verification_blocked_popup_state(self):
        ctx = _ctx(criteria=[_crit("command", "npx skills find")])
        ctx._verification_blocked = True
        assert self.gate(ctx) == (False, "")
        assert ctx.exit_reason is None

    def test_noop_all_present(self):
        ctx = _ctx(criteria=[_crit("command", "npx skills find")],
                   tool_results=[_run("npx skills find")])
        assert self.gate(ctx) == (False, "")
        assert ctx.final_answer == "已交付"

    def test_nudge_bounded(self):
        ctx = _ctx(criteria=[_crit("command", "npx skills find")])
        blk, reason = self.gate(ctx)
        assert blk is True
        assert reason == "spec_completeness_required"
        assert ctx._spec_crosscheck_blocks == 1
        assert "规格交叉核验" in ctx.forced_instructions
        assert "npx skills find" in ctx.forced_instructions
        assert ctx.final_answer == ""  # 完成声明被清, 下一轮补做
        assert ctx._agent_declared_complete is False
        assert ctx.exit_reason is None  # 催改期不判死

    def test_exhausted_subagent_fails_honest(self):
        ctx = _ctx(criteria=[_crit("command", "npx skills find")], subagent=True, blocks=2)
        blk, reason = self.gate(ctx)
        assert blk is False
        assert reason == "quality_check_failed"
        assert ctx.exit_reason == "quality_check_failed"
        assert str(ctx.last_error).startswith("质检未通过:")
        assert "npx skills find" in ctx.last_error
        assert ctx.interrupted is True
        assert ctx.final_answer == ""

    def test_exhausted_main_agent_marks_unverified(self):
        ctx = _ctx(criteria=[_crit("command", "npx skills find")], blocks=2)
        blk, reason = self.gate(ctx)
        assert blk is False
        assert reason == "quality_check_failed"
        assert ctx._spec_unverified is True
        assert ctx.interrupted is True
        # 弹窗不在此挂（出口 _mount_quality_check_confirm 统一挂, 判词走 last_error）

    def test_chain_insertion_calls_gate(self, monkeypatch):
        """""_postcondition_gate" 链上真的调到规格门（契约门之后、验证门之前）。"""
        from core.multi_agent_v2.agents import react_core as rc

        # 上游门 no-op，让链走到规格门（规格门本身真跑）
        monkeypatch.setattr(rc, "_is_waiting_state", lambda ctx: False)
        monkeypatch.setattr(rc, "_verification_evidence_gate", lambda ctx: (False, ""))
        monkeypatch.setattr(rc, "_postcondition_gate_inner", lambda ctx: (False, ""))
        monkeypatch.setattr(rc, "_completion_contract_gate", lambda ctx: (False, ""))
        ctx = _ctx(criteria=[_crit("command", "npx skills find")])
        assert rc._postcondition_gate(ctx) == (True, "spec_completeness_required")


# ── 工具面同口径（结构守卫）────────────────────────────────────────────────


class TestToolPathParity:
    def test_update_goal_hard_missing_includes_mandatory(self):
        """update_goal 规格门硬缺项判据必须并入 mandatory_missing（工具面同口径）。"""
        src = (PROJECT_ROOT / "core" / "multi_agent_v2" / "tools" / "tool_registry.py").read_text(
            encoding="utf-8"
        )
        assert '_c.get("mandatory_missing")' in src

    def test_spec_reconcile_fail_branch_reports_mandatory(self):
        """spec_reconcile FAIL 文案/metadata 必须含「必做项缺席」段。"""
        src = (PROJECT_ROOT / "core" / "multi_agent_v2" / "tools" / "tool_registry.py").read_text(
            encoding="utf-8"
        )
        assert "无执行证据（必做项缺席）" in src
        assert '"mandatory_missing":' in src


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
