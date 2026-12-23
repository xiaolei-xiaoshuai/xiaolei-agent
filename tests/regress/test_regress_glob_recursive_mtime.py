"""回归守卫: glob 升级 — ** 递归 + mtime 排序 + 路径幻觉纠正

根因 (2026-10-17, a43d975 glob/grep 升级引入):
  - glob 从普通匹配升级为 recursive=True 的 ** 跨目录递归
  - 输出改为按修改时间排序 (最新优先), 对齐 OpenCode glob.go
  - 非存在 search_path 时回显真实仓库根 (LLM 路径幻觉纠正, 刀 4)
  三处行为需要最小守卫锁住, 防止后续回归。

守卫断言 (真调 _handle_glob_search, tmp_path 沙盒):
  A. ** 递归: 深层子目录文件也能被 **/*.py 命中 (跨 3 层)
  B. mtime 排序: 较新文件排在较旧文件之前 (最新优先)
  C. 路径幻觉纠正: 不存在的 path → 含 "路径不存在" + 真实 cwd (不误报)
  D. 空 pattern → 报错, 不崩
"""
import os
import time

import pytest


async def test_glob_recursive_deep_match(tmp_path):
    """A: ** 递归 — 跨 3 层子目录的文件命中 */*.py"""
    from core.multi_agent_v2.tools.tool_registry import _handle_glob_search
    (tmp_path / "a.py").write_text("x = 1\n")
    deep = tmp_path / "src" / "core" / "deep"
    deep.mkdir(parents=True)
    (deep / "leaf.py").write_text("y = 2\n")
    r = await _handle_glob_search({"pattern": "**/*.py", "path": str(tmp_path)})
    assert r["ok"] is True, f"** 递归应成功, 实得 {r}"
    assert "leaf.py" in r["data"], f"深层 leaf.py 应被 ** 命中, 实得 {r['data']!r}"
    assert "a.py" in r["data"], f"根目录 a.py 应被命中, 实得 {r['data']!r}"


async def test_glob_mtime_newest_first(tmp_path):
    """B: mtime 排序 — 较新文件排前面 (最新优先)"""
    from core.multi_agent_v2.tools.tool_registry import _handle_glob_search
    old = tmp_path / "old.py"
    new = tmp_path / "new.py"
    old.write_text("old\n")
    new.write_text("new\n")
    # 人为拉开 mtime: old 比 new 早 100s
    old_ts = time.time() - 100
    new_ts = time.time()
    os.utime(old, (old_ts, old_ts))
    os.utime(new, (new_ts, new_ts))
    r = await _handle_glob_search({"pattern": "*.py", "path": str(tmp_path)})
    assert r["ok"] is True, f"glob 应成功, 实得 {r}"
    data = r["data"]
    idx_new = data.find("new.py")
    idx_old = data.find("old.py")
    assert idx_new != -1 and idx_old != -1, f"两文件都应出现, 实得 {data!r}"
    assert idx_new < idx_old, f"较新 new.py 应排在前 (mtime 最新优先), 实得 {data!r}"


def test_glob_missing_path_halluc_correction():
    """C: 路径幻觉纠正 — 不存在的 path → 含 '路径不存在' + 真实 cwd"""
    import asyncio
    from core.multi_agent_v2.tools.tool_registry import _handle_glob_search
    r = asyncio.run(_handle_glob_search({
        "pattern": "*.py",
        "path": "/definitely_not_exist_xyz_98765",
    }))
    assert r["ok"] is True, f"幻觉路径应仍返回 ok=True (带 hint), 实得 {r}"
    assert "路径不存在" in r["data"], f"应含路径不存在 hint, 实得 {r['data']!r}"
    assert os.getcwd() in r["data"], f"应回显真实 cwd, 实得 {r['data']!r}"


def test_glob_empty_pattern_errors():
    """D: 空 pattern → 报错不崩"""
    import asyncio
    from core.multi_agent_v2.tools.tool_registry import _handle_glob_search
    r = asyncio.run(_handle_glob_search({"pattern": ""}))
    assert r["ok"] is False, f"空 pattern 应 ok=False, 实得 {r}"
