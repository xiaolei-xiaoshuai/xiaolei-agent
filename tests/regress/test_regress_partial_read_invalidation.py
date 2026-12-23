"""回归守卫: 写操作后 read_file 覆盖账本按"行区间"部分失效 (2026-10-25 session 23c05e0c)

现场:
  276 行的 pipeline.py 被 edit 了 17 次, 每次 mtime 变化 → 账本整体清零 →
  每改一次就"从零重读", 该文件总共被读了 35 次 (累计约 1500 行冗余)。

修复:
  - edit_file 成功后只作废**被改动行区间**覆盖的已读段, 没动过的段保留;
  - write_file (整篇重写/追加) 作废区间未知 → 整体清零 (安全兜底);
  - read_file 检测到"版本变了但账本已按区间部分失效"时不再强制 [文件已变更]
    + 整体清零, 只保留剩余段。

守卫:
  1. `_changed_line_range`: 行数没变(行内字符改动) → None(账本保留);
     行数变了 → (分叉行, max(旧行数, 新行数)); 相同 → (1, N);
  2. `invalidate_read_coverage`: 部分失效只踢相交段; None 整体清零;
  3. 端到端: 读 → edit(中间一行) → 再读, 账本仍显示"已覆盖 1-59", 不必重读;
  4. 改完读同一段不带 [文件已变更] (行号不变时)。
"""

import asyncio

import pytest

from core.multi_agent_v2.tools.tool_registry import (
    _changed_line_range,
    _handle_read_file,
    invalidate_read_coverage,
)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _set_attr(attr, val):
    import core.multi_agent_v2.tools.tool_registry as tr
    setattr(tr._handle_read_file, attr, val)


def _get(attr):
    """按"有则取, 无则惰性创建"的同一规则拿 handler 属性 (与 read_file 内部保持一致)。"""
    import core.multi_agent_v2.tools.tool_registry as tr
    h = tr._handle_read_file
    if not hasattr(h, attr):
        _set_attr(attr, {} if attr == "_read_fingerprints" else None)
    return getattr(h, attr)


# ────────────────────────────────────────────────────────────────────
# 1. _changed_line_range
# ────────────────────────────────────────────────────────────────────
class TestChangedLineRange:
    def test_identical(self):
        assert _changed_line_range("a\nb\n", "a\nb\n") == (1, 2)

    def test_in_line_char_change_keeps_lines(self):
        """行数不变、只改行内字符 → 行号不变 → 返回 None (账本保留)。"""
        assert _changed_line_range("a\nb\nc\n", "a\nB\nc\n") is None

    def test_insert_line_shifts_tail(self):
        assert _changed_line_range("a\nb\nc\n", "a\nx\nb\nc\n") == (2, 4)

    def test_delete_last_line(self):
        assert _changed_line_range("a\nb\nc\n", "a\nb\n") == (3, 3)

    def test_mass_rewrite(self):
        assert _changed_line_range("l1\nl2\nl3\n", "X\n") == (1, 3)

    def test_append_line(self):
        assert _changed_line_range("a\nb\nc\n", "a\nb\nc\nd\n") == (4, 4)

    def test_empty_to_line(self):
        assert _changed_line_range("", "new\n") == (1, 1)

    def test_no_trailing_newline_append(self):
        assert _changed_line_range("a\nb\nc", "a\nb\nc\nd") == (3, 4)

    def test_delete_first_line(self):
        assert _changed_line_range("x\ny\n", "y\n") == (1, 2)


# ────────────────────────────────────────────────────────────────────
# 2. invalidate_read_coverage 直接语义
# ────────────────────────────────────────────────────────────────────
class TestInvalidateReadCoverage:
    def setup_method(self):
        _get("_read_fingerprints").clear()  # 每次从干净状态开始

    def _seed(self, key, ranges, ver=(None, None)):
        _get("_read_fingerprints")[key] = {"ver": ver, "ranges": dict(ranges)}

    def test_partial_invalidation_drops_intersecting_ranges(self, tmp_path):
        p = tmp_path / "f.py"
        p.write_text("l1\nl2\nl3\n", encoding="utf-8")
        key = f"cov-s1|{p.resolve()}"
        self._seed(key, {(1, 59): 2, (60, 120): 1, (121, 180): 1})
        invalidate_read_coverage(str(p), "cov-s1", (100, 130))
        entry = _get("_read_fingerprints")[key]
        kept = list(entry["ranges"].keys())
        # 60-120 和 121-180 都跟 100-130 相交 → 踢掉; 1-59 保留
        assert (1, 59) in kept
        assert (60, 120) not in kept
        assert (121, 180) not in kept
        assert entry["changed_range"] == (100, 130)

    def test_none_range_wipes_all(self, tmp_path):
        p = tmp_path / "f.py"
        p.write_text("l1\n", encoding="utf-8")
        key = f"cov-s1|{p.resolve()}"
        self._seed(key, {(1, 59): 2, (60, 120): 1})
        invalidate_read_coverage(str(p), "cov-s1", None)
        entry = _get("_read_fingerprints")[key]
        assert entry["ranges"] == {}
        assert entry["changed_range"] is None

    def test_unknown_bucket_is_noop(self):
        invalidate_read_coverage("/tmp/nope-nonexistent-xyz.py", "cov-unknown", (1, 10))
        # 不崩即通过

    def test_only_matching_key_is_touched(self, tmp_path):
        p = tmp_path / "a.py"
        p.write_text("l1\n", encoding="utf-8")
        key_a = f"cov-s1|{p.resolve()}"
        key_b = f"cov-s2|{p.resolve()}"
        self._seed(key_a, {(1, 59): 1})
        self._seed(key_b, {(1, 59): 1})
        invalidate_read_coverage(str(p), "cov-s1", (10, 20))
        assert _get("_read_fingerprints")[key_b]["ranges"] == {(1, 59): 1}
        assert _get("_read_fingerprints")[key_a]["ranges"] == {}


# ────────────────────────────────────────────────────────────────────
# 3. 端到端: edit 只失效被改的段
# ────────────────────────────────────────────────────────────────────
# 2026-11-05 迁移（58bfd0f3「read_file 行数优先」）：单次 read_file 默认上限从
# 字符预算改成 2000 行，260 行文件一次读全 → 「分段读 + 部分失效」这个场景自然
# 不会发生了，旧断言（"未读: 56-" / "还有 100-110 空洞"）失去前提。本节验的是
# **分页场景下**的失效语义，所以显式传 `limit` 保持分页 —— 被测语义不变。
class TestAfterEditRereadKeepsUnchangedRanges:
    def test_partial_invalidation_then_reread_keeps_coverage(self, tmp_path):
        p = tmp_path / "pipeline.py"
        p.write_text("\n".join(f"L{i:03d}" + "x" * 30 for i in range(1, 261)), encoding="utf-8")

        async def _r(offset, limit=60):
            return await _handle_read_file(
                {"path": str(p), "offset": offset, "limit": limit,
                 "_session_id": "e2e-test"}
            )

        _run(_r(1))
        # 读 1-60
        _run(_r(60))
        # 模拟 edit: 只改 100-110 行 (在 60-119 段里) → 只踢这一段
        p.write_text("\n".join(
            ("L100-CHANGED" + "x" * 30) if i in range(100, 111) else (f"L{i:03d}" + "x" * 30)
            for i in range(1, 261)
        ), encoding="utf-8")
        invalidate_read_coverage(str(p), "e2e-test", (100, 110))

        out = _run(_r(1))["data"]
        # 1-60 段保留 → 账本把它算作已覆盖 (当前页 1-60 自身 + 之前段)
        assert "已全部读到" not in out, "部分失效后, 还有 100-110 段空洞, 不该说全部读到"
        # 账本应继续展示旧的 1-60 覆盖 (而不是清零后的 "0/N")
        assert "未读: 1-" not in out
        # 不应打 [文件已变更] 强提示 (只改了 100 行附近, 行号未平移)
        assert "[文件已变更]" not in out

    def test_none_invalidation_wipes_all(self, tmp_path):
        p = tmp_path / "pipeline.py"
        p.write_text("\n".join(f"L{i:03d}" + "x" * 30 for i in range(1, 261)), encoding="utf-8")

        async def _r(offset, limit=60):
            return await _handle_read_file(
                {"path": str(p), "offset": offset, "limit": limit,
                 "_session_id": "e2e-none"}
            )

        _run(_r(1))
        # 先真改文件 (整篇重写场景)
        p.write_text("\n".join(f"NEW{i:03d}" + "x" * 30 for i in range(1, 261)), encoding="utf-8")
        invalidate_read_coverage(str(p), "e2e-none", None)

        out = _run(_r(1))["data"]
        # 账本被清零 (旧 (1, 60) 段消失) → 当前页自身 (1-60) 才是新的覆盖
        # 未读应从 61 开始, 而不是从 1 (旧账本里 1-60 已读)
        assert "未读: 61-" in out, out[-300:]

    def test_version_change_with_partial_marker_skips_full_wipe(self, tmp_path):
        """版本变了, 但 changed_range 已标 → 不再整体清零 + 不再打 [文件已变更]。"""
        p = tmp_path / "f.py"
        p.write_text("a\nb\nc\n", encoding="utf-8")

        async def _r(offset):
            return await _handle_read_file(
                {"path": str(p), "offset": offset, "_session_id": "ver-test"}
            )

        _run(_r(1))  # 读 a/b/c, 账本 (1,3)
        # 模拟 write_file 覆盖 (changed_range=None 时整体清零)
        p.write_text("x\ny\nz\nw\n", encoding="utf-8")
        invalidate_read_coverage(str(p), "ver-test", None)
        out = _run(_r(1))["data"]
        # 版本变了但账本被完整重置 → 不会打 [文件已变更] 强提示 (已按 None 语义清零)
        assert "[文件已变更]" not in out

        # 模拟 edit_file 部分失效
        p.write_text("x\ny2\nz\nw\n", encoding="utf-8")
        invalidate_read_coverage(str(p), "ver-test", (2, 2))
        out2 = _run(_r(1))["data"]
        # 行号没平移 (行数没变) → 不应出现 [文件已变更] 强提示
        assert "[文件已变更]" not in out2, "部分失效(行号不变)不该打整体变更提示"


# ────────────────────────────────────────────────────────────────────
# 4. 与 read_file 页码 / coverage 的衔接
# ────────────────────────────────────────────────────────────────────
class TestPartialRangeHint:
    def test_hint_after_partial_invalidation(self, tmp_path):
        p = tmp_path / "big.py"
        p.write_text("\n".join(f"L{i:03d}" + "x" * 30 for i in range(1, 201)), encoding="utf-8")

        async def _r(offset, limit=2000):
            return await _handle_read_file(
                {"path": str(p), "offset": offset, "limit": limit,
                 "_session_id": "hint-test"}
            )

        # 分页读 (2026-11-05 迁移: 默认 2000 行会一次读全, 这里显式分两段)
        _run(_r(1, 120))     # 读 1-120
        invalidate_read_coverage(str(p), "hint-test", (5, 60))
        out = _run(_r(1, 60))["data"]
        # 未读区间应包含 121-200 的空洞, 但 1-120 应该被覆盖
        assert "未读:" in out
        # 账本不该说"全部读到"
        assert "已全部读到" not in out
