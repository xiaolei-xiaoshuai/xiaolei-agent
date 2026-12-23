"""回归: 「请在 <path> 创建/写入/生成 …」——写意图在路径**之后**也要纳入契约

## 现场（2026-11-03，/orchestrate 2 实跑 run 1793680849，notes_md 节点）

生成脚本给的节点任务：

    请在文件 ~/Desktop/postfix_orch4/postfix_orch4_notes.md 创建 Markdown 笔记，
    包含三节说明（不少于 50 行）…

节点 `status=done`，DAG 报 `success=True`，但 `~/Desktop/postfix_orch4/` 里**只有** .py，
笔记根本没写在那儿 —— 它被写到了仓库根目录 `postfix_orch4_notes.md`
（`write_file({'path': '<cwd>/postfix_orch4_notes.md'})`，把 `~/Desktop/postfix_orch4/`
整段丢了）。契约没能发现，是因为 `extract_expected_write_paths` 只认
「写意图 **+** 路径」这个顺序（写入 X / 创建 X），「在 X 创建」被整条漏掉 →
必需文件为空 → 完成门自动 no-op。

修法：新增「路径 + 近邻写意图」规则（意图必须在路径之后、且中间只允许
路径下/文件/处 这类连接词；`读取 a.md 并生成摘要` 这种输入文件不误判）。
"""
import os

from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_expected_write_paths,
)


def _wrote(path):
    return {
        "success": True,
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": "x = 1\n"}},
        "result": "written",
    }


# ── 提取口径 ────────────────────────────────────────────────

def test_intent_after_path_is_extracted():
    task = "请在文件 ~/Desktop/orch9/notes.md 创建 Markdown 笔记，包含三节说明。"
    assert extract_expected_write_paths(task) == [os.path.expanduser("~/Desktop/orch9/notes.md")]


def test_intent_after_path_with_connector_word():
    task = "请在 ~/Desktop/orch9/sort.py 路径下创建一个 Python 文件，实现排序算法。"
    assert extract_expected_write_paths(task) == [os.path.expanduser("~/Desktop/orch9/sort.py")]


def test_intent_before_path_still_works():
    """旧规则（写入 X / 创建 X）不许回归。"""
    task = "写入 ~/Desktop/orch9/a.md 记录结论。"
    assert extract_expected_write_paths(task) == [os.path.expanduser("~/Desktop/orch9/a.md")]


def test_input_path_is_not_a_deliverable():
    """`读取 a.md 并生成摘要` —— a.md 是输入，不是交付物。"""
    task = "读取 /tmp/orch9/in.md 并生成摘要，结论写到 ~/Desktop/orch9/out.md。"
    paths = extract_expected_write_paths(task)
    assert "/tmp/orch9/in.md" not in paths, paths
    assert os.path.expanduser("~/Desktop/orch9/out.md") in paths, paths


def test_past_tense_creation_is_not_a_requirement():
    task = "已创建 ~/Desktop/orch9/done.md（上一轮的事），本轮只做校对。"
    assert extract_expected_write_paths(task) == []


def test_optional_creation_is_not_a_requirement():
    task = "如需，可在 ~/Desktop/orch9/extra.md 写入备注。"
    assert extract_expected_write_paths(task) == []


# ── 端到端：写错地方 → 契约必须拦住 ──────────────────────────

def test_wrong_location_is_flagged():
    task = "请在文件 ~/Desktop/orch9/notes.md 创建 Markdown 笔记，包含三节说明。"
    # 现场形态：文件被写进仓库根目录（相对文件名），目标路径下什么都没有
    results = [_wrote("postfix_orch9_notes.md")]
    ev = evaluate_completion_contract(task, results)
    assert ev["ok"] is False
    assert any("notes.md" in p for p in ev["missing_files"]), ev
    assert "缺少必需文件" in ev["detail"]


def test_correct_location_passes():
    task = "请在文件 ~/Desktop/orch9/notes.md 创建 Markdown 笔记，包含三节说明。"
    results = [_wrote("~/Desktop/orch9/notes.md")]
    ev = evaluate_completion_contract(task, results)
    assert ev["ok"] is True, ev["detail"]


# ── 写错地方时必须指出「你写到了哪儿」（run 1793680849 现场形态）───────────

def test_wrong_location_reports_where_it_was_written():
    """只报「缺少必需文件」模型不知道文件其实写了 —— 要指出真实落点。"""
    task = (
        "请在文件 ~/Desktop/orch9/postfix_orch9_notes.md 创建 Markdown 笔记，"
        "包含三节说明。"
    )
    results = [_wrote("/Users/Admin/git/workspace/postfix_orch9_notes.md")]
    ev = evaluate_completion_contract(task, results)
    assert ev["ok"] is False
    assert ev["wrong_locations"], ev
    (req, actual), = ev["wrong_locations"].items()
    assert req.endswith("/Desktop/orch9/postfix_orch9_notes.md"), req
    assert actual.endswith("postfix_orch9_notes.md"), actual
    assert "位置写错了" in ev["detail"], ev["detail"]
    assert "写到了" in ev["detail"], ev["detail"]


def test_no_hint_when_required_file_simply_absent():
    """反面对照：压根没写同 basename 的文件 → 不该冒出「写到了」提示。"""
    task = "请在文件 ~/Desktop/orch9/notes.md 创建 Markdown 笔记，包含三节说明。"
    results = [_wrote("~/Desktop/orch9/other.md")]
    ev = evaluate_completion_contract(task, results)
    assert ev["wrong_locations"] == {}
    assert "位置写错了" not in ev["detail"]


def test_hint_not_triggered_when_both_paths_written():
    """写到两处（含正确路径）→ 契约本就通过，不该报错。"""
    task = "请在文件 ~/Desktop/orch9/notes.md 创建 Markdown 笔记，包含三节说明。"
    results = [
        _wrote("/tmp/scratch/postfix_orch9_notes.md"),
        _wrote("~/Desktop/orch9/notes.md"),
    ]
    ev = evaluate_completion_contract(task, results)
    assert ev["ok"] is True, ev["detail"]
    assert ev["wrong_locations"] == {}

