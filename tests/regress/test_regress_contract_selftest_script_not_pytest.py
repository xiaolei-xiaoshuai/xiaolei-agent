"""回归: 任务点名「运行 python xxx.py」自测时，契约不许退化成「必须跑 pytest」

## 现场（2026-11-03，/orchestrate 2 实跑 run 1793667199）

`sort_py` 节点任务原文：

    请在目录 ~/Desktop/postfix_orch2 下创建文件 postfix_orch2_sort.py。
    - 包含 __main__ 自测入口，运行 python postfix_orch2_sort.py 时自动执行测试
    ...

节点老老实实写了脚本、跑了 `python3 /Users/Admin/Desktop/postfix_orch2/postfix_orch2_sort.py`
（输出「全部 9 组自测用例通过 ✅」，退出码 0），随后 `update_goal(complete)`。
结果 `completion_contract` 判 **「尚未运行任务要求的测试: pytest」** → 节点 status=failed、
整条 DAG success=False。

根因：`extract_required_test_commands` 的 `_TEST_RUNNER` 只认 pytest/unittest/npm test
这类**测试框架**命令；`python3 xxx.py` 匹配不上，于是落到通用兜底正则
`(?:运行|执行|跑|run)[^。\n]{0,6}(?:测试|tests?)` —— 句中「运行 python ... 时自动执行测试」
的「执行测试」命中，硬塞一个任务根本没要求的 `pytest`。两个门口径打架：
自测门（verify_claim.selftest_issue）认「跑过脚本」，契约门认「跑过 pytest」。

修法：
- 新增自测脚本命令提取（`_extract_selftest_script_commands`）：句子里有
  运行/执行/跑/run + `python3 xxx.py`（或反引号里同样的写法），且附近 60 字内有
  自测/自检/self-test/测试 语义 → 提取成必需命令（如 `postfix_orch2_sort.py`）；
- 提取到具体脚本时不落通用 `pytest`（`if not cmds` 已保证）；
- `_test_family` 新增 `py-script` 家族，`_command_matches_required` 按 basename 比对
  （任务写 `~/Desktop/x/a.py`、实际跑 `/Users/Admin/Desktop/x/a.py` 要认同一份）；
- 无自测语义的 `运行 python app.py 启动服务` 仍不提取（不误伤普通脚本任务）。
"""
import os

import pytest

from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_required_test_commands,
)

# 现场原文（run 1793667199 的 sort_py 节点任务，节选要求段）
_LIVE_TASK = (
    "请在目录 ~/Desktop/postfix_orch2 下创建文件 postfix_orch2_sort.py。\n"
    "要求：\n"
    "- 实现至少两种排序算法（如快速排序、归并排序）\n"
    "- 包含 __main__ 自测入口，运行 python postfix_orch2_sort.py 时自动执行测试\n"
    "- 总行数不少于 80 行\n"
    "- 代码注释清晰，函数有 docstring\n"
    "- 自测部分包含边界用例（空列表、单元素、已排序、逆序等）\n"
    "完成后请确认文件已写入 ~/Desktop/postfix_orch2/postfix_orch2_sort.py。"
)


def _run(command, output="全部 9 组自测用例通过 ✅", success=True):
    return {
        "success": success,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": output,
    }


def _wrote(path):
    return {
        "success": True,
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "result": "written",
    }


# ── 提取口径 ────────────────────────────────────────────────

def test_live_task_extracts_script_not_pytest():
    """现场原文：必须提取自测脚本，不许退化成 pytest。"""
    cmds = extract_required_test_commands(_LIVE_TASK)
    assert cmds, "自测脚本命令没被提取（会退化成 pytest）"
    assert not any("pytest" in c.lower() for c in cmds), cmds
    assert any("postfix_orch2_sort.py" in c for c in cmds), cmds


def test_backticked_script_command_is_extracted():
    task = "实现 parse.py，自测请运行 `python3 parse.py` 确认全部用例通过。"
    cmds = extract_required_test_commands(task)
    assert any("parse.py" in c for c in cmds), cmds
    assert not any("pytest" in c.lower() for c in cmds), cmds


def test_plain_service_script_is_not_a_test():
    """`运行 python app.py 启动服务` 没有测试语义 → 不提取（不误伤）。"""
    task = "把服务跑起来：运行 python app.py 启动服务，端口 8000。"
    assert extract_required_test_commands(task) == []


def test_generic_fallback_pytest_still_works():
    """任务只说「运行测试」没给具体命令 → 仍落通用 pytest（旧行为保持）。"""
    assert extract_required_test_commands("改完代码后运行测试，确认没有回归。") == ["pytest"]


def test_optional_selftest_script_is_not_required():
    task = "写 util.py。如需自测，可尝试运行 python3 util.py。"
    assert extract_required_test_commands(task) == []


def test_explicit_pytest_is_kept_alongside_script():
    task = "写 a.py（含 __main__ 自测，运行 python3 a.py 验证），最后跑 pytest -q。"
    cmds = extract_required_test_commands(task)
    assert any("a.py" in c for c in cmds), cmds
    assert any("pytest" in c.lower() for c in cmds), cmds


# ── 评估口径：跑过 / 没跑 / 跑红 ─────────────────────────────

def test_running_the_script_satisfies_contract():
    task = "创建 ~/Desktop/probe2/sort2.py（含 __main__ 自测，运行 python3 sort2.py 验证）。"
    results = [
        _wrote("~/Desktop/probe2/sort2.py"),
        _run("python3 /Users/Admin/Desktop/probe2/sort2.py", "全部 9 组自测用例通过 ✅"),
    ]
    ev = evaluate_completion_contract(task, results)
    assert ev["missing_tests"] == [], ev["detail"]
    assert ev["failed_tests"] == [], ev["detail"]
    assert ev["ok"] is True, ev["detail"]


def test_not_running_the_script_is_flagged():
    task = "创建 ~/Desktop/probe2/sort2.py（含 __main__ 自测，运行 python3 sort2.py 验证）。"
    results = [_run("ls -la ~/Desktop/probe2", "sort2.py")]
    ev = evaluate_completion_contract(task, results)
    assert ev["missing_tests"], ev["detail"]
    assert "pytest" not in ev["detail"].lower(), ev["detail"]
    assert ev["ok"] is False


def test_failing_selftest_is_flagged():
    task = "创建 ~/Desktop/probe2/sort2.py（含 __main__ 自测，运行 python3 sort2.py 验证）。"
    results = [_run(
        "python3 /Users/Admin/Desktop/probe2/sort2.py",
        "Traceback (most recent call last):\nAssertionError: 关键路径不匹配",
    )]
    ev = evaluate_completion_contract(task, results)
    assert ev["failed_tests"], ev["detail"]
    assert ev["ok"] is False


def test_path_spelling_differs_but_same_basename_matches():
    """任务写相对名、实际跑绝对路径 → 认同一份脚本。"""
    task = "写 ~/Desktop/probe2/sort3.py，含 __main__ 自测，运行 python sort3.py 验证。"
    results = [
        _wrote("~/Desktop/probe2/sort3.py"),
        _run("cd ~/Desktop/probe2 && python3 ./sort3.py", "OK: 8/8 cases passed"),
    ]
    ev = evaluate_completion_contract(task, results)
    assert ev["missing_tests"] == [], ev["detail"]
    assert ev["ok"] is True, ev["detail"]
