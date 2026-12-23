"""回归守卫：质检门不得把上一轮对话的任务当本轮验收目标。

来源：2026-12-07 真实会话 ece0b835 —— 连续两轮 Q&A，
round 1 问「怎么给自己添加提供商模型」，round 2 问「怎么给自己添加那个插件」。
`_task_description_with_prior` 把 `<之前的对话>`（含 round 1 任务）预置进
`ctx.task_description`，而质检门原封不动拿 `ctx.task_description` 做 QC 任务文本，
导致 round 2 的答案被按 round 1 的任务验收 → 误判 `答非所问 / FAIL`。

修法：`_quality_agent_gate`（react_core.py:4926）与 `_audit_answer_quality`
（react_core.py:9449）都对 `ctx.task_description` 先走 `strip_agent_scaffold()`，
只把 `<当前任务>` 里的内容作为本轮验收目标，上一轮任务不得泄漏。

守卫维度：
1. 有 `<当前任务>` 时，QC 任务文本 == 当前任务内容，且不含上一轮任务。
2. 无 `<当前任务>` 但有 `<之前的对话>` 时，上一轮块被剥离，不进入 QC 任务。
3. 质检门关闭时不发起任何 QC 调用。
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

PRIOR_TASK = "你是怎么给自己添加提供商模型的？"
CURRENT_TASK = "那我现在再问你一个问题，就是你是怎么给自己添加那个插件的？"
CURRENT_ANSWER = ("添加插件的步骤：① 在 ~/.xiaolei/plugins/ 下新建插件目录；"
                  "② 写 register(ctx) 与 tool/mcp/skill 面；③ 运行 boot_plugin_layer()。")

POLLUTED_WITH_CURRENT = (
    "<之前的对话>\n"
    f"你：{PRIOR_TASK}\n"
    "助手：……模型提供商档案注册、provider_registry……\n"
    "</之前的对话>\n\n"
    f"<当前任务>\n{CURRENT_TASK}\n</当前任务>\n\n"
    "（提示：请直接回答本轮问题。）"
)

POLLUTED_NO_CURRENT = (
    "<之前的对话>\n"
    f"你：{PRIOR_TASK}\n"
    "助手：……模型提供商档案注册、provider_registry……\n"
    "</之前的对话>\n\n"
    "请直接回答本轮问题。"
)


def _make_ctx(task_description, final_answer=CURRENT_ANSWER):
    return SimpleNamespace(
        _is_subagent=False,
        _verification_blocked=False,
        _quality_checked=False,
        final_answer=final_answer,
        plan_only_mode=False,
        _quality_agent_max_retries=2,
        _quality_agent_retries=0,
        task_description=task_description,
        _verification_evidence="",
        spec_snapshot="",
        _quality_feedback_history="",
        forced_instructions="",
        user_id="default_user",
        _session_id="s1",
    )


def _patch_qa_capture(_rc):
    """把 QualityAgent.check 换成捕获 task 参数并返回 PASS 的伪实现。"""
    captured = {}

    async def _capture_check(self, content="", task="", evidence="", spec="", history=""):
        captured["task"] = task
        captured["content"] = content
        return ""  # PASS

    return patch.object(_rc.QualityAgent, "check", _capture_check), captured


def test_qc_gate_uses_current_task_not_prior(monkeypatch):
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)

    import core.multi_agent_v2.agents.react_core as _rc

    patcher, captured = _patch_qa_capture(_rc)
    with patcher:
        ctx = _make_ctx(POLLUTED_WITH_CURRENT)
        retry, reason = _rc._quality_agent_gate(ctx)

    assert reason == "", f"期望 PASS，实际 {reason!r}"
    assert retry is False
    # QC 任务文本只能是本轮「添加插件」，必须等于 <当前任务> 内容
    assert captured["task"] == CURRENT_TASK, f"QC 任务文本被污染:\n{captured['task']!r}"
    assert PRIOR_TASK not in captured["task"], "上一轮任务泄漏进本轮验收目标"
    assert "提供商模型" not in captured["task"], "上一轮任务关键词泄漏进本轮验收目标"


def test_qc_gate_strips_prior_block_when_no_current_task(monkeypatch):
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    monkeypatch.delenv("XIAOLEI_TEST_MODE", raising=False)

    import core.multi_agent_v2.agents.react_core as _rc

    patcher, captured = _patch_qa_capture(_rc)
    with patcher:
        ctx = _make_ctx(POLLUTED_NO_CURRENT)
        _rc._quality_agent_gate(ctx)

    assert PRIOR_TASK not in str(captured.get("task", "")), \
        f"<之前的对话> 未被剥离:\n{captured.get('task')!r}"
    assert "提供商模型" not in str(captured.get("task", "")), \
        f"上一轮任务关键词未被剥离:\n{captured.get('task')!r}"


def test_qc_gate_off_issues_no_qa_call(monkeypatch):
    """开关关（测试模式默认关）→ 零质检调用，保持老行为立刻收尾。"""
    monkeypatch.delenv("XIAOLEI_QUALITY_GATE", raising=False)
    monkeypatch.setenv("XIAOLEI_TEST_MODE", "1")

    import core.multi_agent_v2.agents.react_core as _rc

    assert _rc._quality_gate_enabled() is False
    patcher, captured = _patch_qa_capture(_rc)
    with patcher:
        ctx = _make_ctx(POLLUTED_WITH_CURRENT)
        retry, reason = _rc._quality_agent_gate(ctx)

    assert (retry, reason) == (False, "")
    assert captured == {}, "开关关时不得发起质检 LLM 调用"
