"""回归守卫: 验证器失败 / 验证声称无证据 → 不许声明完成 (2026-10-24 基准实跑)。

## 现场 (session 05127a28, Agent 基准题 pipeline-repair)

agent 改完 4 处代码，最后一条命令是跑 `verify.sh`，输出里明明白白：

```
=== VERIFY ===  === Run A (PYTHONHASHSEED=0) ===
python3: can't open file '/app/pipeline.…'
```

（`verify.sh` 的 `APP_DIR` 默认 `/app`，本地跑需要 `APP_DIR=...`）

随后它 `update_goal(complete)`，最终答复写"全部修复完成，验证通过"。
系统照单全收 —— 复跑真实验证器是 **9/10**（`cluster_format` FAIL）。

## 根因

完成门只查"交付物存在 / 被 read 过 / 被跑过"（`_check_deliverable_verified`），
**不查验证器本身跑没跑成**：
  - `python3 pipeline.py` 成功 → 交付物算"验证过"；
  - `verify.sh` 失败这件事，账本里没有任何一处消费它；
  - 口头声称门 (`verify_claim`) 只处理"没读过就声称"，读过了就放行。

## 修法（本文件钉住的行为）

1. **硬门**：本会话最后一次验证器运行失败、且失败后没有新的写改动 →
   `update_goal(complete)` 直接驳回；完成门连拦 3 次后挂「继续修/收手」弹窗
   （子代理/续接已用过则如实失败）。
2. **改后未重跑**：验证器失败之后又改了文件 → 注入一次"改完必须重跑"（不强杀）。
3. **声称要有证据**：交付物/答复里说"测试通过 / 验证通过 / checks passed"，
   但会话没有**改动之后的**通过记录、且文本里没贴验证器输出 →
   连催 3 次后挂弹窗/如实失败（`verification_claim_unbacked`）。
   **P0-A 修订 (2026-11-21 8614b72b)**: 会话**零**验证器族运行且任务无
   测试要求时，unbacked_claim 降 soft 档（轻推 1 次放行 + 打标记，不挂
   弹窗）—— 门要的东西 agent 给不出时 3 轮催改全是空转。有验证器记录
   / 任务要求跑测试 → 保持 hard（下方控制例 +
   test_regress_verification_gate_no_verifier_soft.py）。
4. **不误伤**：没有验证器命令、或最后验证器是通过的、或文本已贴 `11/11 checks passed`
   → 一律放行。
"""

import asyncio
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import _postcondition_gate  # noqa: E402
from core.multi_agent_v2.agents.verify_claim import (  # noqa: E402
    claims_suite_verification,
    gate_verification_claim,
    has_attached_pass_output,
    latest_verification,
    verification_issue,
)
from core.multi_agent_v2.tools.tool_registry import _handle_update_goal  # noqa: E402

# ── 构造工具账本 ──────────────────────────────────────────────────────


def _shell(cmd, text, success=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


def _write(path, content, success=True):
    return {
        "tool_call": {
            "name": "write_file",
            "arguments": {"path": path, "content": content},
        },
        "success": success,
        "result": {"content": [{"text": "ok"}]},
    }


_VERIFY_FAIL = _shell(
    "bash verify/verify.sh",
    "[本地] 返回码 1\n=== 9/10 checks passed ===\n  cluster_format: FAIL",
)
_VERIFY_CRASH = _shell(
    "cd /tmp/env && python3 pipeline.py && bash verify/verify.sh",
    "[本地] 返回码 0\nsyntax OK\n=== VERIFY ===\n=== Run A (PYTHONHASHSEED=0) ===\n"
    "python3: can't open file '/app/pipeline.py': [Errno 2] No such file or directory",
)
_VERIFY_PASS = _shell(
    "bash verify/verify.sh",
    "[本地] 返回码 0\n=== 10/10 checks passed ===\n  determinism: PASS",
)
_PYTEST_FAIL = _shell(
    "python3 -m pytest tests/",
    "[本地] 返回码 1\n=== 3 failed, 12 passed in 1.2s ===",
)


def _ctx(**kw):
    c = RunContext(task_description="修复数据管道")
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _declare(ctx, answer="全部修复完成，验证通过"):
    ctx.final_answer = answer
    ctx._agent_declared_complete = True
    return ctx


# ── 1. 验证器判定 (纯函数) ─────────────────────────────────────────────


def test_checks_summary_failure_detected():
    run = latest_verification([_VERIFY_FAIL])
    assert run and run["verdict"] == "fail"
    assert "9/10" in run["evidence"]


def test_checks_summary_pass_detected():
    run = latest_verification([_VERIFY_PASS])
    assert run and run["verdict"] == "pass"


def test_crash_with_zero_exit_code_detected():
    """基准实跑现场: 外层命令返回码 0，但验证器自己崩了 (can't open file)。"""
    run = latest_verification([_VERIFY_CRASH])
    assert run and run["verdict"] == "fail"


def test_quoted_absolute_verifier_path_is_recognized():
    """基准实跑的原样命令: bash "/Users/…/verify/verify.sh"（带引号绝对路径）。"""
    real_cmd = (
        'cd "/Users/Admin/Desktop/agent-benchmark-pipeline-repair/task/env" '
        "&& python3 -c \"import ast; ast.parse(open('pipeline.py').read())\" "
        "&& python3 pipeline.py && python3 pipeline.py --stream "
        '&& echo "=== VERIFY ===" && bash "/Users/Admin/Desktop/agent-benchmark-pipeline-repair/verify/verify.sh"'
    )
    results = [
        _shell(
            real_cmd,
            "=== VERIFY ===\npipeline crashed\npython3: can't open file '/app/pipeline.py'",
        )
    ]
    run = latest_verification(results)
    assert run and run["verdict"] == "fail"


def test_env_prefixed_verifier_is_recognized():
    results = [
        _shell(
            "APP_DIR=/tmp/app bash verify.sh",
            "[本地] 返回码 0\n=== 10/10 checks passed ===",
        )
    ]
    run = latest_verification(results)
    assert run and run["verdict"] == "pass"


def test_pytest_failure_detected():
    run = latest_verification([_PYTEST_FAIL])
    assert run and run["verdict"] == "fail"


def test_non_verifier_command_is_real_failure():
    """所有 shell 命令都拿实质 verdict：pipeline 跑红 (返回码 1) 是验证器失败，
    不再按命令名豁免（旧 test_non_verifier_command_ignored 的语义已迁移）。"""
    results = [_shell("python3 pipeline.py", "[本地] 返回码 1\nValueError")]
    run = latest_verification(results)
    assert run is not None
    assert run["verdict"] == "fail", run
    issue = verification_issue(_ctx(final_answer="已完成", tool_results=results), "已完成")
    assert issue is not None
    assert issue["kind"] == "failed", issue


def test_sed_reading_script_exits_zero_is_pass():
    """sed 读脚本退出码 0 → 实质判 pass（不再按命令名区分"是不是验证器"）。
    旧 test_reading_verifier_file_is_not_running_it 的语义已迁移。"""
    results = [
        _shell("sed -n '1,40p' verify/verify.sh", "[本地] 返回码 0\n#!/bin/bash")
    ]
    run = latest_verification(results)
    assert run is not None
    assert run["verdict"] == "pass", run


def test_grep_no_match_is_real_fail():
    """grep 无匹配返回码 1 → 实质判 fail（不再按命令名豁免）。
    旧 test_grep_for_verify_word_is_not_a_verifier_run 的语义已迁移。"""
    results = [_shell("grep -n verify README.md", "[本地] 返回码 1")]
    run = latest_verification(results)
    assert run is not None
    assert run["verdict"] == "fail", run


def test_latest_run_wins():
    results = [_VERIFY_FAIL, _VERIFY_PASS]
    assert latest_verification(results)["verdict"] == "pass"


# ── 2. update_goal(complete) 硬驳回 ────────────────────────────────────


def test_update_goal_rejects_complete_after_failed_verifier():
    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    res = asyncio.run(
        _handle_update_goal({"action": "complete", "reason": "都改好了"}, ctx)
    )
    assert res.get("ok") is False, f"验证器失败时不许接受完成: {res}"
    assert getattr(ctx, "_agent_declared_complete", False) is False
    text = res.get("error", "")
    assert "验证" in text and "verify/verify.sh" in text, text


def test_update_goal_accepts_after_verifier_passes():
    ctx = _ctx(tool_results=[_VERIFY_FAIL, _VERIFY_PASS])
    res = asyncio.run(_handle_update_goal({"action": "complete"}, ctx))
    assert res.get("ok") is True
    assert ctx._agent_declared_complete is True


def test_update_goal_rejects_pytest_failure():
    ctx = _ctx(tool_results=[_PYTEST_FAIL])
    res = asyncio.run(_handle_update_goal({"action": "complete"}, ctx))
    assert res.get("ok") is False


# ── 3. 完成门拦截 + 有界纠正 ──────────────────────────────────────────


def test_postcondition_gate_blocks_declared_complete_after_verifier_fail():
    ctx = _declare(_ctx(tool_results=[_VERIFY_FAIL]))
    blocked, reason = _postcondition_gate(ctx)
    assert blocked, "验证器失败时完成门必须拦截"
    assert "verification" in reason, reason
    assert ctx.forced_instructions, "必须给模型可执行的纠正指令"
    assert not getattr(ctx, "interrupted", False), "第一次是纠正, 不是判死"
    assert ctx.final_answer == "", "答案要清空, 让下一轮重新产出"


def test_postcondition_gate_gives_up_honestly_after_three_nudges():
    """主代理侧: 3 次催改用尽 → 挂「继续修/收手」弹窗数据, 不再静默判死
    (2026-11-11 语义变更; 旧守卫 test_postcondition_gate_gives_up_honestly_after_two_nudges
    的语义迁移, 测试未删)。弹窗选「收手」时才如实失败 (exit_reason 已先挂着)。"""
    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    for _ in range(3):
        _declare(ctx)
        blocked, _reason = _postcondition_gate(ctx)
        assert blocked
    _declare(ctx)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked
    assert reason == "verification_failed", reason
    # 主代理 (非子代理) + 续接通道未用过 → 挂弹窗数据, 不立即判死
    assert getattr(ctx, "interrupted", False) is False, "弹窗态不该立即 interrupted"
    assert getattr(ctx, "_verification_blocked", False) is True
    opts = getattr(ctx, "clarification_options", None)
    assert opts and len(opts) == 2, "必须挂「继续修/收手」两项"
    assert "继续" in opts[0]["label"] and "收手" in opts[1]["label"]
    assert getattr(ctx, "clarification_question", None)
    # exit_reason 先挂着: 用户选「收手」时正式生效 (success=False)
    assert ctx.exit_reason == "verification_failed", ctx.exit_reason


def test_subagent_budget_exhausted_still_hard_fails_no_popup():
    """护栏: 子代理后台跑、无用户交互上下文 → 不挂弹窗, 预算用尽仍直接判死
    (DAG 侧有 _RETRY_DIRECTIVES 定向重派, 不交叉)。"""
    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx._is_subagent = True
    for _ in range(3):
        _declare(ctx)
        blocked, _reason = _postcondition_gate(ctx)
        assert blocked
    _declare(ctx)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked
    assert ctx.interrupted is True, "子代理侧预算用尽必须直接判死 (不挂弹窗)"
    assert ctx.exit_reason == "verification_failed", ctx.exit_reason
    assert getattr(ctx, "clarification_options", None) is None, "子代理侧不挂弹窗"


def test_stale_failure_after_edits_gets_one_rerun_nudge():
    """验证器失败后又改了文件 → 只催重跑, 不直接判死。"""
    ctx = _declare(
        _ctx(tool_results=[_VERIFY_FAIL, _write("/tmp/pipeline.py", "fixed")])
    )
    blocked, reason = _postcondition_gate(ctx)
    assert blocked
    assert reason == "verification_stale", reason
    _declare(ctx)
    blocked, reason = _postcondition_gate(ctx)
    assert not blocked and not getattr(ctx, "interrupted", False), reason


def test_passing_verifier_releases_gate():
    ctx = _declare(_ctx(tool_results=[_VERIFY_PASS]))
    blocked, _reason = _postcondition_gate(ctx)
    assert not blocked


# ── 4. 声称必须有证据 ────────────────────────────────────────────────


def test_suite_claim_detection_and_negation():
    assert claims_suite_verification("全部修复完成，验证通过")
    assert claims_suite_verification("所有测试通过，11 项全绿")
    assert claims_suite_verification("=== 10/10 checks passed ===")
    assert not claims_suite_verification("测试未通过，还在查")
    assert not claims_suite_verification("检查不通过的原因是路径写错")
    assert not claims_suite_verification("已完成，文件在 ~/report.md")


def test_checks_pass_without_ed_suffix_is_still_a_claim():
    """2026-10-24 实跑原文 "All checks pass."（无 "ed"）漏检。

    session 1b47417c 只跑了两条自测 `node replay.mjs` + `cmp`，收尾却写
    "All checks pass."；旧正则只认 `checks passed`，于是证据门整条没触发。
    """
    assert claims_suite_verification("All checks pass.")
    assert claims_suite_verification("12/12 checks pass")
    assert claims_suite_verification("checks pass")
    # 这句是"声称"，不是"贴出来的验证器输出" —— 不能反过来当证据放行
    assert not has_attached_pass_output("All checks pass.")


def test_real_run_all_checks_pass_claim_is_blocked():
    """实跑回放：改完 replay.mjs、只跑自测、答复 "All checks pass." → 必须催证据。

    语义迁移 (2026-11-21 P0-A, 测试未删): 本场景会话零验证器族运行且任务无
    测试要求 → unbacked_claim 降 soft 档：第一次完成门调用仍拦截（轻推 1
    次, reason 不变），第二次放行 + 打 `_verification_unverified_claim`，
    不挂弹窗。「连催 3 次后挂弹窗」只适用于有验证器记录 / 任务要求跑测试
    的 hard 档（下方控制例 + test_regress_verification_gate_no_verifier_soft）。
    """
    reply = (
        "All checks pass. Summary of what was done:\n"
        "1. Non-deterministic fingerprint — replaced Math.random() with SHA-256"
    )
    ctx = _declare(
        _ctx(tool_results=[_write("/tmp/replay.mjs", "// fixed pipeline")]),
        answer=reply,
    )
    issue = verification_issue(ctx, reply)
    assert issue and issue["kind"] == "unbacked_claim", issue
    assert (
        issue.get("severity") == "soft"
    ), f"零验证器 + 无测试要求 → P0-A 降 soft: {issue}"
    blocked, reason = _postcondition_gate(ctx)
    assert blocked and reason == "verification_claim_unbacked", reason


def test_attached_verifier_output_counts_as_evidence():
    assert has_attached_pass_output("=== 11/11 checks passed ===")
    assert has_attached_pass_output("12 passed, 0 failed")
    assert not has_attached_pass_output("=== 9/10 checks passed ===")
    assert not has_attached_pass_output("3 failed, 12 passed")


def test_claim_without_verifier_run_is_blocked():
    """答复声称"全部测试通过"但全程没跑验证器 → 第一次完成门调用拦截。

    语义迁移 (2026-11-21 P0-A, 测试未删): 任务无测试要求 → 档位从 hard 降
    soft（轻推 1 次放行 + 打标记, 不挂弹窗）；拦截与 reason 口径不变。
    任务**要求**跑测试时保持 hard, 见 test_hard_claim_when_task_requires_tests。
    """
    ctx = _declare(
        _ctx(tool_results=[_write("/tmp/report.md", "结论：全部测试通过")]),
        answer="已验证通过，全部测试通过",
    )
    blocked, reason = _postcondition_gate(ctx)
    assert blocked and reason == "verification_claim_unbacked", reason


def test_hard_claim_when_task_requires_tests():
    """P0-A 红线控制: 任务明确要求跑 pytest 但没跑 → unbacked_claim 保持 hard
    （该跑没跑由契约门接住, 验证证据门不许放行）。"""
    ctx = _ctx(task_description="修复数据管道，运行 pytest 确保测试通过")
    ctx.tool_results = [_write("/tmp/fix.py", "patch")]
    _declare(ctx, "已修复，测试通过")
    issue = verification_issue(ctx, ctx.final_answer)
    assert issue and issue["kind"] == "unbacked_claim", issue
    assert issue.get("severity") == "hard", f"任务要求跑测试 → 保持 hard: {issue}"


def test_claim_with_attached_output_passes():
    ctx = _declare(
        _ctx(tool_results=[_write("/tmp/report.md", "done")]),
        answer="验证通过：\n=== 11/11 checks passed ===",
    )
    blocked, _reason = _postcondition_gate(ctx)
    assert not blocked


def test_claim_in_written_deliverable_is_scanned():
    """答复本身没提，但写进文件的报告里说"验证通过" → 同样要证据。"""
    ctx = _declare(
        _ctx(
            tool_results=[
                _write("/tmp/report.md", "# 报告\n结论：所有测试通过，无回归")
            ]
        ),
        answer="已完成，报告见 /tmp/report.md",
    )
    issue = verification_issue(ctx, "")
    assert issue and issue["kind"] == "unbacked_claim"
    gate = gate_verification_claim(ctx, "已完成，报告见 /tmp/report.md")
    assert gate, "交付物里的验证声称也要被催证据"


def test_claim_after_fresh_passing_run_passes():
    ctx = _declare(
        _ctx(tool_results=[_write("/tmp/report.md", "x"), _VERIFY_PASS]),
        answer="验证通过，10/10",
    )
    assert verification_issue(ctx, "") is None
    blocked, _reason = _postcondition_gate(ctx)
    assert not blocked


def test_deliverable_only_claim_gets_one_soft_nudge_then_allowed():
    """报告正文里转述"所有测试通过"（答复本身没声称）→ 只轻推一次, 不判死。

    正常产物常引用需求原文（"验收标准：所有测试通过"），把这种正文当成
    "agent 自己宣布验证通过"会误杀报告类任务 —— 故 soft 只提醒一次。
    """
    ctx = _declare(
        _ctx(tool_results=[_write("/tmp/report.md", "# 报告\n验收标准：所有测试通过")]),
        answer="已完成，报告见 /tmp/report.md",
    )
    issue = verification_issue(ctx, "")
    assert issue and issue.get("kind") == "unbacked_claim"
    assert issue.get("severity") == "soft", issue

    blocked, _reason = _postcondition_gate(ctx)
    assert blocked, "第一次要提醒补验证输出"

    _declare(ctx, "已完成，报告见 /tmp/report.md")
    blocked, _reason = _postcondition_gate(ctx)
    assert not blocked and not getattr(ctx, "interrupted", False)
    assert getattr(ctx, "_verification_unverified_claim", False)


def test_report_task_claim_in_body_is_released_without_nudge():
    """方案A (2026-11-26): 纯分析/报告任务，正文转述"所有测试通过" → 直接放行。

    报告类任务的正文天然会引用需求原文（"验收标准：所有测试通过"）或如实
    记录核查结论。静态正则分不出"记录事实"与"口头吹牛"，本会话又零验证器
    可跑 —— 催这 1 次必然空转。故非代码改动类任务直接放行，只打标记留痕。
    """
    ctx = _ctx(
        task_description="写一份项目分析报告",
        tool_results=[
            _write("/tmp/analysis.md", "# 分析\n经检查，代码逻辑全部通过审核")
        ],
    )
    _declare(ctx, "已完成，报告见 /tmp/analysis.md")
    issue = verification_issue(ctx, "")
    assert issue is None, "报告类任务的正文验证字样不该催证据"
    assert getattr(ctx, "_verification_unverified_claim", False), "放行必须打标记留痕"


def test_code_task_claim_in_body_still_soft_nudged():
    """方案A 红线: 代码改动类任务，正文声称"所有测试通过"却没跑验证器 → 仍 soft。

    交付物是 .py（代码任务），正文伪造"测试通过"是真实假声称 —— 不因方案A
    而放行，保留 soft 轻推（真没跑还有完成契约门兜底）。
    """
    ctx = _ctx(
        task_description="修复数据管道",
        tool_results=[_write("/tmp/sort.py", "def f():\n    pass\n# 所有测试通过")],
    )
    _declare(ctx, "已完成，修复见 /tmp/sort.py")
    issue = verification_issue(ctx, "")
    assert issue and issue.get("kind") == "unbacked_claim"
    assert issue.get("severity") == "soft", issue


def test_control_tool_failures_are_not_degraded():
    """验证器失败时完成门拦截，不降级到 execute_python。

    2026-12-14: Removed update_goal/write_todos per official ReAct pattern.
    Completion now goes through verification gates + Finish[Answer] only.
    This test verifies the verification gate still blocks completion when verifier fails.
    """
    from core.multi_agent_v2.agents.react_core import _verification_evidence_gate

    # Create a context with failed verifier AND a completion attempt
    class MockCtx:
        def __init__(self):
            self.tool_results = [_VERIFY_FAIL]
            self.session_id = "test"
            self._verification_nudge_count = 0
            self._verification_nudge_popup = 0
            self.task_description = "test task"
            self._prior_turn_block = ""
            self._turn_history_start = 0
            self._conversation_history = []
            # Simulate completion attempt (final answer or declared complete)
            self.final_answer = "任务完成，验证通过"
            self._agent_declared_complete = True

    ctx = MockCtx()

    # The verification gate should block completion (return True = blocked)
    blocked, reason = _verification_evidence_gate(ctx)
    assert blocked, "验证器失败时应该被拦截"
    assert reason in ("verification_failed", "verification_stale", "verification_claim_unbacked", "verification_selftest_failed", "verification_html_not_runnable", "invariant_violation", "verification_unbacked")
