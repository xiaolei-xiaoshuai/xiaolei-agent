"""回归: 一个损坏的 STM 记忆文件不能废掉整条记忆链。

2026-10-22 排查: `core/memory/short_term_memory._load_files()` 用
`f.read_text(encoding="utf-8")` 严格解码, 目录里只要有一个坏文件 (二进制/截断
的 UTF-8), 整个 `_load_files` 抛 `UnicodeDecodeError`:
  · get_context / 压缩链 / 元压缩全部失败;
  · 模型看不到任何短时记忆, 表现成"失忆";
  · 坏文件是单点, 但影响是整条链。

修法: 逐文件 `errors="replace"` + try/except, 坏文件跳过/降级, 好文件照常加载;
`_update_index` 的旧清单兜底也按同样口径, 不能因为一个文件坏掉就写不出索引。
"""
import pytest

from core.memory import short_term_memory as stm


def test_load_files_survives_invalid_utf8(tmp_path, monkeypatch):
    user_dir = tmp_path / "memory" / "u1"
    user_dir.mkdir(parents=True)

    good = user_dir / "0001_good.md"
    good.write_text(
        "---\ntype: raw\ntimestamp: 2026-10-22T10:00:00\n---\n"
        "这是正常记忆内容，应该被加载。\n",
        encoding="utf-8",
    )
    bad = user_dir / "0002_bad.md"
    bad.write_bytes(b"---\ntype: raw\n---\n\xff\xfe\x80 broken \x00 bytes")

    monkeypatch.setattr(stm, "_user_dir", lambda uid: user_dir)
    monkeypatch.setattr(stm, "MEMORY_ROOT", tmp_path / "memory")

    files = stm._load_files("u1")  # 不能抛 UnicodeDecodeError

    assert isinstance(files, list)
    bodies = "\n".join(f["body"] for f in files)
    assert "正常记忆内容" in bodies, "好文件被坏文件连坐丢了"
    assert all(isinstance(f["tokens"], int) for f in files)


def test_update_index_fallback_survives_invalid_utf8(tmp_path, monkeypatch):
    """refresh_memory_md 不可用时, 旧清单兜底也不能被坏文件打断。"""
    user_dir = tmp_path / "memory" / "u2"
    user_dir.mkdir(parents=True)
    (user_dir / "0001_good.md").write_text(
        "---\ntype: raw\ndescription: 正常\n---\n正文\n", encoding="utf-8"
    )
    (user_dir / "0002_bad.md").write_bytes(b"\xff\xfe\x80 broken")

    monkeypatch.setattr(stm, "_user_dir", lambda uid: user_dir)
    monkeypatch.setattr(stm, "MEMORY_ROOT", tmp_path / "memory")

    # 强制走旧清单兜底 (不依赖真实 memory_distill)
    import core.memory.memory_distill as md
    monkeypatch.setattr(md, "refresh_memory_md", lambda uid: (_ for _ in ()).throw(RuntimeError("no distill")))

    stm._update_index("u2")  # 不能抛

    idx = user_dir / "MEMORY.md"
    assert idx.exists(), "兜底索引没写出来"
    text = idx.read_text(encoding="utf-8")
    assert "0001_good.md" in text
