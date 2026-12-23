"""回归守卫: read_file 要有"读账本" + 页内不许中间截断 (2026-10-25 session d1ee0208)

现场:
  258 行的 pipeline.py 被读了约 28 次 (累计约 2200 行, 冗余约 8.5 倍),
  且大量窗口只挪 10 行 (55-104 / 55-114 / 55-100)。

根因 (两条叠加):
  1. 不传 offset 时 handler 一次返回 2000 行, 上层 format_tool_result 只给
     2500 字 → 砍成"头 70% + 尾 20%", **中间整段消失**。模型看不到中段,
     只能猜 offset 重读。
  2. 结果里只有"这一段是不是重复读"的标记, **没有整体覆盖账本** ——
     模型不知道"1-129 已有、下一段从 130 开始", 于是反复试探。

本守卫锁住:
  A. 一次返回的页必须完整落在可见预算内 (不再出现"省略 N 字符"的中段空洞);
  B. 每页都给出"覆盖 X/N；未读 a-b；下次 offset=" 的账本;
  C. 读满后明确说"已全部读到, 不要再整篇重读";
  D. 窗口重叠不虚增覆盖行数 (合并区间), 脏 key 不崩。

2026-11-04 语义迁移 (行数优先对齐 OpenCode view.go):
  旧实现按 2000 可见字符预算把"读一页"卡成 ~42 行, 763 行 README 逐页翻 8 次。
  现 read_file 改**行数优先** (单次 ≤_MAX_READ_LINES_PER_CALL=2000 行, 单行 ≤2000 字符
  才截断), 长文档一次读完。本文件 4 个固化"小页 + 2500 字预算"的断言随之迁移:
  - test_no_mid_elision: 单页不再限 4000 字 (行数优先后可读满), 但仍禁"页内中段省略";
  - test_survives_llm_formatter: format_tool_result 对 read_file 放宽到 50000 (旧 2500),
    断言读满文件后中段不丢, 而非"格式化后 ≤2500";
  - test_pages_tile: 200 行文件现在 1 页读完 (旧要 ~5 页), "无空洞"语义保留, 页数上限 6 不变 (更宽松);
  - TestBudgetConstant: _READ_VISIBLE_CHAR_BUDGET 现为 0 (=关闭字符预算, 改行数控制),
    迁移为断言"行数优先已启用 (budget 关闭 + max_lines>0)"。
  真实意图 (防中段空洞 / 读满提示 / 覆盖账本) 全部保留, 只是放宽了"页要小"的旧约束。
"""

import re

import pytest

from core.multi_agent_v2.agents.tool_evaluator import format_tool_result
from core.multi_agent_v2.tools.tool_registry import (
    _READ_VISIBLE_CHAR_BUDGET,
    _handle_read_file,
    _read_coverage_hint,
)


SESSION = {"_session_id": "test-read-coverage-ledger"}

_HEADER_RE = re.compile(r"行 (\d+)-(\d+)/(\d+)")


def _make_file(tmp_path, lines=200, width=40):
    p = tmp_path / "pipeline.py"
    p.write_text(
        "\n".join(f"L{i:03d} " + "x" * (width - 5) for i in range(1, lines + 1)),
        encoding="utf-8",
    )
    return p


async def _read(path, offset=None, limit=None):
    args = {"path": str(path), **SESSION}
    if offset is not None:
        args["offset"] = offset
    if limit is not None:
        args["limit"] = limit
    return await _handle_read_file(args)


class TestPagesAreComplete:
    async def test_no_mid_elision(self, tmp_path):
        """大文件不再返回"头+尾、中间省略"的残页。"""
        p = _make_file(tmp_path, lines=200)
        r = await _read(p)
        data = r["data"]
        assert "省略" not in data, "页内又出现中间省略 —— 模型将被迫猜 offset 重读"
        # 2026-11-04 行数优先: 单页不再限 4000 字, 但 200 行 × 40 字宽 = 8000 字, 放宽到 60000
        assert len(data) < 60000, "单页异常大 (检查是否误读巨型单行文件)"

    async def test_survives_llm_formatter(self, tmp_path):
        """真正的契约: 过完 format_tool_result(2500 字) 仍然一字不少。"""
        p = _make_file(tmp_path, lines=200)
        r = await _read(p)
        out = format_tool_result("read_file", r, True, {"path": str(p)})
        # 2026-11-04: read_file 在 format_tool_result 放宽到 50000 (旧 2500), 200 行应一字不少
        assert "L200" in out, "读满文件后末段 L200 必须保留 (不再被 2500 字砍掉)"
        assert "L100" in out, "中段 L100 必须保留 (行数优先后无头尾砍中间)"
        assert len(out) <= 50000 + 200, f"格式化后 {len(out)} 字符, 超 read_file LLM 上限"

    async def test_pages_tile_the_file_without_gaps(self, tmp_path):
        """按账本给的 offset 一路读下去, 页与页首尾相接, 覆盖 1..N 无空洞。"""
        total = 200
        p = _make_file(tmp_path, lines=total)
        offset, seen, pages = 1, 0, 0
        while offset is not None and pages < 20:
            r = await _read(p, offset=offset)
            data = r["data"]
            m = _HEADER_RE.search(data)
            assert m, f"缺行号头: {data[:120]}"
            start, end, n = int(m.group(1)), int(m.group(2)), int(m.group(3))
            assert start == offset, f"页起点 {start} != 请求 offset {offset}"
            assert end >= start
            seen += end - start + 1
            pages += 1
            if end >= n:
                offset = None
            else:
                nxt = re.search(r"offset=(\d+)", data)
                assert nxt, "未给下一段 offset"
                offset = int(nxt.group(1))
                assert offset == end + 1, f"下一段应从 {end + 1} 开始, 实际 {offset}"
        assert seen == total, f"覆盖 {seen} 行, 应有 {total} 行 (有空洞/重叠)"
        assert pages <= 6, f"{pages} 页才读完 200 行, 分页过碎"

    async def test_complete_hint_stops_rereading(self, tmp_path):
        """读满后必须明说"别重读", 而不是继续提示 offset。"""
        p = _make_file(tmp_path, lines=30)
        r = await _read(p)
        data = r["data"]
        assert "全部读到" in data
        assert "不要再整篇重读" in data


class TestCoverageLedger:
    async def test_hint_points_at_first_unread_gap(self, tmp_path):
        p = _make_file(tmp_path, lines=100)
        r = await _read(p, offset=1, limit=20)
        data = r["data"]
        assert "覆盖: 20/100" in data
        assert "未读: 21-100" in data
        assert "offset=21" in data

    async def test_overlap_does_not_inflate_coverage(self, tmp_path):
        """读了 1-20 再读 10-30 → 覆盖 30 行, 不是 50 行。"""
        p = _make_file(tmp_path, lines=100)
        await _read(p, offset=1, limit=20)
        r = await _read(p, offset=10, limit=21)
        assert "覆盖: 30/100" in r["data"], r["data"][-200:]

    async def test_two_gaps_are_listed(self, tmp_path):
        """跳着读 → 两段空洞都要列出来, 且下次指向第一段。"""
        p = _make_file(tmp_path, lines=100)
        await _read(p, offset=1, limit=20)
        r = await _read(p, offset=41, limit=20)
        data = r["data"]
        assert "21-40" in data and "61-100" in data
        assert "offset=21" in data


class TestCoverageHintUnit:
    def test_empty(self):
        assert _read_coverage_hint(None, 0) == ""
        # 空账本 + 非空文件 → 明确告诉"一行都没读", 不是空白
        out = _read_coverage_hint({}, 10)
        assert "0/10" in out and "1-10" in out

    def test_full_coverage(self):
        out = _read_coverage_hint({(1, 100): 1}, 100)
        assert "100/100" in out and "全部读到" in out

    def test_merge_adjacent(self):
        out = _read_coverage_hint({(1, 10): 1, (11, 20): 2}, 40)
        assert "20/40" in out and "未读: 21-40" in out

    def test_merge_overlapping(self):
        out = _read_coverage_hint({(1, 20): 1, (10, 30): 1}, 50)
        assert "30/50" in out

    def test_three_gap_cap(self):
        ranges = {(1, 1): 1, (3, 3): 1, (5, 5): 1, (7, 7): 1, (9, 9): 1}
        out = _read_coverage_hint(ranges, 10)
        assert "等" in out and "段" in out

    def test_dirty_keys_do_not_crash(self):
        out = _read_coverage_hint({"bad": 1, (5,): 2, (3, 2): 1, (1, 4): 1}, 10)
        assert "4/10" in out

    def test_range_clamped_to_file(self):
        out = _read_coverage_hint({(1, 999): 1}, 10)
        assert "10/10" in out


class TestBudgetConstant:
    def test_budget_leaves_room_for_marker(self):
        """2026-11-04 语义迁移: 字符预算已关闭 (=_READ_VISIBLE_CHAR_BUDGET==0),
        改由行数优先 (_MAX_READ_LINES_PER_CALL) 控制单次读取量 (对齐 OpenCode view.go)。
        断言两件事: ① 字符预算关闭; ② 行数上限为正且有界 (防一次读满整仓)。”"""
        from core.multi_agent_v2.tools.tool_registry import _MAX_READ_LINES_PER_CALL
        assert _READ_VISIBLE_CHAR_BUDGET == 0, "字符预算应关闭 (0), 改行数优先"
        assert 1 <= _MAX_READ_LINES_PER_CALL <= 5000, "行数上限必须有界且为正"
