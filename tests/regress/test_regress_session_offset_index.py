"""回归守卫: 会话偏移索引 sidecar (.jsonl.idx) 优化 session_entries。

根因: session_entries 曾通过 _iter_entries 扫描整月 JSONL、逐条 json.loads、
再在 Python 里按 session_id 过滤；C11 /switch 切换会话时读整文件（热路径）。

优化: 在 conversation_ledger.py 中添加 _index_path/_read_index/_append_to_index/
_build_index_if_matching；append_entry 写入账本后同步追加索引；
session_entries 命中索引时仅 seek 该会话相关行，避免全量扫描整月 JSONL。
索引缺失时首次会全量扫描并一次性建立索引（单次成本）。
"""

import json
from pathlib import Path

import pytest

import core.memory.conversation_ledger as cl


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _write_entries(root, user_id, entries, month="2026-11"):
    """把条目直接写进月账本（不走 append_entry，模拟已有数据）。"""
    month_file = cl._ledger_dir(user_id) / f"{month}.jsonl"
    month_file.parent.mkdir(parents=True, exist_ok=True)
    with open(month_file, "a", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    return month_file


def test_append_entry_creates_index_sidecar(env):
    """append_entry 写入账本后，同旁边创建 .jsonl.idx 索引 sidecar。"""
    cl.append_entry("u", "s1", "user", "hello")
    cl.append_entry("u", "s1", "assistant", "world")
    month_file = cl._month_file("u")
    idx_file = cl._index_path(month_file)
    assert idx_file.exists(), "索引 sidecar 应随账本创建"
    lines = idx_file.read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == 2, f"索引应有 2 行，实际 {len(lines)}: {lines}"
    for line in lines:
        sid, off = line.split("\t")
        assert sid == "s1"
        assert int(off) >= 0


def test_session_entries_uses_index_correctness(env):
    """session_entries 命中索引时，返回结果与全量扫描一致。"""
    entries = [
        {"ts": "2026-11-19T10:00:00", "session_id": "s1", "role": "user", "content": "a"},
        {"ts": "2026-11-19T10:01:00", "session_id": "s2", "role": "user", "content": "b"},
        {"ts": "2026-11-19T10:02:00", "session_id": "s1", "role": "assistant", "content": "c"},
        {"ts": "2026-11-19T10:03:00", "session_id": "s2", "role": "tool", "content": "d"},
        {"ts": "2026-11-19T10:04:00", "session_id": "s1", "role": "user", "content": "e"},
    ]
    month_file = _write_entries(env, "u", entries)

    # 首次：无索引，全量扫描 + 建立索引
    baseline = cl.session_entries("s1", "u")
    assert len(baseline) == 3
    assert [e["content"] for e in baseline] == ["a", "c", "e"]

    # 索引应已建立
    idx_file = cl._index_path(month_file)
    assert idx_file.exists()

    # 再次调用：命中索引，结果一致
    result = cl.session_entries("s1", "u")
    assert len(result) == 3
    assert [e["content"] for e in result] == ["a", "c", "e"]

    # s2 也应正确
    result_s2 = cl.session_entries("s2", "u")
    assert len(result_s2) == 2
    assert [e["content"] for e in result_s2] == ["b", "d"]

    # 不存在的会话返回空
    assert cl.session_entries("nonexistent", "u") == []


def test_session_entries_newest_first_with_index(env):
    """newest_first=True：月文件倒序，单月内按行序（与 _iter_entries 一致）。"""
    nov_entries = [
        {"ts": "2026-11-01T10:00:00", "session_id": "s1", "role": "user", "content": "nov_a"},
        {"ts": "2026-11-02T10:00:00", "session_id": "s1", "role": "user", "content": "nov_b"},
    ]
    dec_entries = [
        {"ts": "2026-12-01T10:00:00", "session_id": "s1", "role": "user", "content": "dec_a"},
        {"ts": "2026-12-02T10:00:00", "session_id": "s1", "role": "user", "content": "dec_b"},
    ]
    _write_entries(env, "u", nov_entries, month="2026-11")
    _write_entries(env, "u", dec_entries, month="2026-12")

    # newest_first=True：月文件倒序（12月先于11月），单月内按行序
    result = cl.session_entries("s1", "u", newest_first=True)
    assert [e["content"] for e in result] == ["dec_a", "dec_b", "nov_a", "nov_b"]


def test_index_not_rewritten_on_reuse(env):
    """索引建立后，后续 session_entries 复用索引，不重写索引文件。"""
    entries = [
        {"ts": "2026-11-19T10:00:00", "session_id": "s1", "role": "user", "content": "x"},
    ]
    month_file = _write_entries(env, "u", entries)

    # 首次：全量扫描 + 建立索引
    cl.session_entries("s1", "u")
    idx_file = cl._index_path(month_file)
    assert idx_file.exists()
    mtime_before = idx_file.stat().st_mtime

    # 复用：命中索引，不应改写
    cl.session_entries("s1", "u")
    mtime_after = idx_file.stat().st_mtime
    assert mtime_after == mtime_before, "索引不应被重复写入"


def test_corrupted_index_falls_back_to_full_scan(env):
    """索引文件损坏时，session_entries 应回落全量扫描并返回正确结果。"""
    entries = [
        {"ts": "2026-11-19T10:00:00", "session_id": "s1", "role": "user", "content": "hello"},
    ]
    month_file = _write_entries(env, "u", entries)

    # 损坏索引文件
    idx_file = cl._index_path(month_file)
    idx_file.write_text("garbage\nnot\tvalid\tindex\n", encoding="utf-8")

    result = cl.session_entries("s1", "u")
    assert len(result) == 1
    assert result[0]["content"] == "hello"


def test_index_built_on_first_session_entries_then_append_entry_updates(env):
    """已有账本无索引，首次 session_entries 建立索引；
    随后 append_entry 追加索引，新条目也能被检索。"""
    entries = [
        {"ts": "2026-11-19T10:00:00", "session_id": "s1", "role": "user", "content": "old"},
    ]
    month_file = _write_entries(env, "u", entries)

    # 首次：无索引，全量扫描 + 建立索引
    result = cl.session_entries("s1", "u")
    assert len(result) == 1
    idx_file = cl._index_path(month_file)
    assert idx_file.exists()
    idx_lines = idx_file.read_text(encoding="utf-8").strip().split("\n")
    assert len(idx_lines) == 1  # 只有 old 条目

    # 随后 append_entry：应追加新索引行
    cl.append_entry("u", "s1", "assistant", "new")
    idx_lines = idx_file.read_text(encoding="utf-8").strip().split("\n")
    assert len(idx_lines) == 2  # old + new

    # session_entries 应返回两条
    result2 = cl.session_entries("s1", "u")
    assert len(result2) == 2
    assert [e["content"] for e in result2] == ["old", "new"]


def test_multi_month_files_index_isolation(env):
    """跨月多文件：每月独立索引，session_entries 跨文件聚合正确。"""
    nov_entries = [
        {"ts": "2026-11-01T10:00:00", "session_id": "s1", "role": "user", "content": "nov"},
    ]
    dec_entries = [
        {"ts": "2026-12-01T10:00:00", "session_id": "s1", "role": "user", "content": "dec"},
    ]
    _write_entries(env, "u", nov_entries, month="2026-11")
    _write_entries(env, "u", dec_entries, month="2026-12")

    result = cl.session_entries("s1", "u")
    assert len(result) == 2
    contents = [e["content"] for e in result]
    assert "nov" in contents
    assert "dec" in contents

    # 两个月各自有索引 sidecar
    for month in ("2026-11", "2026-12"):
        mf = cl._ledger_dir("u") / f"{month}.jsonl"
        assert cl._index_path(mf).exists(), f"{month} 应有索引 sidecar"


def test_session_entries_empty_file(env):
    """空账本文件：session_entries 返回空，不创建无效索引。"""
    month_file = _write_entries(env, "u", [], month="2026-11")
    assert cl.session_entries("s1", "u") == []
    idx_file = cl._index_path(month_file)
    # 空文件建立的索引应为空文件（存在但无行）或不存在，均可接受
    if idx_file.exists():
        assert idx_file.read_text(encoding="utf-8") == ""
