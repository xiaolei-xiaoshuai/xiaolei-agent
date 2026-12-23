"""回归守卫: 分段读指纹表必须有界 (单文件读几千个 offset 不许把内存撑大)。

2026-10-24 二轮自查: 上一轮把去重键从"整文件"改成"文件版本 + 行区间"后,
`_read_fingerprints[<会话>|<文件>]["ranges"]` 每读一个新段就多一条, 而淘汰只有
"全局 key 数 > 4096 时整桶淘汰"这一层 —— **单文件**没有上限。

实测风险: 一个 200 行的文件用 offset=1..200 逐行读 (limit=1), 就是 200 条/文件;
巡检脚本对多个大文件这么读, 表会单调增长。

新契约:
1. 每个 (会话|文件) 只保留最近 `_MAX_READ_RANGES_PER_FILE` 段;
2. 最近读过的段仍要能判出"同一段重读" (淘汰只针对远古段, 不许把护栏一起淘汰掉)。
"""
import pytest

from core.multi_agent_v2.tools import tool_registry
from core.multi_agent_v2.tools.tool_registry import (
    _MAX_READ_RANGES_PER_FILE,
    _handle_read_file,
)
from core.multi_agent_v2.tools.tool_result import from_handler


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XIAOLEI_LEGACY_DATA_DIR", str(tmp_path / "legacy"))
    (tmp_path / "state" / "truncated").mkdir(parents=True, exist_ok=True)
    _handle_read_file._read_count = {}
    _handle_read_file._read_fingerprints = {}
    _handle_read_file._unique_files = set()
    yield


@pytest.fixture
def wide_file(tmp_path):
    p = tmp_path / "wide.txt"
    p.write_text("\n".join(f"L{i}" for i in range(1, 4001)), encoding="utf-8")
    return p


@pytest.mark.asyncio
async def test_ranges_table_capped(wide_file):
    """逐行读 320 段 → 表里最多留 200 段 (不随调用次数增长)。"""
    sid = "sess-cap"
    for i in range(1, 321):
        await _handle_read_file(
            {"path": str(wide_file), "offset": i, "limit": 1, "_session_id": sid})
    key = f"{sid}|{wide_file.resolve()}"
    entry = _handle_read_file._read_fingerprints[key]
    ranges = entry["ranges"]
    assert len(ranges) == _MAX_READ_RANGES_PER_FILE, (
        f"分段表无界: {len(ranges)} 条 (上限 {_MAX_READ_RANGES_PER_FILE})")


@pytest.mark.asyncio
async def test_recent_segment_still_detected_after_eviction(wide_file):
    """淘汰远古段之后, 最近读过的段仍要打 [已读] (护栏不许被淘汰掉)。"""
    sid = "sess-recent"
    for i in range(1, 260):          # 先把表灌满并触发淘汰
        await _handle_read_file(
            {"path": str(wide_file), "offset": i, "limit": 1, "_session_id": sid})
    last = 259
    again = from_handler(await _handle_read_file(
        {"path": str(wide_file), "offset": last, "limit": 1, "_session_id": sid}))
    assert "[已读]" in again, "最近读过的段没有判出重复 → 淘汰把护栏一起削了"

    # 远古段被淘汰 → 最坏只是"没判出重复", 不能报错
    ancient = from_handler(await _handle_read_file(
        {"path": str(wide_file), "offset": 1, "limit": 1, "_session_id": sid}))
    assert "L1" in ancient
