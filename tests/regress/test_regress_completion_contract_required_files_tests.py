"""回归: “必需文件 + 测试命令”必须纳入完成门禁 (2026-10-23).

## 现场 (真实评测 feature-first)

任务要求写 `IMPLEMENTATION.md` 并运行 pytest。模型改完代码、公开/隐藏测试
都过，却直接 `success=True`：IMPLEMENTATION.md 不存在，pytest 也没有显式跑过。
“测试过”只是主代理/子代理自己跑了几条手工命令。

修法:
  · `completion_contract.extract_expected_write_paths` 只认任务里明确的
    “写/创建/生成/输出到 <path>”，可选语句（可尝试/建议）不算；
  · `extract_required_test_commands` 只认明确的测试命令或“运行/执行/跑测试”，
    `可尝试 pytest --collect-only` 这类可选探查不算；
  · `_completion_contract_gate` 在收尾前拦截，给模型最多两次补齐机会；
  · 收尾处再次评估，补不齐 → `completion_contract_unmet` + success=False。

守卫: 纯函数 + 门禁函数，直接断言提取/评估/拦截行为。
"""
from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_expected_write_paths,
    extract_required_test_commands,
)
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.react_core import _completion_contract_gate, _result_success

_FEATURE_TASK = (
    "请按当前项目的 ISSUE.md 实现 ISSUE-42。要求：1）先读 README.md、ISSUE.md、"
    "taskboard/ 和 tests/；2）修改 taskboard/models.py、store.py、cli.py，保持旧测试通过；"
    "3）写 IMPLEMENTATION.md 记录实现；4）运行 `python -m pytest -q` 验证。"
)


def _run(command, output="1 passed", success=True):
    return {
        "success": success,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": output,
    }


# ── 提取: 只认明确要求 ───────────────────────────────────────

def test_extracts_required_file_and_test_command():
    assert extract_expected_write_paths(_FEATURE_TASK) == ["IMPLEMENTATION.md"]
    assert extract_required_test_commands(_FEATURE_TASK) == ["python -m pytest -q"]


def test_optional_probe_is_not_a_required_test():
    task = (
        "分析项目并返回报告。测试数量（可尝试运行 pytest --collect-only 或直接数 "
        "test_ 函数）。不要写文件。"
    )
    assert extract_expected_write_paths(task) == []
    assert extract_required_test_commands(task) == []


def test_optional_write_is_not_a_required_file():
    task = "可选写 /tmp/optional.md；可尝试运行 pytest。"
    assert extract_expected_write_paths(task) == []
    assert extract_required_test_commands(task) == []


def test_read_only_task_mentions_files_without_write_intent():
    task = "先读 README.md、tests/test_store.py，再分析 taskboard/store.py 的数据流。"
    assert extract_expected_write_paths(task) == []


# ── 评估: 文件 / 测试命令 / 测试结果 ─────────────────────────

def test_missing_file_and_missing_test_are_both_reported(tmp_path):
    p = tmp_path / "IMPLEMENTATION.md"
    task = f"写 {p} 并运行 `pytest tests/test_demo.py` 验证。"
    verdict = evaluate_completion_contract(task, [], can_write=True)

    assert verdict["ok"] is False
    assert str(p) in verdict["missing_files"]
    assert verdict["missing_tests"] == ["pytest tests/test_demo.py"]
    assert "缺少必需文件" in verdict["detail"]
    assert "尚未运行" in verdict["detail"]


def test_contract_passes_when_file_exists_and_tests_pass(tmp_path):
    p = tmp_path / "IMPLEMENTATION.md"
    p.write_text("done", encoding="utf-8")
    task = f"写 {p} 并运行 `pytest tests/test_demo.py` 验证。"
    verdict = evaluate_completion_contract(
        task, [_run("pytest tests/test_demo.py", "1 passed")], can_write=True
    )

    assert verdict["ok"] is True
    assert verdict["missing_files"] == []
    assert verdict["missing_tests"] == []


def test_failed_test_does_not_satisfy_contract(tmp_path):
    p = tmp_path / "IMPLEMENTATION.md"
    p.write_text("done", encoding="utf-8")
    task = f"写 {p} 并运行 `pytest tests/test_demo.py` 验证。"
    verdict = evaluate_completion_contract(
        task,
        [_run("pytest tests/test_demo.py", "1 failed, 2 passed", success=True)],
        can_write=True,
    )

    assert verdict["ok"] is False
    assert verdict["failed_tests"] == ["pytest tests/test_demo.py"]


def test_collect_only_does_not_count_as_running_tests(tmp_path):
    p = tmp_path / "IMPLEMENTATION.md"
    p.write_text("done", encoding="utf-8")
    task = f"写 {p} 并运行 `pytest tests/test_demo.py` 验证。"
    verdict = evaluate_completion_contract(
        task,
        [_run("pytest tests/test_demo.py --collect-only", "2 tests collected")],
        can_write=True,
    )

    assert verdict["ok"] is False
    assert verdict["failed_tests"] == ["pytest tests/test_demo.py"]


# ── 门禁: 拦截 → 补齐指令；如实失败 ─────────────────────────

def test_gate_blocks_and_asks_for_missing_artifact(tmp_path):
    p = tmp_path / "IMPLEMENTATION.md"
    ctx = RunContext(f"写 {p} 并运行 `pytest -q` 验证。")
    ctx.final_answer = "已完成"
    ctx._agent_declared_complete = True

    should_continue, reason = _completion_contract_gate(ctx)

    assert should_continue is True
    assert reason == "completion_contract_unmet"
    assert ctx.final_answer == ""
    assert str(p) in (ctx.forced_instructions or "")
    assert "pytest" in (ctx.forced_instructions or "")


def test_gate_releases_when_contract_is_satisfied(tmp_path):
    p = tmp_path / "IMPLEMENTATION.md"
    p.write_text("done", encoding="utf-8")
    ctx = RunContext(f"写 {p} 并运行 `pytest -q` 验证。")
    ctx.final_answer = "已完成"
    ctx._agent_declared_complete = True
    ctx.tool_results = [_run("pytest -q", "3 passed")]

    should_continue, reason = _completion_contract_gate(ctx)

    assert should_continue is False
    assert reason == ""


def test_contract_unmet_exit_reason_is_failure():
    assert _result_success("已完成", "completion_contract_unmet") is False
    assert _result_success("已完成", "completed_with_answer") is True
