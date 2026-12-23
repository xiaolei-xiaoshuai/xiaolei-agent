"""回归: 交付物已落盘、只是"无进展停住"收尾的节点，不许判死并连坐下游。

## 现场（2026-10-28 逐 pattern 真机，⑩ run 1793195749）

脚本是合法 `$dag`（design_arch → engine/blocks/renderer → index），实际只跑了 1 个节点：

    1793195749_打砖块小游戏开发.json | success: True | elapsed: 343.1
      failed design_arch | idle_round_limit 📄 design_arch_design.md
      （其余节点全 skipped —— $dag 见依赖 failed 就跳过）
    编排完成但无结果: 无输出 · 1 个 agent: 0 完成 / 1 失败（失败: design_arch）

`design_arch` 的 prompt 明写"用 write_file 写入 /tmp/pat10/design_arch_design.md"，
文件**真的写出来了**（快照 error 里都带着路径），但收尾是 `idle_round_limit`
（无进展停住）→ success=False → `$dag` 把整条下游判 skipped。

语义上：写入行为本身就是完成声明（与 react_core 的正向完成信号门同口径），
空转只是多余的轮次，不该否定已落盘的交付物。

## 修法

`_deliverables_saved(prompt, since)`：从 prompt 提取产物路径，返回"本次执行后
已存在且非空"的那些；`_execute_agent` 在 **failover 之前**检查 ——
若 `exit_reason ∈ {idle_round_limit, no_progress_8_rounds, round_limit}` 且
有交付物落盘 → 改判 `deliverable_complete`（success=True），并打 WARNING。
missing_deliverable / llm_error / crashed 等不救（那是真没做完/真崩了）。
"""
import os
import time

from core.multi_agent_v2.orchestration.orchestrator import (
    _ARTIFACT_PATH_RE,
    _DELIVERABLE_SAVED_REASONS,
    _deliverables_saved,
)


def test_extracts_and_confirms_fresh_file(tmp_path):
    f = tmp_path / "design_arch_design.md"
    f.write_text("# 设计\n内容", encoding="utf-8")
    prompt = f"设计架构，用 write_file 写入 {f}（不要写代码）"
    since = time.time() - 60
    assert _deliverables_saved(prompt, since) == [str(f)]


def test_ignores_missing_and_empty(tmp_path):
    empty = tmp_path / "empty.md"
    empty.write_text("", encoding="utf-8")
    prompt = f"写入 {empty} 和 {tmp_path}/nope.md"
    assert _deliverables_saved(prompt, time.time() - 60) == []


def test_ignores_stale_file_from_previous_run(tmp_path):
    f = tmp_path / "old.md"
    f.write_text("上一轮留下的", encoding="utf-8")
    old = time.time() - 3600
    os.utime(f, (old, old))
    prompt = f"写入 {f}"
    assert _deliverables_saved(prompt, time.time()) == [], "上一轮的残留文件不能当本轮交付物"


def test_relative_paths_not_matched(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "a.md").write_text("x", encoding="utf-8")
    assert _deliverables_saved("写入 a.md", time.time() - 60) == [], "只认绝对路径，避免误判"


def test_only_no_progress_reasons_are_rescued():
    assert "idle_round_limit" in _DELIVERABLE_SAVED_REASONS
    assert "no_progress_8_rounds" in _DELIVERABLE_SAVED_REASONS
    for bad in ("missing_deliverable", "llm_error", "crashed", "agent_declared_blocked"):
        assert bad not in _DELIVERABLE_SAVED_REASONS, f"{bad} 是真空转/真失败，不许救"


def test_hook_runs_before_failover():
    """源码级: 改判必须发生在 failover 之前，否则已经写完的节点会被整条重派。"""
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[2]
        / "core" / "multi_agent_v2" / "orchestration" / "orchestrator.py"
    ).read_text(encoding="utf-8")
    _rescue = src.index("_deliverables_saved(effective_prompt")
    _failover = src.index("ar = await _failover_retry(ar)")
    assert _rescue < _failover, "改判写在 failover 之后 → 白烧一倍额度"
