# tests/regress/test_regress_read_guard_no_dir_or_search.py
"""回归: read-missing 守卫的两类误杀修正 (目录 / search_files)。

根因 (2026-10-09 归因):
  1) 4f422ad7951d: task 要求"读取 core/ cli/ 两个目录", 旧 _extract_expected_reads
     的 _path_tok 把目录 token 抓成期望文件 → "未读 2 个 (core, cli)" 误驳回。
     修: 已存在的目录不进期望清单 (spawn.py _extract_expected_reads 末尾 isdir 过滤)。
  2) 80c228b64b28: 子代理用 search_files 探索, 守卫只认 read_file 的 ground truth
     → "读取不完整 14 个" 误驳回。
     修: search_files 命中的文件基名也算"已读"证据 (spawn.py _missing_expected_reads)。

守卫目标 (hermetic: 纯函数, 无 LLM / 无网络):
  1) 已存在目录路径不进期望清单 (用 tmp_path 建目录做 hermetic 判定)
  2) 不存在的"文件"路径仍进期望清单 (不误放, 只过滤已存在的目录)
  3) search_files 命中的期望文件 → 不算 missing (真阴性放行)
  4) search_files 没命中的期望文件 → 仍算 missing (真阳性保留)
  5) 既有行为不回归: 没 search_files 时, 未读文件仍驳回
"""
import os
import tempfile

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod


def _mk_dir(tmp_path, name):
    p = tmp_path / name
    p.mkdir()
    return str(p)


def test_existing_dir_excluded_from_expected_reads(tmp_path):
    """1) 已存在的目录 token 不进期望清单。"""
    _d = _mk_dir(tmp_path, "core")
    task = f"请读取 {os.path.join(str(tmp_path), 'core')} 目录下的结构并分析"
    # 用 tmp_path 下的真实目录; 但 _extract_expected_reads 的 _path_tok 要求带扩展名
    # 所以构造一个"看起来像文件但其实指向目录"的 token: 把目录建成一个扩展名 token
    # 简化: 建一个目录叫 'notes.md' (合法路径, 但 isdir=True) → 应被过滤
    weird = tmp_path / "notes.md"
    weird.mkdir()  # 目录名带 .md 扩展名
    task2 = f"读取 {str(weird)} 的内容"
    r = spawn_mod._extract_expected_reads(task2)
    assert str(weird) not in r, f"已存在的目录 {weird} 不应进期望清单: {r}"


def test_nonexistent_file_still_in_expected_reads():
    """2) 不存在的文件路径仍进期望清单 (不误放)。"""
    r = spawn_mod._extract_expected_reads("请读取 /tmp/definitely_not_exist_xyz123.py")
    assert "/tmp/definitely_not_exist_xyz123.py" in r, f"不存在的文件应仍在期望清单: {r}"


def test_search_files_hit_counts_as_read():
    """3) search_files 命中期望文件 → 不算 missing。"""
    task = "请读取 spawn.py 的内容"
    tool_results = [
        {
            "success": True,
            "tool_call": {"name": "search_files", "arguments": {"pattern": "spawn"}},
            "result": "src/spawn.py\nother/spawn.py",
        },
    ]
    missing = spawn_mod._missing_expected_reads(task, tool_results)
    assert "spawn.py" not in missing, f"search_files 命中了 spawn.py, 不应算 missing: {missing}"


def test_search_files_miss_still_counts_as_missing():
    """4) search_files 没命中期望文件 → 仍算 missing。"""
    task = "请读取 context_budget.py 的内容"
    tool_results = [
        {
            "success": True,
            "tool_call": {"name": "search_files", "arguments": {"pattern": "other"}},
            "result": "src/unrelated.py\nlib/unrelated.py",
        },
    ]
    missing = spawn_mod._missing_expected_reads(task, tool_results)
    assert "context_budget.py" in missing, f"search_files 没命中 context_budget.py, 应算 missing: {missing}"


def test_no_search_files_behavior_unchanged():
    """5) 没 search_files 时, 未读文件仍驳回 (既有行为不回归)。"""
    task = "请读取 react_core.py 的内容"
    # 只有 execute_shell 的 cat 证据 (shell 读取证据通道)
    tool_results = [
        {
            "success": True,
            "tool_call": {"name": "execute_shell", "arguments": {"command": "cat react_core.py"}},
        },
    ]
    missing = spawn_mod._missing_expected_reads(task, tool_results)
    assert "react_core.py" not in missing, f"shell cat 证据应算已读: {missing}"

    tool_results_empty = []
    missing2 = spawn_mod._missing_expected_reads(task, tool_results_empty)
    assert "react_core.py" in missing2, f"无任何读取证据, 应算 missing: {missing2}"
