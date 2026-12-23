"""回归守卫: 完成门要认 `execute_shell`/`execute_python` 的真实写盘行为。

来源: 2026-11-12 坑 A (terminal-bench 03 bank-trans-filter 现场)。模型在沙盒里
用 `execute_shell` + python heredoc 把 `output.json` 写盘, 批改 1 passed (答案
正确), 但完成门判 `missing_deliverable`。根因:

  · task_progress 给 execute_shell/execute_python 写行为记的 `file_written`
    能力 **path 为空** —— `_has_real_deliverable` 路径 1 只看 `c.metadata.path`,
    空路径直接跳过;
  · `_required_task_file_paths` 走 `extract_expected_write_paths`, 而 03 的文件名
    只在题目.md 里、任务文本提不到 → 磁盘兜底也无路径可查。

修法: 完成门新增第 4 条 —— 扫本轮成功的 execute_shell/execute_python 命令,
抽重定向目标与 python 写模式路径, 走「非临时根 + 非空 + 本轮改过」判定。

红线 (防假完成):
  · 文件必须真实存在且本轮改过才放行, 任意 shell 成功 ≠ 交付;
  · 裸 basename 不兜底(避免把"随口提到的文件名"当交付);
  · 临时根下的写目标仍不算。
"""

import os
import shutil
import tempfile
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.completion_contract import (
    extract_expected_write_paths,
)
from core.multi_agent_v2.agents.react_core import _has_real_deliverable
from core.multi_agent_v2.agents.task_progress import Capability


@pytest.fixture()
def plain_dir():
    """非临时根目录 (pytest 的 tmp_path 在 /var/folders 下, 会被判 scratch)。"""
    d = tempfile.mkdtemp(prefix="_gate_shell_write_", dir=os.getcwd())
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _ctx(task_text: str, *, tool_results=None, task_progress=None, anchor="", task_description=""):
    """最小 RunContext 桩。"""
    return SimpleNamespace(
        task_progress=task_progress,
        _verified_deliverable_paths=[],
        task_description=task_description or task_text,
        _goal_anchor=anchor,
        tool_results=tool_results or [],
    )


def _shell_result(command: str, *, success: bool = True) -> dict:
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": "",
    }


def test_shell_python_open_write_counts_as_deliverable(plain_dir):
    """坑 A 主场景: execute_shell + python `open(p,'w')` 写真实文件 → 判有交付。"""
    target = os.path.join(plain_dir, "output.json")
    with open(target, "w", encoding="utf-8") as f:
        f.write('{"ok": true}\n')
    cmd = f"python3 -c \"import json; open('{target}', 'w').write('x')\""
    ctx = _ctx("把答案写到题目指定的工作区路径", tool_results=[_shell_result(cmd)])
    assert _has_real_deliverable(ctx) is True, (
        "execute_shell + python open('w') 写盘被判零交付 → 重现 missing_deliverable"
    )


def test_shell_json_dump_write_counts_as_deliverable(plain_dir):
    """json.dump 伴随 open(p,'w') → 同样判有交付 (03 真实写法)。"""
    target = os.path.join(plain_dir, "output.json")
    with open(target, "w", encoding="utf-8") as f:
        f.write('{"a": 1}\n')
    cmd = (
        f"python3 << 'EOF'\nimport json\n"
        f"json.dump({{'a':1}}, open('{target}', 'w'))\nEOF"
    )
    ctx = _ctx("把答案输出为 json", tool_results=[_shell_result(cmd)])
    assert _has_real_deliverable(ctx) is True


def test_write_file_explicit_still_counts(plain_dir):
    """对照: write_file 显式调用 → 路径 1 照常判有交付 (回归不破坏旧语义)。"""
    target = os.path.join(plain_dir, "report.md")
    tp = SimpleNamespace(
        completed_capabilities=[Capability(kind="file_written", metadata={"path": target})]
    )
    ctx = _ctx("写报告", task_progress=tp)
    assert _has_real_deliverable(ctx) is True


def test_shell_write_to_temp_still_missing(plain_dir):
    """红线: 写到临时根 (如 /tmp) 的写目标 → 仍判缺 (防 scratch 当交付)。"""
    fd, target = tempfile.mkstemp(prefix="_scratch_deliverable_", suffix=".json")
    os.close(fd)
    try:
        with open(target, "w", encoding="utf-8") as f:
            f.write("{}")
        # 命令里写的是 /tmp 下的临时目标
        cmd = f"python3 -c \"open('{target}', 'w').write('x')\""
        ctx = _ctx("把答案写盘", tool_results=[_shell_result(cmd)])
        assert _has_real_deliverable(ctx) is False, "临时根写目标被当交付物"
    finally:
        try:
            os.remove(target)
        except OSError:
            pass


def test_shell_bare_basename_not_accepted(plain_dir):
    """红线: 裸 basename (`> output.json`, 无目录) 不兜底 → 仍判缺。"""
    # 注意: 不创建该文件, 且命令里目标无 `/`、无 `~` → _add 直接丢弃
    cmd = "echo hi > output.json"
    ctx = _ctx("生成结果", tool_results=[_shell_result(cmd)])
    assert _has_real_deliverable(ctx) is False, "裸 basename 被当成交付路径"


def test_shell_write_relative_with_dir_accepted(plain_dir):
    """相对路径带目录分隔 (`./output.json`) 算真实路径, 文件存在 → 判有交付。"""
    target = os.path.join(plain_dir, "out.json")
    with open(target, "w", encoding="utf-8") as f:
        f.write("{}")
    rel = os.path.relpath(target, os.getcwd())
    if not rel.startswith("."):
        rel = "./" + rel
    cmd = f"echo x > {rel}"
    ctx = _ctx("生成结果", tool_results=[_shell_result(cmd)])
    assert _has_real_deliverable(ctx) is True


def test_shell_failed_write_does_not_count(plain_dir):
    """失败的 execute_shell 写目标不计入 (失败 ≠ 达成)。"""
    target = os.path.join(plain_dir, "out.json")
    with open(target, "w", encoding="utf-8") as f:
        f.write("{}")
    cmd = f"python3 -c \"open('{target}', 'w').write('x')\""
    ctx = _ctx("生成结果", tool_results=[_shell_result(cmd, success=False)])
    assert _has_real_deliverable(ctx) is False


def test_problem_md_source_not_extracted_as_deliverable():
    """题目.md 是输入/说明文件, 不能被当成"要写出的交付物"路径。

    真实 03 场景: 任务只说"写到题目.md 指定的工作区路径", 真正文件名在
    题目.md 内容里(任务文本提不到)。提取器不该把 题目.md 本身当成交付路径。
    """
    assert extract_expected_write_paths("把答案写到题目.md 指定的工作区路径") == []
    assert extract_expected_write_paths("写入 题目.md 中给定的输出文件") == []


def test_problem_md_with_explicit_path_extracted():
    """题目.md 旁出现的完整产物路径要能被提取器拿到 (非 basename 兜底)。"""
    target = "/abs/workarea/output.json"
    paths = extract_expected_write_paths(
        f"把答案写到 {target}（题目.md 指定的工作区路径）"
    )
    assert paths == [target], f"题目.md 上下文里的完整路径没被提取: {paths}"
    # 只提 basename 的不应被当成可写绝对路径兜进去
    bare = extract_expected_write_paths("把答案写到题目.md 指定的 output.json")
    assert all(p.startswith("~") or "/" in p for p in bare), (
        f"出现裸 basename 兜底: {bare}"
    )
