"""回归: 契约/验证门弹窗挂「任务进度核对」数据块 (2026-12-20 oil-pipe 现场).

## 现场

契约门收尾兜底弹窗只问「继续补齐契约 / 就此收手」, 不列「哪些做完了 / 哪些
没做 / 下一步干嘛」—— 用户原话「他没说我哪些完成了，也没说哪些没完成，
他就说一个任务完没完成，我哪知道他完成到哪了？」

## 修法 (core 零 UI 红线不变: 只挂数据, CLI 渲染)

  · completion_contract.contract_progress_block(verdict, tool_results) →
    {written, tools_ok, tools_fail, open_items, next_step} 纯数据;
  · react_core 两处契约弹窗点 (循环内门 3 次催改用尽 / 收尾兜底) 挂
    ctx.clarification_progress, 经 run_react 结果 dict + WorkAgent metadata
    透传到 CLI;
  · CLI 侧 _progress_lines_from_meta 渲染 4 行块, select_option(progress_lines=)
    按 TUI / curses / 编号兜底三条路径分流渲染。

## 守卫
  · 数据块语义 (written 去重截 5 / 成功失败计数 / open_items 三类 / next_step);
  · 两处弹窗点确实挂数据块 (gate 用尽分支 / finalize 带 verdict 与不带 verdict);
  · 透传接线 (run_react 结果 dict + WorkAgent metadata + CLI 渲染助手) 源码
    结构守卫, 防任一处掉线。
"""
import re

import core.multi_agent_v2.agents.completion_contract as cc
from core.multi_agent_v2.agents.completion_contract import contract_progress_block
from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.agents.react_core import (
    _completion_contract_gate,
    _finalize_contract_issue,
)


def _wr(path, ok=True):
    return {
        "success": ok,
        "tool_call": {"name": "write_file", "arguments": {"path": path}},
        "result": "ok",
    }


def _sh(cmd, ok=True):
    return {
        "success": ok,
        "tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
        "result": "ok",
    }


# ── 数据块语义 ─────────────────────────────────────────────────────────

def test_block_counts_and_open_items():
    verdict = {
        "missing_files": ["a/b.md"],
        "missing_tests": ["pytest -q"],
        "failed_tests": ["make test"],
    }
    results = [
        _wr("/x/a/b.md"),
        _wr("/x/a/b.md"),          # 同文件重复写 → 去重
        _wr("/x/c.py"),
        _wr("/x/d.txt"),
        _wr("/x/e.js"),
        _wr("/x/f.json"),
        _sh("pytest -q", ok=False),
    ]
    b = contract_progress_block(verdict, results)
    assert b["tools_ok"] == 6
    assert b["tools_fail"] == 1
    assert b["written"] == ["b.md", "c.py", "d.txt", "e.js", "f.json"]
    assert "缺少必需文件: a/b.md" in b["open_items"]
    assert "尚未运行: pytest -q" in b["open_items"]
    assert "测试未通过: make test" in b["open_items"]
    assert b["next_step"].startswith("补齐上述缺项")


def test_block_ok_verdict_empty_open():
    b = contract_progress_block({"ok": True, "missing_files": []}, [_sh("ls")])
    assert b["open_items"] == []
    assert b["next_step"] == "契约已满足，可直接收尾"


def test_block_none_verdict_no_crash():
    b = contract_progress_block(None, [])
    assert b["open_items"] == []
    assert b["tools_ok"] == 0


# ── 弹窗挂接点 ──────────────────────────────────────────────────────────

def test_gate_exhausted_popup_mounts_progress(tmp_path):
    p = tmp_path / "deliver.md"
    ctx = RunContext(f"写 {p} 并运行 `pytest -q` 验证。")
    ctx.final_answer = "已完成"
    ctx._agent_declared_complete = True
    ctx._completion_contract_nudges = 3      # 3 次催改用尽 → 弹窗分支
    ctx.tool_results = [_wr(str(tmp_path / "other.py"))]

    should_continue, reason = _completion_contract_gate(ctx)

    assert should_continue is False
    assert reason == "completion_contract_unmet"
    prog = getattr(ctx, "clarification_progress", None)
    assert prog is not None, "弹窗必须挂进度核对块"
    assert str(p) in "；".join(prog["open_items"])
    assert prog["written"] == ["other.py"]


def test_finalize_with_verdict_mounts_progress(tmp_path):
    p = tmp_path / "deliver.md"
    verdict = {
        "ok": False,
        "missing_files": [str(p)],
        "missing_tests": ["pytest -q"],
        "failed_tests": [],
        "detail": f"缺少必需文件: {p}",
    }
    ctx = RunContext("写文件并验证")
    ctx.final_answer = "已完成"
    ctx.tool_results = [_wr(str(tmp_path / "a.md")), _wr(str(tmp_path / "b.md"))]

    _finalize_contract_issue(ctx, verdict["detail"], verdict)

    assert ctx.exit_reason == "completion_contract_unmet"
    assert ctx.clarification_options, "弹窗选项必须在"
    prog = getattr(ctx, "clarification_progress", None)
    assert prog is not None
    assert f"缺少必需文件: {p}" in prog["open_items"]
    assert prog["written"] == ["a.md", "b.md"]


def test_finalize_without_verdict_falls_back_to_detail():
    ctx = RunContext("写文件")
    ctx.final_answer = "已完成"
    ctx.tool_results = []

    _finalize_contract_issue(ctx, "缺少必需文件: x/y.md")

    prog = getattr(ctx, "clarification_progress", None)
    assert prog is not None, "旧调用点 (不带 verdict) 也必须挂进度块"
    assert prog["open_items"] == ["缺少必需文件: x/y.md"]


# ── 透传接线源码守卫 (防任一处掉线) ────────────────────────────────────

def test_react_result_dict_carries_progress():
    src = _read_source("core/multi_agent_v2/agents/react_core.py")
    m = re.search(
        r'"clarification_progress":\s*getattr\(ctx,\s*"clarification_progress",\s*None\)',
        src,
    )
    assert m, "run_react 结果 dict 必须透传 clarification_progress"


def test_work_agent_metadata_carries_progress():
    src = _read_source("core/multi_agent_v2/agents/base/work_agent.py")
    assert re.search(
        r'"clarification_progress":\s*result\.get\("clarification_progress"\)',
        src,
    ), "WorkAgent metadata 必须透传 clarification_progress"


def test_cli_renders_progress_lines():
    src = _read_source("cli/handlers/chat_handler.py")
    assert re.search(
        r"progress_lines=_progress_lines_from_meta\(meta\)", src
    ), "select_option 调用点必须传 progress_lines"
    popups = _read_source("cli/popups.py")
    assert "progress_lines" in popups, "select_option 必须支持 progress_lines 参数"
    assert "_progress_text" in popups


def _read_source(rel: str) -> str:
    from pathlib import Path
    # tests/regress/<file>.py → parents[0]=regress, [1]=tests, [2]=仓库根
    return (Path(__file__).resolve().parents[2] / rel).read_text(encoding="utf-8")
