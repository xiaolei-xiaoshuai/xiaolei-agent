"""回归: 读取完整性守卫不许把"LLM 目录展开"当成硬性清单 (mini5 误判)。

## 现场 (2026-10-22, deerflow gateway 分析)

task: "只分析 /Volumes/.../backend/app/gateway 这一个目录 → 列出该目录下 py 文件并逐个读"

1. 正则通道 (`_extract_expected_reads`) 抓不到任何文件: task 里没有 `.py` 文件名 token。
2. LLM 增强通道 (`_llm_extract_expected_files`) 把目录**递归展开**成 24 个路径
   (含 `auth/`、`routers/` 子目录里的文件)。
3. 子代理读了 12 个顶层文件 (顶层确实只有 12 个 .py), 交付物 Markdown 已经写盘,
   收尾守卫仍按 24 个期望算"未读 12 个" → `success=False` / `state=error`。
4. 主代理拿到的是"任务失败", 只能自己重做一遍 (而预算已经烧在子代理上)。

## 修法

| # | 规则 | 位置 |
|---|---|---|
| ① | LLM 通道展开出来、task 文本**没点名**的路径降为"建议", 不进硬性清单 | `spawn._partition_llm_reads` + `_task_names_path` |
| ② | 硬性清单覆盖 ≥80% (且清单 ≥5) 时只告警放行, 不否定已落盘交付物 | `spawn._read_coverage_verdict` |
| ③ | 缺失判定统一走 read_file + shell + search_files 三种证据 | `spawn._missing_reads_from` |
| ④ | LLM 提取 prompt 明确要求"别展开目录" | `spawn._LLM_EXTRACT_PROMPT` |

护栏仍有牙齿: 16 份报告只读 1 份 (覆盖 6%) 照旧驳回。
"""
import os

from core.multi_agent_v2.agents.subagent import spawn
from core.multi_agent_v2.agents.subagent.spawn import (
    _missing_expected_reads,
    _missing_reads_from,
    _partition_llm_reads,
    _read_coverage_verdict,
    _task_names_path,
    _extract_expected_reads,
)


# ── ① task 点名判定 ────────────────────────────────────────────────


def test_dir_expansion_paths_are_not_named():
    """目录展开出来的文件, task 文本里一个 basename 都没有 → 不算点名。"""
    task = "只分析 /x/deerflow/backend/app/gateway 这一个目录, 列出该目录下 py 文件并分析"
    assert _task_names_path(task, "/x/gateway/auth_middleware.py") is False
    assert _task_names_path(task, "/x/gateway/routers/runs.py") is False


def test_explicitly_named_file_is_named():
    task = "读取 AGENTS.md 和 spawn.py, 然后总结"
    assert _task_names_path(task, "/repo/AGENTS.md") is True
    assert _task_names_path(task, "/repo/core/spawn.py") is True


def test_directory_token_is_not_a_named_file():
    assert _task_names_path("分析 gateway 目录", "/x/deerflow/gateway") is False


def test_partition_puts_expansion_in_advisory():
    task = "分析 /x/gateway 目录下 py 文件"
    llm_reads = ["/x/gateway/app.py", "/x/gateway/deps.py", "/x/gateway/auth/jwt.py"]
    hard, advisory = _partition_llm_reads(task, llm_reads, [])
    assert hard == []
    assert set(advisory) == set(llm_reads)


def test_partition_keeps_named_and_regex_hits_hard():
    task = "先读 app.py 再分析它所在目录"
    llm_reads = ["/repo/app.py", "/repo/other.py"]
    hard, advisory = _partition_llm_reads(task, llm_reads, [])
    assert hard == ["/repo/app.py"], "task 点名的文件必须是硬性"
    assert advisory == ["/repo/other.py"]


def test_partition_keeps_regex_hits_hard():
    """正则通道已抓到的路径, 即使 task 没再点名, 也要保持硬性。"""
    task = "按清单读取全部配置与代码文件并总结"
    llm_reads = ["/repo/cfg.yaml", "/repo/app.py"]
    hard, advisory = _partition_llm_reads(task, llm_reads, ["/repo/cfg.yaml"])
    assert hard == ["/repo/cfg.yaml"]
    assert advisory == ["/repo/app.py"]


# ── ② 覆盖率判定 ──────────────────────────────────────────────────


def test_full_coverage_ok():
    assert _read_coverage_verdict(24, 0) == "ok"


def test_dir_expansion_case_now_warns_not_fails():
    """mini5 复算: 24 个期望 / 未读 12 → 覆盖 50% → 仍 fail (真漏一半)。

    修正后这 24 个根本不会进硬性清单; 但若真按 24 算, 50% 也不该被 80% 线放过。
    """
    assert _read_coverage_verdict(24, 12) == "fail"


def test_small_gap_passes_with_warn():
    assert _read_coverage_verdict(10, 1) == "warn"
    assert _read_coverage_verdict(10, 2) == "warn"   # 80%


def test_large_gap_still_fails():
    assert _read_coverage_verdict(10, 3) == "fail"


def test_short_list_is_strict():
    """2~4 个文件的清单不设容忍: 漏一个就是真漏。"""
    assert _read_coverage_verdict(4, 1) == "fail"
    assert _read_coverage_verdict(2, 1) == "fail"


def test_original_16_reports_accident_still_rejected():
    """2026-09-17 事故: 16 份报告只读 1 份 (未读 15) 必须驳回。"""
    assert _read_coverage_verdict(16, 15) == "fail"


# ── ③ 统一证据源 (read_file + shell + search_files) ────────────────


def test_missing_reads_from_counts_shell_evidence():
    expected = ["AGENTS.md", "BENCHMARK.md"]
    tool_results = [
        {"success": True, "tool_call": {"name": "execute_shell",
                                        "arguments": {"command": "cd /x && head -40 BENCHMARK.md"}}},
    ]
    assert _missing_reads_from(expected, tool_results) == ["AGENTS.md"]


def test_missing_reads_from_counts_search_hits():
    expected = ["spawn.py"]
    tool_results = [
        {"success": True, "tool_call": {"name": "search_files", "arguments": {"pattern": "*.py"}},
         "result": "/repo/core/multi_agent_v2/agents/subagent/spawn.py\n/repo/x.py"},
    ]
    assert _missing_reads_from(expected, tool_results) == []


def test_missing_expected_reads_behaviour_unchanged():
    """旧入口 (正则单通道) 语义不回归。"""
    task = "读取 AGENTS.md BENCHMARK.md 并总结"
    results = [{"success": True,
                "tool_call": {"name": "read_file", "arguments": {"path": "AGENTS.md"}}}]
    assert _missing_expected_reads(task, results) == ["BENCHMARK.md"]
    assert _extract_expected_reads(task)


# ── ④ 接线守卫: 守卫真的用上了新规则 ──────────────────────────────


def test_spawn_wires_partition_and_verdict():
    src = open(os.path.join(os.path.dirname(spawn.__file__), "spawn.py"),
               encoding="utf-8").read()
    assert "_partition_llm_reads(" in src, "LLM 读清单必须过点名判定"
    assert "_read_coverage_verdict(" in src, "缺失必须走覆盖率判定"
    assert "_missing_reads_from(" in src, "缺失判定必须用统一证据源"
    # 旧写法 (把 _llm_r2 全量并入硬性清单) 不许复活
    assert "_llm_r2" in src
    assert "_expected_reads + _llm_r2" not in src, \
        "LLM 目录展开不得整份并入硬性清单 (mini5 误判根因)"


def test_llm_extract_prompt_forbids_dir_expansion():
    assert "不要逐个展开" in spawn._LLM_EXTRACT_PROMPT


# ── ⑤ 交付物路径不许被当成"必读文件" ─────────────────────────────


def test_deliverable_target_not_counted_as_required_read():
    """「把分析写成 /tmp/out.md」的 out.md 是**产出**, 不是必读文件。

    mini5 同族误判: 写入动词白名单只有 写入/写到/保存为/存为/输出到/输出至/保存到,
    "写成" 不在里面 → 同一句里的 "分析" 命中读关键词 → 交付物路径进了期望读清单
    → 子代理永远"未读 1 个"被判失败, 哪怕报告已经落盘。
    """
    for text in (
        "分析完把结论写成 /tmp/out.md",
        "把分析结果保存成 /tmp/out.md",
        "分析完输出成 /tmp/out.md",
        "分析后汇总为 /tmp/out.md",
        "分析清楚后写进 /tmp/out.md",
    ):
        paths = _extract_expected_reads(text)
        assert "/tmp/out.md" not in paths, f"交付物路径被当成必读: {text} -> {paths}"


def test_real_deliverable_task_needs_no_reads():
    """真实 mini5 任务文本: 正则通道不该产出任何"必读文件"。"""
    task = (
        "任务：只分析 /x/deerflow/backend/app/gateway 这一个目录。\n"
        "步骤：\n"
        "1. 列出该目录下的文件，找出其中所有 .py 文件。\n"
        "2. 逐个读取这些 py 文件的内容。\n"
        "3. 对每个模块整理出：模块职责、关键函数/类、调用关系。\n"
        "4. 将以上分析整理成一份 Markdown, 用 write_file 写到 /tmp/gateway_analysis5.md。\n"
    )
    assert _extract_expected_reads(task) == []
