"""回归守卫: 被拒的只读验证动作不渲染成失败证据 (2026-11-13 八数码现场)

事故: 会话 896351f8 八数码 seq 38 — 模型想跑 `node -e "..."` 自检 JS 语法，
被用户拒了 (permission_denied_by_user, 零副作用)。收尾总结写"刚才想用 node
自检但被拒了" → 八数码看着像"又失败了"；围棋没试 shell 验证反而看着干净。

根因: 旧 verify_claim.verification_issue 对 unbacked_claim 一律硬拦，不区分
"验证器真失败"和"被用户拒掉的只读自检"。用户拒一条零副作用的 node 解析，
不该让交付判定变红。

修法: has_denied_verification_action(ctx) 识别本会话被拒的**只读验证动作**
(node/grep/wc/cat/python 解析，不含 rm/mv/curl 外发，且指向本会话交付物)，
verification_issue 在 unbacked_claim 路径豁免之 —— 降级放行，不催改。
真验证器失败 (failed/stale_failure) / 交付物对不上 (html_*) 照旧硬拦。

红线: ① 只读验证类才豁免 (副作用动作不豁免); ② 必须指向本会话交付物;
③ 不影响 failed/stale/selftest/html 类 (那些是真失败，不豁免)。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import verify_claim as vc


def _mk_ctx(tool_results):
    return SimpleNamespace(
        tool_results=tool_results,
        task_description="在桌面写一个八数码游戏，输出单文件 HTML",
        final_answer="",
    )


def _write_result(path, content):
    return {
        "success": True,
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": content}},
        "result": {"ok": True},
    }


def _denied_shell_result(command):
    return {
        "success": False,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": {
            "error": "用户拒绝了 execute_shell 的执行请求",
            "permission_denied_by_user": True,
            "permission_reason": "用户拒绝了本次操作",
        },
    }


def _suite_claim_result():
    """模型在收尾答复里声称验证通过 (触发 unbacked_claim)。"""
    return {
        "success": True,
        "tool_call": {"name": "update_goal",
                      "arguments": {"action": "complete"}},
        "result": {"ok": True},
    }


# ── 识别层 ──────────────────────────────────────────────────────────────

def test_denied_node_check_is_recognized():
    """被拒的 node 自检 + 指向交付物 → has_denied_verification_action True。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html",
                      "<html><script>…</script></html>"),
        _denied_shell_result(
            'cd /Users/Admin/Desktop/eight-puzzle && node --check index.html'),
    ])
    assert vc.has_denied_verification_action(ctx) is True


def test_denied_grep_check_is_recognized():
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/go-game/index.html", "<html>…"),
        _denied_shell_result(
            'cd /Users/Admin/Desktop/go-game && grep -c "</html>" index.html'),
    ])
    assert vc.has_denied_verification_action(ctx) is True


def test_denied_side_effect_is_not_verification():
    """被拒的 rm/mv (副作用动作) 不算只读验证 → 不豁免。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html", "<html>"),
        _denied_shell_result(
            "rm -rf /Users/Admin/Desktop/eight-puzzle/index.html"),
    ])
    assert vc.has_denied_verification_action(ctx) is False


def test_denied_curl_not_verification():
    """被拒的外发 curl 不算只读验证。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/x.html", "<html>"),
        _denied_shell_result("curl https://example.com/upload"),
    ])
    assert vc.has_denied_verification_action(ctx) is False


def test_denied_must_point_to_own_deliverable():
    """被拒的 node 命令若不指向本会话交付物 → 不算 (防误豁免)。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html", "<html>"),
        _denied_shell_result("node --check /tmp/other_file.js"),
    ])
    assert vc.has_denied_verification_action(ctx) is False


def test_no_denial_is_false():
    """无被拒动作 → False。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html", "<html>"),
    ])
    assert vc.has_denied_verification_action(ctx) is False


def test_denial_success_true_not_counted():
    """success=True 的验证器运行不算"被拒"。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html", "<html>"),
        {
            "success": True,
            "tool_call": {"name": "execute_shell",
                          "arguments": {"command": "node --check index.html"}},
            "result": {"ok": True, "content": [{"text": "syntax OK"}]},
        },
    ])
    assert vc.has_denied_verification_action(ctx) is False


# ── 豁免层 (verification_issue) ────────────────────────────────────────

def test_unbacked_claim_downgraded_when_denied_check():
    """八数码现场: 声称"验证通过" + 被拒 node 自检 → unbacked_claim 降级放行。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html",
                      "<html><script>…</script></html>"),
        _denied_shell_result(
            'cd /Users/Admin/Desktop/eight-puzzle && node --check index.html'),
        _suite_claim_result(),
    ])
    ctx.final_answer = "文件已验证通过 ✅"
    issue = vc.verification_issue(ctx, ctx.final_answer)
    # 被拒自检豁免 → 不返回 unbacked_claim
    assert not (issue and issue.get("kind") == "unbacked_claim"), (
        f"被拒的只读自检不应渲染成 unbacked_claim 失败证据, 实际: {issue}")


def test_unbacked_claim_no_verifier_now_soft():
    """对照: 声称"验证通过" + 无被拒动作 + 无验证器通过记录。

    语义迁移 (2026-11-21 P0-A, 测试未删; 原函数名
    test_unbacked_claim_still_hard_without_denied_check): 旧口径「照旧硬拦」
    针对的场景是会话**没有**验证器族运行 + 任务无测试要求 —— 该场景现已
    降 soft 档（轻推 1 次 + 打 `_verification_unverified_claim` 标记放行，
    不挂弹窗）：门要的东西（验证器输出）agent 给不出，3 轮催改全是空转
    （会话 8614b72b 误伤根治）。声称仍必须被点名（kind 不变），变的是档位。
    """
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html",
                      "<html><script>…</script></html>"),
        _suite_claim_result(),
    ])
    ctx.final_answer = "文件已验证通过 ✅"
    issue = vc.verification_issue(ctx, ctx.final_answer)
    assert issue is not None
    assert issue.get("kind") == "unbacked_claim"
    assert issue.get("severity") == "soft", \
        f"零验证器 + 无测试要求 → P0-A 降 soft: {issue}"
    assert issue.get("counter") == "_verify_claim_soft_nudges", issue


def test_unbacked_claim_hard_when_verifier_ran():
    """hard 控制 (P0-A 红线): 会话**有**验证器族记录（通过但已过期）→ 门有
    对象可要，unbacked_claim 保持 hard（不许被 P0-A 误降）。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html",
                      "<html><script>…</script></html>"),
        {
            "success": True,
            "tool_call": {"name": "execute_shell",
                          "arguments": {"command": "bash check_game.sh"}},
            "result": {"ok": True,
                       "content": [{"text": "[本地] 返回码 0\n=== 3/3 checks passed ==="}]},
        },
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html",
                      "<html><script>v2</script></html>"),  # 通过之后又改文件
        _suite_claim_result(),
    ])
    ctx.final_answer = "文件已验证通过 ✅"
    issue = vc.verification_issue(ctx, ctx.final_answer)
    assert issue is not None
    assert issue.get("kind") == "unbacked_claim", issue
    assert issue.get("severity") == "hard", f"有验证器记录 → 保持 hard: {issue}"


def test_failed_verifier_not_exempted_by_denied_check():
    """真验证器失败 (failed) 不豁免 —— 被拒自检不掩盖真红。"""
    ctx = _mk_ctx([
        _write_result("/Users/Admin/Desktop/eight-puzzle/index.html",
                      "<html><script>…</script></html>"),
        _denied_shell_result(
            'cd /Users/Admin/Desktop/eight-puzzle && node --check index.html'),
        # 真验证器跑红 (pytest 失败)
        {
            "success": True,
            "tool_call": {"name": "execute_shell",
                          "arguments": {"command": "python3 -m pytest tests/"}},
            "result": {"ok": True,
                       "content": [{"text": "FAILED tests/test_a.py::test_x "
                                            "1 failed in 0.04s\n"
                                            "Traceback (most recent call last)"}]},
        },
        _suite_claim_result(),
    ])
    ctx.final_answer = "文件已验证通过 ✅"
    issue = vc.verification_issue(ctx, ctx.final_answer)
    # failed / unbacked_claim 都要拦 (真红不豁免)
    assert issue is not None
    assert issue.get("kind") in ("failed", "unbacked_claim"), (
        f"真验证器失败不豁免, 实际: {issue}")
