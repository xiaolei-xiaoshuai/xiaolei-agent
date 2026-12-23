"""回归: 主代理汇总子代理结论前，必须独立抽查可验证事实 (2026-10-23).

## 现场 (真实评测 reports/subagent-compare.md)

主代理把两个子代理的结论直接拼成报告，报告里写：

    analysis-lab 测试 3/3 全绿

实际是 `1 failed, 2 passed`；还把子代理失败归因于 `execute_shell for 循环`，
日志里实际是 `read_file`。结论未经核实就被当成事实汇总。

修法:
  · `_subagent_verification_status` 只看“分析/对比/审计/调研/报告”类主任务；
    找到有实质正文的 task/orchestrate 结果后，要求其**之后**至少有 N 次独立
    read_file / execute_shell / execute_python（两个子代理默认要 2 次）；
  · `_subagent_verification_gate` 最多两次注入“先抽查再汇总”，仍不补 →
    `subagent_verification_missing`，success=False；
  · 子代理自身不触发（只由主代理做汇总核验）。

守卫: 纯函数 + 门禁函数，不依赖真实 LLM。
"""
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.react_core import (
    _result_success,
    _subagent_verification_gate,
    _subagent_verification_status,
)

_TASK = "请必须使用 task 工具并行派两个子代理，分别分析两个项目的架构与测试现状，最后汇总对比。"


def _subagent_result(text="子代理结论：测试 3/3 全绿；风险在 cache.py:42。"):
    return {
        "success": True,
        "tool_call": {"name": "task", "arguments": {"subagent_type": "analyze"}},
        "result": text + (" 事实描述" * 80),
    }


def _read(path="/repo/app/cache.py"):
    return {
        "success": True,
        "tool_call": {"name": "read_file", "arguments": {"path": path}},
        "result": "source code",
    }


def _shell(command="pytest -q"):
    return {
        "success": True,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": "3 passed",
    }


def test_two_subagent_conclusions_without_verification_are_blocked():
    ctx = RunContext(_TASK)
    ctx.tool_results = [_subagent_result(), _subagent_result()]

    needed, detail, done, need = _subagent_verification_status(ctx)

    assert needed is True
    assert done == 0
    assert need == 2
    assert "独立事实抽查" in detail


def test_one_read_and_one_test_after_subagents_is_enough():
    ctx = RunContext(_TASK)
    ctx.tool_results = [
        _subagent_result(),
        _subagent_result(),
        _read("/repo/app/cache.py"),
        _shell("pytest -q"),
    ]

    needed, _, done, need = _subagent_verification_status(ctx)
    assert needed is False
    assert done == 2


def test_only_one_action_is_not_enough_for_two_subagents():
    ctx = RunContext(_TASK)
    ctx.tool_results = [_subagent_result(), _subagent_result(), _read()]

    needed, _, done, need = _subagent_verification_status(ctx)
    assert needed is True
    assert done == 1
    assert need == 2


def test_verification_before_subagent_result_does_not_count():
    ctx = RunContext(_TASK)
    ctx.tool_results = [_read("/repo/app/old.py"), _subagent_result()]

    needed, _, done, _ = _subagent_verification_status(ctx)
    assert needed is True
    assert done == 0


def test_non_analysis_task_does_not_require_subagent_verification():
    ctx = RunContext("实现 ISSUE-42，修改 taskboard/models.py 并运行测试。")
    ctx.tool_results = [_subagent_result()]
    needed, _, _, _ = _subagent_verification_status(ctx)
    assert needed is False


def test_subagent_itself_does_not_trigger_verification_gate():
    ctx = RunContext(_TASK)
    ctx._is_subagent = True
    ctx.tool_results = [_subagent_result()]
    needed, _, _, _ = _subagent_verification_status(ctx)
    assert needed is False


def test_gate_nudges_twice_then_reports_failure():
    ctx = RunContext(_TASK)
    ctx.tool_results = [_subagent_result(), _subagent_result()]
    ctx.final_answer = "对比报告：测试 3/3 全绿"
    ctx._agent_declared_complete = True

    first, reason1 = _subagent_verification_gate(ctx)
    assert first is True
    assert reason1 == "subagent_verification_required"
    assert ctx.final_answer == ""
    assert "read_file" in (ctx.forced_instructions or "")

    second, reason2 = _subagent_verification_gate(ctx)
    assert second is True
    assert reason2 == "subagent_verification_required"

    third, reason3 = _subagent_verification_gate(ctx)
    assert third is False
    assert reason3 == "subagent_verification_missing"
    assert ctx.exit_reason == "subagent_verification_missing"
    assert ctx.interrupted is True


def test_subagent_verification_missing_is_failure():
    assert _result_success("报告", "subagent_verification_missing") is False
    assert _result_success("报告", "completed_with_answer") is True


def test_data_gathering_task_does_not_require_code_verification():
    """派子代理抓数据、主代理汇总成报告，不是“代码结论核验”，不能误拦。"""
    ctx = RunContext(
        "综合调研——派子代理并行抓百度热搜/GitHub 趋势/百度 AI 新闻，"
        "最后汇总成 research_report.md 并引用各线具体条目。"
    )
    ctx.tool_results = [_subagent_result()]
    needed, _, _, _ = _subagent_verification_status(ctx)
    assert needed is False


def test_code_file_path_target_triggers_even_without_project_keyword():
    ctx = RunContext("分析 /repo/app/cache.py 的并发写入问题，并汇总子代理结论。")
    ctx.tool_results = [_subagent_result()]
    needed, _, _, _ = _subagent_verification_status(ctx)
    assert needed is True
