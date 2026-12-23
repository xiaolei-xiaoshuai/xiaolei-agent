"""回归守卫: P1-C (2026-11-21) 验证证据门文案按 kind 分 — 归因一行句单一来源。

## 缺陷

弹窗 option description 与 ⚠️ 收尾注对三种门结果（`verification_failed` /
`verification_stale` / `verification_claim_unbacked`）共用一句「验证未通过: …」，
验证器真红、红了又改文件没重跑、嘴上说通过但无记录——用户看到的措辞一模一样。

## 修法钉住的行为（本文件）

1. `react_core._verification_blocked_line(reason)` 是**单一来源**的一行归因句:
   - 三种 kind 各出一句准确文案，且三句互不相同；
   - 其它 kind（selftest / html / unknown 兜底）落回通用「验证未通过」句，不编造专属文案；
2. `_attach_verification_blocked` 的弹窗 description 不再出现硬编码「验证未通过: 」
   字面量（改走表格单一来源）；
3. **P0-A 协调红线**：本文件只断言**文案**，不断言催改次数 / 弹窗资格 / 软硬档
   行为 —— P0-A 把 unbacked hard→soft 时本守卫不受影响（表格继续覆盖三种 kind，
   但谁走不走弹窗是 verify_claim 的事）。
"""

import inspect
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import react_core
from core.multi_agent_v2.agents.react_core import _verification_blocked_line


# 三种 kind 的归因一行句必须互不相同（缺陷本体：旧实现共用一句）
_THREE_KINDS = (
    "verification_failed",
    "verification_stale",
    "verification_claim_unbacked",
)


def test_three_kinds_get_distinct_lines():
    lines = [_verification_blocked_line(k) for k in _THREE_KINDS]
    for k, line in zip(_THREE_KINDS, lines):
        assert line and "\n" not in line, f"{k} 必须是一行句: {line!r}"
    assert len(set(lines)) == 3, f"三种 kind 文案必须互不相同: {lines!r}"


def test_failed_line_says_verifier_red():
    """verification_failed = 验证器真红且失败后没改文件。"""
    line = _verification_blocked_line("verification_failed")
    assert "红" in line, line
    assert "验证" in line, line


def test_stale_line_says_edited_after_red_no_rerun():
    """verification_stale = 红了之后又改了文件、没重跑。"""
    line = _verification_blocked_line("verification_stale")
    assert "改" in line, line
    assert "重跑" in line or "再跑" in line or "再次运行" in line, line


def test_unbacked_line_says_claim_without_record():
    """verification_claim_unbacked = 声称通过但流水里没有改动之后的通过记录。"""
    line = _verification_blocked_line("verification_claim_unbacked")
    assert "声称" in line, line
    assert "记录" in line or "证据" in line or "输出" in line, line


def test_unknown_kinds_fall_back_to_generic_line():
    """selftest / html / unknown 兜底 kind 不在三种之内 → 通用句，不编造专属文案。"""
    for k in ("verification_selftest_failed", "verification_html_not_runnable",
              "verification_unbacked", "", None):
        line = _verification_blocked_line(k)
        assert "验证未通过" in line, f"{k!r} 必须落回通用句: {line!r}"


def test_attach_source_has_no_hardcoded_blanket_line():
    """`_attach_verification_blocked` 不再硬编码旧弹窗句式（「验证未通过: 」描述
    与「验证 N 次未通过」问句），必须走 `_verification_blocked_line` 单一来源。"""
    src = inspect.getsource(react_core._attach_verification_blocked)
    assert "验证未通过: " not in src, "旧弹窗 description 字面量不许回来"
    assert "次未通过，是否继续" not in src, "旧 kind 无关问句字面量不许回来"
    assert "_verification_blocked_line(" in src, "弹窗/收尾注必须调用单一来源函数"
