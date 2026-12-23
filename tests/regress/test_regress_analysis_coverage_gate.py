"""回归: 分析型任务的"章节覆盖率"完成门 — 3/11 章报告不再假完成。

2026-10-22 dive 真机 (`9c67867c`):
  · 用户要"分析 /Volumes/.../dive-into-llms 的 11 章"。
  · 最终交付物 `/Users/Admin/Desktop/dive-into-llms_analysis.md` 只有 3 章正文:
    目录表格列了 11 章, "各章核心内容"只写到第 3 章, 第 4–11 章被"难度分层"
    一句话带过。
  · 旧完成门只校验"有文件/有引用", 没有"章节覆盖率"概念 → 3/11 被当成
    deliverable_complete; 主代理以为任务完成, 用户拿到的是残报告。

修法 (`react_core._analysis_coverage_status` / `_coverage_gate_block`):
  · 任务明确要求 N 章 → 报告里至少 80% 的章节要有实质正文 (≥60 非空白字符);
  · 第一次不足: 拒收 + forced_instructions 要求补读/补齐 (exit_reason=
    analysis_coverage_incomplete, `-c` 可续);
  · 第二次仍不足: 诚实降级 — 答案里追加"⚠️ 覆盖提示", exit_reason=
    completed_with_coverage_warning, 不假装完整;
  · 显式写"只分析第1-3章/未分析"的报告不拦 (诚实范围 ≠ 标题冒充覆盖)。
"""
import os
from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _analysis_coverage_status,
    _deliverable_verified_after_write,
    _expected_chapter_count,
    _has_unfilled_sections,
    _is_coverage_task,
    _postcondition_gate,
)

TASK_11 = "分析 /Volumes/应用及项目扩展/dive-into-llms 的 11 章"
TASK_6 = "分析 chapter1-6 的 6 个 notebook"


def _report(bodies: int, headings: int = 11) -> str:
    """生成 headings 个章节标题, 其中前 bodies 个有实质正文。"""
    parts = ["# 《动手学大模型》项目分析报告"]
    for n in range(1, headings + 1):
        parts.append(f"## 第{n}章 主题{n}")
        if n <= bodies:
            parts.append("- **知识点**：" + "这是实质正文。" * 20)
    return "\n".join(parts)


def _ctx(answer: str, task: str = TASK_11):
    ns = SimpleNamespace()
    ns.task_description = task
    ns.final_answer = answer
    ns._agent_complete_reason = ""
    ns._pending_reply = ""
    ns.tool_results = []
    ns.plan = []
    ns.react_depth = 0
    ns._agent_declared_complete = True
    ns._deliverable_verified = False
    ns.task_progress = None
    ns.exit_reason = ""
    ns.forced_instructions = ""
    ns.interrupted = False
    ns.warnings = []
    return ns


# ── 纯函数: 解析与判定 ───────────────────────────────────────────────────

def test_expected_chapter_count_parses_range_and_count():
    assert _expected_chapter_count(TASK_11) == 11
    assert _expected_chapter_count(TASK_6) == 6
    assert _expected_chapter_count("分析 chapter7-11") == 5
    assert _expected_chapter_count("逐章解读这 11 个章节") == 11
    assert _expected_chapter_count("写个贪吃蛇") == 0


def test_coverage_task_detection():
    assert _is_coverage_task(TASK_11) is True
    assert _is_coverage_task(TASK_6) is True
    assert _is_coverage_task("逐章分析这个项目") is True
    assert _is_coverage_task("写个贪吃蛇游戏") is False
    assert _is_coverage_task("分析这个函数") is False


def test_three_of_eleven_is_rejected():
    ok, detail = _analysis_coverage_status(_report(3, 11), TASK_11)
    assert ok is False
    assert "3/11" in detail
    assert "第 4" in detail, f"缺口要点名从第4章开始: {detail!r}"
    assert "补读" in detail and "未分析" in detail


def test_full_eleven_passes():
    assert _analysis_coverage_status(_report(11, 11), TASK_11) == (True, "")


def test_six_chapter_subtask_passes():
    """子代理只负责 chapter1-6, 6/6 就是完整 — 不能被主任务的 11 章误伤。"""
    assert _analysis_coverage_status(_report(6, 6), TASK_6) == (True, "")


def test_honest_scope_is_not_blocked():
    """显式声明'只分析第1-3章'是诚实范围, 不拦。"""
    text = _report(3, 3) + "\n\n本报告只分析第1-3章，第4-11章未分析。"
    assert _analysis_coverage_status(text, TASK_11) == (True, "")


def test_non_coverage_task_ignored():
    assert _analysis_coverage_status(_report(3, 11), "写个贪吃蛇") == (True, "")


# ── 完成门接线: 第一次拒收, 第二次诚实降级 ──────────────────────────────

def test_gate_rejects_first_then_honest_warning():
    ctx = _ctx(_report(3, 11))

    blocked, reason = _postcondition_gate(ctx)
    assert blocked is True, "3/11 报告必须被拒收"
    assert reason == "analysis_coverage_incomplete"
    assert ctx.exit_reason == "analysis_coverage_incomplete"
    assert "3/11" in ctx.forced_instructions
    assert "补读" in ctx.forced_instructions

    # 模型没补 → 第二次不再无限循环, 诚实降级, 答案带覆盖提示
    blocked2, reason2 = _postcondition_gate(ctx)
    assert blocked2 is False
    assert reason2 == "coverage_warning"
    assert ctx.exit_reason == "completed_with_coverage_warning"
    assert "⚠️ 覆盖提示" in ctx.final_answer
    assert "3/11" in ctx.final_answer
    assert ctx.warnings


def test_gate_reads_written_report_file(tmp_path):
    """主代理最终答案只有一句'分析完成', 但落盘报告是 3/11 → 按文件拒收。"""
    report = tmp_path / "dive-into-llms_analysis.md"
    report.write_text(_report(3, 11), encoding="utf-8")

    ctx = _ctx("分析完成，报告已写入桌面。")
    ctx.tool_results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": str(report)}},
        "success": True,
        "result": str(report),
    }]

    blocked, reason = _postcondition_gate(ctx)
    assert blocked is True
    assert reason == "analysis_coverage_incomplete"


def test_gate_allows_complete_written_report(tmp_path):
    report = tmp_path / "dive-into-llms_analysis.md"
    report.write_text(_report(11, 11), encoding="utf-8")

    ctx = _ctx("分析完成，报告已写入桌面。")
    ctx.tool_results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": str(report)}},
        "success": True,
        "result": str(report),
    }]

    blocked, reason = _postcondition_gate(ctx)
    assert reason != "analysis_coverage_incomplete", (
        f"完整 11/11 报告不应被覆盖率门拦: {reason!r}"
    )


def test_gate_reads_report_mentioned_in_execute_shell(tmp_path):
    """主代理把写文件委托给子代理, 自己只用 execute_shell 插入总览。

    2026-10-22 复跑真机: 报告已是 11/11, 但 `_latest_report_text` 只认
    write_file/edit_file → 误判 0/11, 反复"诚实降级"。execute_shell 命令里
    的绝对路径也必须作为候选。
    """
    report = tmp_path / "dive-into-llms_analysis.md"
    report.write_text(_report(11, 11), encoding="utf-8")

    ctx = _ctx("分析完成。")
    ctx.tool_results = [{
        "tool_call": {
            "name": "execute_shell",
            "arguments": {
                "command": f"python3 - <<'EOF'\npath = '{report}'\nEOF",
            },
        },
        "success": True,
        "result": "INSERTED at top",
    }]

    blocked, reason = _postcondition_gate(ctx)
    assert reason != "analysis_coverage_incomplete", (
        f"execute_shell 写入的 11/11 报告被误判: {reason!r}"
    )


def test_gate_still_rejects_three_of_eleven_via_execute_shell(tmp_path):
    report = tmp_path / "dive-into-llms_analysis.md"
    report.write_text(_report(3, 11), encoding="utf-8")

    ctx = _ctx("分析完成。")
    ctx.tool_results = [{
        "tool_call": {
            "name": "execute_shell",
            "arguments": {"command": f"cat {report}"},
        },
        "success": True,
        "result": "ok",
    }]

    blocked, reason = _postcondition_gate(ctx)
    assert blocked is True
    assert reason == "analysis_coverage_incomplete"


def test_gate_reads_report_from_read_file_result(tmp_path):
    """主代理 read_file 验证交付物后声明完成 → 覆盖判定应读这份文件。"""
    report = tmp_path / "dive-into-llms_analysis.md"
    report.write_text(_report(11, 11), encoding="utf-8")

    ctx = _ctx("分析完成。")
    ctx.tool_results = [{
        "tool_call": {"name": "read_file", "arguments": {"path": str(report)}},
        "success": True,
        "result": f"📄 已读 {report}",
    }]

    blocked, reason = _postcondition_gate(ctx)
    assert reason != "analysis_coverage_incomplete", (
        f"read_file 读到的 11/11 报告被误判: {reason!r}"
    )


SKELETON_11 = """# 《动手学大模型》全 11 章分析

| 章 | 主题 |
|---|---|
| 1 | 微调 |
| 2 | 提示 |
| 3 | 知识编辑 |
| 4 | 数学推理 |
| 5 | 水印 |
| 6 | 越狱 |
| 7 | 隐写 |
| 8 | 多模态 |
| 9 | GUI |
| 10 | 智能体安全 |
| 11 | RLHF |

<!-- SECTION: 第1-3章 摘要 -->
<!-- SECTION: 第4-7章 摘要 -->
<!-- SECTION: 第8-11章 摘要 -->
<!-- SECTION: 综合结论 -->
"""


def test_skeleton_with_section_placeholders_is_not_verified():
    """1.4KB 骨架 + SECTION 占位不得被 write_file 验证当成交付物。

    2026-10-22 第二次复跑: qa_passed=True → `_deliverable_verified=True` +
    强制终止指令, 覆盖率门还没救就退出了, 留下一个"11 章全部正文"的骨架。
    """
    assert _has_unfilled_sections(SKELETON_11) is True
    assert _deliverable_verified_after_write(SKELETON_11, True) is False

    filled = SKELETON_11
    for _ph in ("第1-3章 摘要", "第4-7章 摘要", "第8-11章 摘要", "综合结论"):
        filled = filled.replace(
            f"<!-- SECTION: {_ph} -->", "已填充正文。" * 6
        )
    # 保留 SECTION 注释锚点但已有正文 → 不算未填充
    assert _has_unfilled_sections(filled) is False
    assert _deliverable_verified_after_write(filled, True) is True


def test_skeleton_report_is_rejected_by_coverage_gate():
    """只剩占位符的骨架报告必须被覆盖率门拒收, 不能当 11/11。"""
    ctx = _ctx(SKELETON_11)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked is True
    assert reason == "analysis_coverage_incomplete"
    assert "0/11" in ctx.forced_instructions


def test_gate_prefers_newest_report_over_source_readme(tmp_path):
    """shell 命令里同时出现源码 README 与报告路径时, 取 mtime 最新的报告。"""
    source = tmp_path / "chapter1" / "README.md"
    source.parent.mkdir()
    source.write_text(_report(0, 11), encoding="utf-8")
    report = tmp_path / "dive-into-llms_analysis.md"
    report.write_text(_report(11, 11), encoding="utf-8")
    os.utime(source, (1_600_000_000, 1_600_000_000))
    os.utime(report, (1_700_000_000, 1_700_000_000))

    ctx = _ctx("分析完成。")
    ctx.tool_results = [{
        "tool_call": {
            "name": "execute_shell",
            "arguments": {"command": f"wc -l {source} {report}"},
        },
        "success": True,
        "result": "ok",
    }]

    blocked, reason = _postcondition_gate(ctx)
    assert reason != "analysis_coverage_incomplete", (
        f"应取最新报告而不是旧源码 README: {reason!r}"
    )
