"""
回归测试：Compaction Checkpoint 文件快照 (P0②)

验证：
1. record_file_snapshot 基本字段 (path/sha256/size/mtime/saved_at/patch_path)
2. 空文件新建时的快照 (old_content="")
3. 多次 record_file_snapshot 累积到当前段 pending 状态
4. maybe_create_checkpoint 时 file_snapshots 从 pending 复制到 checkpoint
5. finalize_current_segment 时 file_snapshots 固化到 current_segment
6. FileSnapshot sha256 与内容一致 (内容篡改 → hash 变)
7. record_file_snapshot patch_path=None 可接受
8. 旁路：路径不存在等异常不抛出
9. get_stats 含 file_snapshots 计数
10. 同一文件多次写 → 多条快照累积 (不去重，按发生顺序)
"""

import hashlib
import pytest
from core.memory.compaction_checkpoint import (
    CompactionManager,
    CompactionCheckpoint,
    FileSnapshot,
    SessionState,
    get_compaction_manager,
    reset_compaction_manager,
)


@pytest.fixture(autouse=True)
def _clean_manager():
    reset_compaction_manager()
    yield
    reset_compaction_manager()


class TestFileSnapshotBasic:
    def test_record_file_snapshot_basic_fields(self):
        mgr = CompactionManager()
        mgr.record_file_snapshot(
            "/tmp/test/a.py",
            old_content="",
            new_content="print('hello')\n",
            patch_path="/tmp/patches/abc.patch",
        )
        snaps = mgr._pending_state.file_snapshots
        assert len(snaps) == 1
        s = snaps[0]
        assert isinstance(s, FileSnapshot)
        assert s.path == "/tmp/test/a.py"
        assert s.sha256 == hashlib.sha256("print('hello')\n".encode("utf-8")).hexdigest()
        assert s.size == len("print('hello')\n".encode("utf-8"))
        assert s.saved_at > 0
        assert s.patch_path == "/tmp/patches/abc.patch"

    def test_record_file_snapshot_no_patch_path(self):
        mgr = CompactionManager()
        mgr.record_file_snapshot("/tmp/test/b.py", old_content="", new_content="x=1\n")
        s = mgr._pending_state.file_snapshots[0]
        assert s.patch_path is None

    def test_record_file_snapshot_sha_matches_content(self):
        mgr = CompactionManager()
        content = "def foo():\n    return 42\n"
        mgr.record_file_snapshot("/tmp/test/c.py", old_content="", new_content=content)
        s = mgr._pending_state.file_snapshots[0]
        assert s.sha256 == hashlib.sha256(content.encode("utf-8")).hexdigest()
        # 内容稍微变一点，hash 应该变
        mgr.record_file_snapshot("/tmp/test/c.py", old_content=content, new_content=content + "\n# comment\n")
        assert len(mgr._pending_state.file_snapshots) == 2
        assert mgr._pending_state.file_snapshots[1].sha256 != s.sha256

    def test_record_file_snapshot_accumulates(self):
        mgr = CompactionManager()
        for i in range(3):
            mgr.record_file_snapshot(f"/tmp/test/f{i}.py", old_content="", new_content=f"v{i}\n")
        assert len(mgr._pending_state.file_snapshots) == 3
        for i, s in enumerate(mgr._pending_state.file_snapshots):
            assert s.path == f"/tmp/test/f{i}.py"
            assert s.size == len(f"v{i}\n".encode("utf-8"))


class TestCheckpointFileSnapshots:
    def test_maybe_create_checkpoint_copies_file_snapshots(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/tmp/test/a.py"}, {"bytes_written": 4}, True)
        mgr.record_file_snapshot("/tmp/test/a.py", old_content="", new_content="a=1\n")
        cp = mgr.maybe_create_checkpoint("manual")
        assert cp is not None
        assert len(cp.file_snapshots) == 1
        assert cp.file_snapshots[0].path == "/tmp/test/a.py"
        # state 副本也应包含
        assert len(cp.state.file_snapshots) == 1

    def test_checkpoint_file_snapshots_isolated_from_pending_after_create(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/tmp/test/a.py"}, {"bytes_written": 4}, True)
        mgr.record_file_snapshot("/tmp/test/a.py", old_content="", new_content="a=1\n")
        cp = mgr.maybe_create_checkpoint("manual")
        # checkpoint 创建后继续写，不应影响已生成的 checkpoint
        mgr.record_file_snapshot("/tmp/test/b.py", old_content="", new_content="b=2\n")
        assert len(cp.file_snapshots) == 1
        # 当前段重置后只保留新写的 b.py（maybe_create_checkpoint 重置了 _pending_state）
        assert len(mgr._pending_state.file_snapshots) == 1

    def test_finalize_current_segment_includes_file_snapshots(self):
        mgr = CompactionManager()
        mgr.record_tool_call("write_file", {"path": "/tmp/test/x.py"}, {"bytes_written": 4}, True)
        mgr.record_file_snapshot("/tmp/test/x.py", old_content="", new_content="x=1\n")
        mgr.finalize_current_segment()
        cs = mgr.current_segment
        assert cs is not None
        assert len(cs.file_snapshots) == 1
        assert cs.file_snapshots[0].path == "/tmp/test/x.py"

    def test_get_stats_includes_file_snapshots_count(self):
        mgr = CompactionManager()
        mgr.record_file_snapshot("/tmp/test/a.py", old_content="", new_content="a=1\n")
        mgr.record_file_snapshot("/tmp/test/b.py", old_content="", new_content="b=2\n")
        stats = mgr.get_stats()
        assert stats["pending_state"]["file_snapshots"] == 2

    def test_swallow_exception_on_nonexistent_path(self):
        # 路径不存在时 mtime 回退到 time.time()，不应抛出
        mgr = CompactionManager()
        mgr.record_file_snapshot("/tmp/nonexistent_dir/nofile.py", old_content="", new_content="z=1\n")
        s = mgr._pending_state.file_snapshots[0]
        assert s.path == "/tmp/nonexistent_dir/nofile.py"
        assert s.saved_at > 0


class TestFileSnapshotDataclass:
    def test_file_snapshot_default_patch_path_none(self):
        s = FileSnapshot(
            path="/tmp/x.py",
            sha256="abc",
            size=3,
            mtime=123.0,
            saved_at=456.0,
        )
        assert s.patch_path is None

    def test_file_snapshot_with_all_fields(self):
        s = FileSnapshot(
            path="/tmp/y.py",
            sha256="def",
            size=5,
            mtime=789.0,
            saved_at=1011.0,
            patch_path="/tmp/patches/y.patch",
        )
        assert s.patch_path == "/tmp/patches/y.patch"
