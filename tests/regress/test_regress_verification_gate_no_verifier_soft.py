"""回归守卫: 会话零验证器 + 任务无测试要求 → unbacked_claim 降 soft (P0-A, 2026-11-21)。

## 现场 (session 8614b72b)

任务「用 github-mcp 查 Univer 并下载到本地」**全程没有任何验证器**
（git clone / du / ls 都不属验证器族）。agent 把系统回执「✅ 交付物验证通过」
转述成「（3350 字节，验证通过）」→ 旧口径把转述当成 agent 自己的声称
→ unbacked_claim **hard 档** → 连催 3 轮 + 挂「继续修/收手」弹窗。
门要的东西 agent 给不出（没有验证器可跑），3 轮催改全是空转。

## 本文件钉住的行为 (P0-A)

① 会话**零**验证器族运行 + 任务不要求跑测试/自测 → unbacked_claim 从 hard 降
   soft：轻推 1 次（「回读/交叉核对 + 贴真实输出」，不再要"真跑验证器"），
   放行并打 `_verification_unverified_claim` 标记，**不挂弹窗**。
② 验证器真跑红（failed）→ 硬拦照旧（P0-A 不许退回 05127a28）。
③ 任务要求跑 pytest 但没跑 → **契约门**照判缺（分层不互吃：验证证据门只管
   "声称"，"该跑没跑"由 completion_contract 接住）；本门此时保持 hard。
④ 被拒只读验证动作豁免（八数码口径）不回归：被拒动作优先于 P0-A，直放。
⑤ 任务要求自测（自测/自检/跑一遍等措辞）→ 零验证器也保持 hard。
⑥ 有验证器族记录（通过已过期 stale pass）→ 保持 hard（门有对象可要）。

TDD: 本文件先红（现状 hard）后绿（P0-A 落地）。
弹窗层（finalize 不挂弹窗 / 提升放行）另见
tests/regress/test_regress_no_verifier_claim_no_popup_finalize.py。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import (  # noqa: E402
    _completion_contract_gate,
    _postcondition_gate,
)
from core.multi_agent_v2.agents import verify_claim as vc  # noqa: E402
from core.multi_agent_v2.agents.verify_claim import verification_issue  # noqa: E402


# ── 构造工具账本（与 test_regress_verifier_failed_blocks_complete 同模式）──

def _shell(cmd, text, success=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


def _write(path, content=""):
    return {
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": content}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }


def _goal():
    return {
        "tool_call": {"name": "update_goal", "arguments": {"action": "complete"}},
        "success": True,
        "result": {"ok": True},
    }


def _denied_shell_result(command):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": False,
        "result": {
            "error": "用户拒绝了 execute_shell 的执行请求",
            "permission_denied_by_user": True,
        },
    }


_VERIFY_FAIL = _shell(
    "bash verify/verify.sh",
    "[本地] 返回码 1\n=== 9/10 checks passed ===\n  cluster_format: FAIL",
)
_VERIFY_PASS = _shell(
    "bash verify/verify.sh",
    "[本地] 返回码 0\n=== 10/10 checks passed ===",
)

_TASK_DOWNLOAD = "用 github-mcp 查 Univer 并下载到本地"


def _no_verifier_ctx():
    """8614b72b 形状: 下载任务全程无验证器族命令, 收尾转述系统回执。"""
    ctx = RunContext(task_description=_TASK_DOWNLOAD)
    ctx.tool_results = [
        _shell("git clone --depth 1 https://github.com/dream-num/univer.git",
               "Cloning into 'univer'...\ndone"),
        _write("/Users/Admin/Desktop/univer_report.md",
               "# Univer 下载报告\n来源: github (dream-num/univer)"),
        _goal(),
    ]
    ctx.final_answer = "下载完成（3350 字节，验证通过）"
    ctx._agent_declared_complete = True
    return ctx


# ── ① 无验证器 + 无测试要求 → 降 soft ──────────────────────────────────

def test_no_verifier_claim_downgrades_to_soft():
    ctx = _no_verifier_ctx()
    issue = verification_issue(ctx, ctx.final_answer)
    assert issue is not None, "声称在场仍要报 issue (不静默吞掉)"
    assert issue["kind"] == "unbacked_claim", issue
    assert issue.get("severity") == "soft", \
        f"零验证器 + 无测试要求必须降 soft, 实际: {issue}"
    assert issue.get("counter") == "_verify_claim_soft_nudges", issue
    # 轻推文案不许要「重跑验证器」—— 本会话没有验证器可跑 (8614b72b 空转根因)
    assert "重跑验证器" not in issue["message"], issue["message"]


def test_soft_nudge_once_then_pass_no_popup():
    """完成门侧: 第一次轻推拦截, 第二次放行 + 打标记, 全程不挂弹窗。"""
    ctx = _no_verifier_ctx()
    blocked, reason = _postcondition_gate(ctx)
    assert blocked, "第一次要轻推一次"
    assert reason == "verification_claim_unbacked", reason
    ctx.final_answer = "下载完成（3350 字节，验证通过）"
    ctx._agent_declared_complete = True
    blocked, _r2 = _postcondition_gate(ctx)
    assert not blocked, "soft 只催 1 次, 第二次放行"
    assert getattr(ctx, "interrupted", False) is False
    assert getattr(ctx, "_verification_unverified_claim", False), "放行必须打标记留痕"
    assert getattr(ctx, "clarification_options", None) is None, "soft 不挂弹窗"
    assert getattr(ctx, "_verification_blocked", False) is False


# ── ② 验证器真红 → 硬拦不回退 (05127a28 红线) ─────────────────────────

def test_verifier_failed_still_hard():
    ctx = RunContext(task_description="修复数据管道")
    ctx.tool_results = [_VERIFY_FAIL]
    ctx.final_answer = "全部修复完成，验证通过"
    ctx._agent_declared_complete = True
    issue = verification_issue(ctx, ctx.final_answer)
    assert issue and issue.get("kind") == "failed", issue
    assert issue.get("severity") != "soft", "真验证器失败不许降 soft"


def test_stale_failure_still_one_rerun_nudge():
    """验证器失败后改了文件 → stale_failure 照旧只催一次重跑。"""
    ctx = RunContext(task_description="修复数据管道")
    ctx.tool_results = [_VERIFY_FAIL, _write("/tmp/pipeline.py", "fixed")]
    ctx.final_answer = "修复完成"
    issue = verification_issue(ctx, "修复完成")
    assert issue and issue.get("kind") == "stale_failure", \
        "stale_failure 照旧（改完必须重跑，只催一次，P0-A 不许改动）"


# ── ③ 任务要求跑测试 → 保持 hard + 契约门分层照判缺 ───────────────────

def test_task_requiring_pytest_keeps_hard():
    ctx = RunContext(task_description="修复数据管道，运行 pytest 确保全部测试通过")
    ctx.tool_results = [_write("/tmp/fix.py", "patch"), _goal()]
    ctx.final_answer = "修复完成，测试通过"
    ctx._agent_declared_complete = True
    issue = verification_issue(ctx, ctx.final_answer)
    assert issue and issue.get("kind") == "unbacked_claim", issue
    assert issue.get("severity") == "hard", "任务要求跑测试但没跑 → 保持 hard"


def test_task_requiring_pytest_contract_gate_still_catches():
    """分层不互吃: 验证门管声称, 「该跑没跑」由契约门接住。"""
    ctx = RunContext(task_description="修复数据管道，运行 pytest 确保全部测试通过")
    ctx.tool_results = [_write("/tmp/fix.py", "patch")]
    ctx.final_answer = "已完成"
    ctx._agent_declared_complete = True
    cont, creason = _completion_contract_gate(ctx)
    assert cont, "任务要求 pytest 没跑 → 契约门必须拦"
    assert creason == "completion_contract_unmet", creason
    assert "pytest" in str(ctx.forced_instructions), \
        f"契约纠正指令要点名缺的测试命令: {ctx.forced_instructions}"


def test_task_requiring_selftest_wording_keeps_hard():
    """任务措辞要求自测/自检 → 即便零验证器也保持 hard。"""
    ctx = RunContext(task_description="写一个八数码求解脚本，包含自测入口，跑一遍再交")
    ctx.tool_results = [_write("/tmp/puzzle.py", "def solve(): ..."), _goal()]
    ctx.final_answer = "脚本完成，验证通过"
    ctx._agent_declared_complete = True
    issue = verification_issue(ctx, ctx.final_answer)
    assert issue is not None
    assert issue.get("severity") != "soft", f"任务要求自测 → 不许降 soft: {issue}"


# ── ④ 被拒只读验证动作豁免口径不回归 ──────────────────────────────────

def test_denied_action_exemption_not_regressed():
    """被拒的只读自检优先于 P0-A: 直接放行 (连软推都不催)，而非转成 soft 催读。"""
    ctx = RunContext(task_description="在桌面写一个八数码游戏，输出单文件 HTML")
    ctx.tool_results = [
        _write("/Users/Admin/Desktop/eight-puzzle/index.html",
               "<html><script>…</script></html>"),
        _denied_shell_result("cd /Users/Admin/Desktop/eight-puzzle && node --check index.html"),
        _goal(),
    ]
    ctx.final_answer = "文件已验证通过 ✅"
    ctx._agent_declared_complete = True
    assert vc.has_denied_verification_action(ctx) is True
    assert verification_issue(ctx, ctx.final_answer) is None, \
        "被拒自检豁免照旧直放，不许被 P0-A 改写"


# ── ⑥ 有验证器族记录（stale pass）→ 保持 hard ────────────────────────

def test_verifier_records_exist_stale_pass_keeps_hard():
    """验证器跑过（通过）但之后又改文件 → 通过记录过期，声称仍无据 → hard。"""
    ctx = RunContext(task_description="修复数据管道")
    ctx.tool_results = [
        _write("/tmp/a.py", "v1"),
        _VERIFY_PASS,
        _write("/tmp/a.py", "v2"),
        _goal(),
    ]
    ctx.final_answer = "修复完成，验证通过"
    ctx._agent_declared_complete = True
    issue = verification_issue(ctx, ctx.final_answer)
    assert issue and issue.get("kind") == "unbacked_claim", issue
    assert issue.get("severity") == "hard", "有验证器记录 → 门有对象可要, 保持 hard"
