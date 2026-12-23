"""回归守卫：完成契约认 shell 重定向写 + 双发提取的裸名探盘兜底（F3b 内层）。

活体现场（loop 0e08bb2b，报告 Hermes执行记录/2026-11-22-loop与add能力边界实测.md）：
任务「在 /tmp/goal_add_demo 创建 demo.txt」，agent 用 `execute_shell`
`echo "FIRST" > demo.txt` 真写盘（6 字节），但完成契约的写证据面
`_written_paths` 只收 write_file/edit_file 的 path 参数 → 双发提取
（`extract_expected_write_paths` 同出裸名 `demo.txt` + 拼接
`/tmp/goal_add_demo/demo.txt`）里裸名那条判缺 → `update_goal(complete)`
被驳回 → 内层 3 连败 → 外层 F6 task_stuck 误杀。

本守卫钉住两层（全 hermetic，tmp_path + 构造 tool_results）：
1. `_written_paths` 认 execute_shell **成功**条目的重定向写目标
   （`>`/`>>`/`tee [-a]`；`2>/dev/null` 等 fd 重定向与 /dev 设备过滤；
   失败命令不是证据不进）；
2. `_required_file_present` 裸名兜底：与同任务共提取的显式路径（sibling）
   同 basename 且该显式路径真在盘上 → 裸名条目不单独卡门（显式条目仍走
   严格判定，「写到别处」照旧判缺，既有守卫不破）。
"""

from pathlib import Path

import os

from core.multi_agent_v2.agents import completion_contract as cc


def _shell_entry(command: str, success: bool = True) -> dict:
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": success,
        "result": {"ok": success, "data": "[沙盒] ✅ 执行成功(退出码 0)" if success else "[沙盒] ❌ 失败"},
    }


# ── 1. _written_paths 认 shell 重定向写 ─────────────────────────────────

def test_shell_redirect_targets_count_as_written(tmp_path):
    p = tmp_path / "demo.txt"
    results = [_shell_entry(f'echo "FIRST" > {p}')]
    assert cc._written_paths(results) == [str(p)]


def test_shell_append_and_tee_targets_count(tmp_path):
    results = [_shell_entry(f"echo a >> {tmp_path}/log.txt && echo b > {tmp_path}/out.md")]
    assert cc._written_paths(results) == [f"{tmp_path}/log.txt", f"{tmp_path}/out.md"]
    results = [_shell_entry(f"cat /dev/null | tee -a {tmp_path}/b.log")]
    assert cc._written_paths(results) == [f"{tmp_path}/b.log"]


def test_stderr_devnull_and_failed_shell_not_written(tmp_path):
    # 2>/dev/null 不是文件写；失败命令没写成功，不算证据
    assert cc._written_paths([_shell_entry("ls 2>/dev/null", False)]) == []
    got = cc._written_paths([_shell_entry(f"ls 2>/dev/null > {tmp_path}/a.txt")])
    assert got == [f"{tmp_path}/a.txt"]


def test_write_file_entries_unchanged(tmp_path):
    results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": str(tmp_path / "w.md")}},
        "success": True,
        "result": {"ok": True, "data": "✅ 已写入文件"},
    }]
    assert cc._written_paths(results) == [str(tmp_path / "w.md")]


# ── 2. 裸名 sibling 探盘兜底 ─────────────────────────────────────────────

def test_bare_name_covered_by_sibling_explicit_path_on_disk(tmp_path):
    p = tmp_path / "demo.txt"
    p.write_text("FIRST", encoding="utf-8")
    task = f"在 {tmp_path} 创建 demo.txt，第一行写 FIRST"
    required = cc.extract_expected_write_paths(task)
    # 双发提取：裸名 + 拼接路径都在必需列表里
    assert "demo.txt" in required and str(p) in required
    missing = [
        q for q in required
        if not cc._required_file_present(
            q, [], cc._dirs_mentioned_in(task),
            required_siblings=[r for r in required if r != q],
        )
    ]
    assert missing == []


def test_bare_name_without_sibling_on_disk_still_missing(tmp_path):
    # 盘上一个文件都没有 → sibling 兜底救不了，照旧判缺
    task = f"在 {tmp_path} 创建 demo.txt"
    required = cc.extract_expected_write_paths(task)
    missing = [
        q for q in required
        if not cc._required_file_present(
            q, [], cc._dirs_mentioned_in(task),
            required_siblings=[r for r in required if r != q],
        )
    ]
    assert missing == required or "demo.txt" in missing


def test_explicit_path_written_elsewhere_still_strict(tmp_path):
    # 严格性红线（既有 test_regress_tilde_path_rewritten... 同口径）：
    # 显式路径的判定不依赖 sibling —— 写到别处时 sibling 救不了它，
    # 只有真写到该路径才放行
    explicit = f"{tmp_path}/x.md"
    siblings = ["x.md"]
    assert cc._required_file_present(explicit, [], [], required_siblings=siblings) is False
    (tmp_path / "x.md").write_text("x", encoding="utf-8")
    assert cc._required_file_present(explicit, [], [], required_siblings=siblings) is True


# ── 3. 端到端：shell 重定向写 → 契约放行 ────────────────────────────────

def test_evaluate_contract_shell_redirect_delivers(tmp_path):
    p = tmp_path / "demo.txt"
    task = f"在 {tmp_path} 创建 demo.txt，第一行写 FIRST"
    results = [_shell_entry(f'mkdir -p {tmp_path} && echo "FIRST" > {p}')]
    p.write_text("FIRST", encoding="utf-8")  # 真盘状态（模拟命令执行后）
    verdict = cc.evaluate_completion_contract(task, results)
    assert verdict["missing_files"] == []
    assert verdict["ok"] is True


def test_evaluate_contract_nothing_written_still_missing(tmp_path):
    task = f"在 {tmp_path} 创建 demo.txt，第一行写 FIRST"
    verdict = cc.evaluate_completion_contract(task, [])
    assert "demo.txt" in verdict["missing_files"] or f"{tmp_path}/demo.txt" in verdict["missing_files"]


# ── 5. _normalize_written_path：还原 <cwd>/~/Desktop/… 路径幻觉 ─────────

def _fake_expanduser_to_tmp(monkeypatch, tmp_path):
    """让 os.path.expanduser 把 `~` 映射到 tmp_path，使测试不依赖真实家目录。"""

    def fake_expanduser(p):
        if isinstance(p, str) and p.startswith("~"):
            return str(tmp_path / p[1:].lstrip("/"))
        return p

    monkeypatch.setattr(os.path, "expanduser", fake_expanduser)


def test_normalize_written_path_strips_cwd_before_tilde(monkeypatch, tmp_path):
    """<cwd>/~/Desktop/...（cwd 拼在字面 ~ 前）应还原为 ~/Desktop/...。"""
    target = tmp_path / "Desktop" / "site-test" / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("<html></html>")

    cwd = os.path.normpath(os.getcwd())
    malformed = os.path.join(cwd, "~/Desktop/site-test/index.html")
    _fake_expanduser_to_tmp(monkeypatch, tmp_path)

    assert cc._normalize_written_path(malformed) == str(target)
    assert os.path.exists(cc._normalize_written_path(malformed))


def test_normalize_written_path_unchanged_for_correct_absolute(tmp_path):
    """已是正确绝对路径时保持不变。"""
    target = tmp_path / "a.html"
    target.write_text("<html></html>")
    assert cc._normalize_written_path(str(target)) == str(target)


def test_normalize_written_path_nonexistent_returns_expanduser(tmp_path):
    """不存在的路径不抛异常，回退 expanduser 后的原路径。"""
    p = cc._normalize_written_path(str(tmp_path / "nonexistent.html"))
    assert p == str(tmp_path / "nonexistent.html")


def test_written_paths_records_normalized_path(monkeypatch, tmp_path):
    """write_file path 参数带 <cwd>/~/Desktop/... 时，_written_paths 记录归一后路径。"""
    target = tmp_path / "Desktop" / "site-test" / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("<html></html>")

    cwd = os.path.normpath(os.getcwd())
    malformed = os.path.join(cwd, "~/Desktop/site-test/index.html")
    _fake_expanduser_to_tmp(monkeypatch, tmp_path)

    results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": malformed}},
        "success": True,
        "result": {"ok": True, "data": "✅ 已写入文件"},
    }]
    assert cc._written_paths(results) == [str(target)]


import pytest

if __name__ == "__main__":
    pytest.main([__file__, "-v"])
