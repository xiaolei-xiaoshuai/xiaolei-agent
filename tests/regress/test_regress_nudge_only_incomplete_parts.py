# tests/regress/test_regress_nudge_only_incomplete_parts.py
"""回归守卫: 完成/验证门的纠正语只催"补缺的", 不许从头重做 (2026-11-09 cdd6e9ae)。

现场: 完成契约门/验证门只催「请跑 pytest / 请补文件」，LLM 拿到纠正后花 9 分钟
从头重探查（重读已读文件、重跑已跑过的测试），而不是只补缺的那一项。

修法: 三处门（完成契约 nudge / 验证门 failed+stale / 交付物自测三类）各自在
原有文案**之后**追加同一句硬约束，旧文案一律不动：
    ONLY_MISSING_PARTS_HINT = "本回合已完成的步骤…不得从头重做，只补缺少的部分…"

守卫目标:
  1) 共享常量同时含「不得从头重做」「只补缺」两种表述
  2) _completion_contract_gate 注入的 forced_instructions 含新约束 + 旧文案仍在
  3) verify_claim._failed_message / _stale_message 含新约束 + 旧文案仍在
  4) selftest_issue 三类（没跑/跑红/改后没重跑）的消息都含新约束
"""
from __future__ import annotations

import types

import pytest

import core.multi_agent_v2.agents.react_core as rc
import core.multi_agent_v2.agents.verify_claim as vc


HINT = vc.ONLY_MISSING_PARTS_HINT


def _ctx(**kw):
    base = dict(
        task_description="",
        tool_results=[],
        final_answer="",
        forced_instructions="",
        _is_subagent=False,
        disallowed_tools=[],
        user_id="u",
        _session_id="s",
        session_id="s",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


def _tool(name, args, success=True, output=""):
    return {
        "tool_call": {"name": name, "arguments": args},
        "success": success,
        "result": {"output": output},
    }


# ── 1) 共享常量 ──────────────────────────────────────────────────

def test_hint_constant_has_both_phrases():
    assert "不得从头重做" in HINT
    assert "只补缺" in HINT or "只补缺少" in HINT
    assert "重跑" in HINT and "工具" in HINT


# ── 2) 完成契约门 nudge ─────────────────────────────────────────

def test_completion_contract_nudge_only_missing(tmp_path):
    target = tmp_path / "nudge_guard" / "report.md"
    ctx = _ctx(task_description=f"请在 {target} 创建 Markdown 报告")

    should_continue, reason = rc._completion_contract_gate(ctx)

    assert should_continue is True
    assert reason == "completion_contract_unmet"
    injected = str(ctx.forced_instructions)
    assert HINT in injected, f"完成契约 nudge 缺硬约束: {injected!r}"
    # 旧文案不变
    assert "完成契约未满足" in injected
    assert "不要用总结文字代替实际产物" in injected


# ── 3) 验证门 failed / stale ────────────────────────────────────

def test_failed_message_includes_hint():
    msg = vc._failed_message({"command": "pytest tests/", "evidence": "2 failed"})
    assert HINT in msg, msg
    assert "不能声明完成" in msg      # 旧文案不变
    assert "update_goal(action='blocked')" in msg


def test_stale_message_includes_hint():
    msg = vc._stale_message({"command": "pytest", "evidence": "1 failed"})
    assert HINT in msg, msg
    assert "改完必须重跑验证器" in msg  # 旧文案不变


# ── 4) 交付物自测三类消息 ───────────────────────────────────────

_SELF_TEST_TASK = "请写一个 Python 脚本，包含 __main__ 自测并跑通"
_MAIN_GUARD = "if __name__ == '__main__':\n    assert 1 + 1 == 2\n    print('ok')\n"


def _selftest_ctx(tmp_path, extra=()):
    path = str(tmp_path / "guard_selftest.py")
    results = [_tool("write_file", {"path": path, "content": _MAIN_GUARD})]
    results.extend(extra)
    return _ctx(task_description=_SELF_TEST_TASK, tool_results=results), path


def test_selftest_not_run_message_includes_hint(tmp_path):
    ctx, _ = _selftest_ctx(tmp_path)
    issue = vc.selftest_issue(ctx)
    assert issue and issue["kind"] == "selftest_not_run"
    assert HINT in issue["message"], issue["message"]
    assert "没跑过它" in issue["message"]  # 旧文案不变


def test_selftest_failed_message_includes_hint(tmp_path):
    ctx, path = _selftest_ctx(tmp_path)
    ctx.tool_results.append(
        _tool("execute_shell", {"command": f"python3 {path}"},
              output="Traceback (most recent call last):\nAssertionError")
    )
    issue = vc.selftest_issue(ctx)
    assert issue and issue["kind"] == "selftest_failed"
    assert HINT in issue["message"], issue["message"]
    assert "不能声明完成" in issue["message"]


def test_selftest_stale_message_includes_hint(tmp_path):
    ctx, path = _selftest_ctx(tmp_path)
    ctx.tool_results.append(
        _tool("execute_shell", {"command": f"python3 {path}"}, output="ok")
    )
    # 通过之后又改文件 → 通过记录过期
    ctx.tool_results.append(
        _tool("edit_file", {"path": path, "old_string": "print('ok')",
                            "new_string": "print('ok2')"})
    )
    issue = vc.selftest_issue(ctx)
    assert issue and issue["kind"] == "selftest_stale"
    assert HINT in issue["message"], issue["message"]
    assert "改完必须重跑" in issue["message"]
