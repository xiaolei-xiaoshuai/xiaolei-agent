"""回归守卫: write_todos 硬证据校验 (2026-12-20 §七 漏洞 1)。

根因: agent 把 todo 标 completed 但没写任何交付物，系统却沉默，导致"完成"
声称无产出支撑。

修法: 对每条 completed 且暗示产出（写/创建/运行/测试…）的 todo，粗匹配本轮
tool_results 里的成功 write_file/edit_file/execute_* 记录；无相关证据时 write_todos
直接返回 err（硬拦），禁止 agent 声称完成，逼其先落盘再标 completed。
纯研究/阅读类 todo（不含产出动词）不强制产出证据。

守卫 (6 例):
  1. 标 completed 且有对应 write_file 成功 → 通过，无拦截
  2. 标 completed 且无相关证据 → write_todos 返回 err，被硬拦
  3. 硬拦发生在步骤同步之前，步骤不被标 done
  4. 证据可来自 edit_file 成功（不只 write_file）→ 通过
  5. 证据关联按文件名关键词匹配（命中文件名关键词即视为有证据）→ 通过
  6. 路径不含任何 todo 关键词 → 硬拦
"""

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402


def _ctx(tool_results=None, plan=None):
    return SimpleNamespace(
        plan=plan or [],
        _agent_claims_complete=False,
        _goal_progress_note="",
        tool_results=tool_results or [],
    )


def _write_ok(path):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }


def _edit_ok(path):
    return {
        "tool_call": {"name": "edit_file", "arguments": {"path": path}},
        "success": True,
        "result": {"content": [{"text": "ok"}]},
    }


# ── 测试 1: 标 completed 且有对应 write_file 成功 → 无软提示 ──


def test_completed_with_matching_write_file_no_hint():
    """todo 内含 config.yaml，且本轮有写 config.yaml 的成功 write_file → 回执里
    不应出现"未检测到产出"软提示。"""
    ctx = _ctx(tool_results=[_write_ok("/Users/Admin/Desktop/config.yaml")])
    result = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "写 config.yaml 配置文件", "status": "completed"}]},
            ctx,
        )
    )
    text = result["data"]
    assert "未检测到产出" not in text, f"有证据时不应出软提示: {text}"
    assert "☑ 写 config.yaml 配置文件" in text, text


# ── 测试 2: 标 completed 且无相关证据 → write_todos 返回 err，被硬拦 ──


def test_completed_without_evidence_hard_blocked():
    """todo 标 completed 但本轮没有任何写/运行记录 → write_todos 直接返回 err，
    禁止 agent 声称完成。"""
    ctx = _ctx(tool_results=[])
    result = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "写 config.yaml 配置文件", "status": "completed"}]},
            ctx,
        )
    )
    assert result["ok"] is False, f"应硬拦: {result}"
    assert "禁止声称完成" in result["error"], result["error"]
    assert "没有本轮写/运行记录" in result["error"], result["error"]


# ── 测试 3: 硬拦发生在步骤同步之前，步骤不被标 done ──


def test_hard_block_does_not_mark_steps_done():
    """硬拦发生在步骤同步之前：步骤不应被标 done，write_todos 返回 err。"""
    steps = [SimpleNamespace(index=1, description="写 config.yaml", status="pending")]
    ctx = _ctx(tool_results=[], plan=steps)
    result = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "写 config.yaml", "status": "completed"}]},
            ctx,
        )
    )
    assert result["ok"] is False, f"应硬拦: {result}"
    assert steps[0].status == "pending", f"硬拦前不应把步骤标 done: {steps[0].status}"
    assert "禁止声称完成" in result["error"], result["error"]


# ── 测试 4: 证据可来自 edit_file 成功 → 无软提示 ──


def test_edit_file_evidence_counts():
    """证据不只 write_file：edit_file 成功且路径含 todo 文件名关键词 → 无软提示。"""
    ctx = _ctx(tool_results=[_edit_ok("/Users/Admin/Desktop/postfix_orch2_sort.py")])
    result = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "写 postfix_orch2_sort.py 解法", "status": "completed"}]},
            ctx,
        )
    )
    text = result["data"]
    assert "未检测到产出" not in text, f"edit_file 证据也应被认可: {text}"


# ── 测试 5: 证据关联按文件名关键词匹配 ──


def test_evidence_matches_by_filename_keyword():
    """证据匹配按文件名关键词：写路径里含 todo 内容的文件名片段即命中。"""
    # 路径里含 "sort.py"，todo 也含 "sort.py" → 命中，无提示
    ctx = _ctx(tool_results=[_write_ok("/Users/Admin/Desktop/sort_py/sort_py_code.py")])
    result = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "生成 sort_py_code.py", "status": "completed"}]},
            ctx,
        )
    )
    assert "未检测到产出" not in result["data"], result["data"]

    # 路径里不含任何 todo 关键词 → 无匹配证据，硬拦
    ctx2 = _ctx(tool_results=[_write_ok("/Users/Admin/Desktop/unrelated.txt")])
    result2 = asyncio.run(
        tr._handle_write_todos(
            {"todos": [{"content": "生成 sort_py_code.py", "status": "completed"}]},
            ctx2,
        )
    )
    assert result2["ok"] is False, f"应硬拦: {result2}"
    assert "禁止声称完成" in result2["error"], result2["error"]
    assert "没有本轮写/运行记录" in result2["error"], result2["error"]
