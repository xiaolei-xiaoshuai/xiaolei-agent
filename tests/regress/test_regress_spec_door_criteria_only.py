"""回归守卫: spec door 移除 legacy items 路径，仅保留 criteria AI-ledger 路径。

2026-12-10 机制 3：删除 middleware.py 里全部基于 _SPEC_ITEM_TOKEN_RE 正则抓取的
legacy `items` 路径（build_spec_snapshot / _spec_token_present / spec_reconcile /
spec_progress / spec_trim_signal / spec_diff / _flag_implemented / _file_exists /
is_actionable_spec_token 等 junk-token 字符匹配），spec_evidence.spec_verify 仅
保留 criteria AI-ledger 评估。

## 钉住的行为

1. `build_spec_snapshot` 已从 middleware 移除，不再从任务文本 regex 抓取 items
  （不再产出 garbage token，如 `grep`、`164/164`、`下执行`）。
2. `spec_verify` 仅评估 snapshot['criteria']，不再产出 `items` / `implemented` /
   `missing_in_deliverable` / `classified` 等 items-path 输出键。
3. snapshot 中即便残留 `items` 键，spec_verify 也完全忽略，只消费 `criteria`。
4. QC 门消费 criteria 文本（kind/origin/quote），不再依赖 spec items 字符串列表。
5. `spec_reconcile` / `spec_progress` / `spec_trim_signal` 不再依赖 items（middleware
   中已移除，调用方改用 spec_evidence.spec_verify）。
"""

from types import SimpleNamespace
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

# 断言 legacy 函数已移除：import 应失败（ImportError / AttributeError）
try:
    from core.multi_agent_v2.agents.middleware import build_spec_snapshot  # noqa: F401
    BUILD_SPEC_SNAPSHOT_STILL_PRESENT = True
except ImportError:
    BUILD_SPEC_SNAPSHOT_STILL_PRESENT = False

try:
    from core.multi_agent_v2.agents.middleware import _spec_token_present  # noqa: F401
    SPEC_TOKEN_PRESENT_STILL_PRESENT = True
except ImportError:
    SPEC_TOKEN_PRESENT_STILL_PRESENT = False

from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    spec_verify,
    build_spec_evidence,
    SpecEvidence,
    SPEC_CAT_SUB_PATH,
)


def test_build_spec_snapshot_removed():
    """build_spec_snapshot 已从 middleware 移除，不再抓取 regex items。"""
    assert not BUILD_SPEC_SNAPSHOT_STILL_PRESENT, "build_spec_snapshot 应已从 middleware 移除"


def test_spec_token_present_removed():
    """_spec_token_present 已从 middleware 移除，不再做 dumb 子串匹配。"""
    assert not SPEC_TOKEN_PRESENT_STILL_PRESENT, "_spec_token_present 应已从 middleware 移除"


def test_spec_verify_criteria_only_no_items_keys():
    """spec_verify 仅返回 criteria 相关键，不再产出 items-path 输出键。"""
    snap = {
        "criteria": [
            {
                "id": "file:/app/result.json",
                "kind": "file",
                "value": "/app/result.json",
                "origin": "task",
                "quote": "写入 /app/result.json",
                "why": "产物必须落盘",
            },
        ],
        # 残留 items（legacy 快照或测试伪造）应被完全忽略
        "items": ["grep", "164/164", "app/result.json"],
    }
    evidence = SpecEvidence(
        tool_results=[],
        written_paths={"/app/result.json"},
        git_changed={"app/result.json"},
        repo_root=str(REPO_ROOT),
    )
    out = spec_verify(snap, evidence, "已写入 /app/result.json", str(REPO_ROOT))

    # 不再产出 items-path 键
    assert "items" not in out, out
    assert "implemented" not in out, out
    assert "missing_in_deliverable" not in out, out
    assert "classified" not in out, out

    # 只产出 criteria 相关键
    assert "criteria" in out
    assert "criteria_informational" in out
    assert "criteria_unverifiable" in out


def test_spec_verify_ignores_legacy_items_uses_criteria():
    """spec_verify 忽略 snapshot 中的 items，只消费 criteria。

    2026-12-12 语义迁移：origin=task 的 command 零执行证据从「unverifiable +
    PASS（宁漏勿误杀）」改为「mandatory_missing + FAIL（必做项缺席）」——
    本用例改为守住新口径，旧口径由 XIAOLEI_SPEC_CROSSCHECK=off 守卫覆盖。
    """
    snap = {
        "criteria": [
            {
                "id": "command:python3 app.py",
                "kind": "command",
                "value": "python3 app.py",
                "origin": "task",
                "quote": "运行 python3 app.py",
                "why": "必须可运行",
            },
        ],
    }
    # evidence 里没有对应命令记录 → found=None（诚实：没跑到）+ mandatory_missing（必做缺席）
    evidence = SpecEvidence(tool_results=[], written_paths=set(), git_changed=set(), repo_root=None)
    out = spec_verify(snap, evidence, "whatever", None)

    crit = out["criteria"][0]
    assert crit["found"] is None
    assert crit["category"] == "mandatory_missing"
    assert crit["mandatory_missing"] is True
    # 任务书点名的 command 零执行证据 → FAIL（off 开关可回滚旧 PASS 口径）
    assert out.get("verdict") == "FAIL"


def test_spec_verify_criteria_false_drives_fail():
    """criteria origin=task 且 found=False → verdict FAIL。"""
    snap = {
        "criteria": [
            {
                "id": "file:/app/result.json",
                "kind": "file",
                "value": "/app/result.json",
                "origin": "task",
                "quote": "写入 /app/result.json",
                "why": "产物必须落盘",
            },
        ],
    }
    evidence = SpecEvidence(
        tool_results=[], written_paths=set(), git_changed=set(), repo_root=str(REPO_ROOT),
    )
    out = spec_verify(snap, evidence, "交付物只写了 calc", str(REPO_ROOT))

    assert out["criteria"][0]["found"] is False
    assert out["criteria"][0]["category"] == SPEC_CAT_SUB_PATH
    assert out.get("verdict") == "FAIL"


def test_spec_verify_criteria_context_fail_not_fatal():
    """criteria origin=context 且 found=False 只进 informational，不驱动 FAIL。"""
    snap = {
        "criteria": [
            {
                "id": "file:__nonexistent_xyz_12345.md",
                "kind": "file",
                "value": "__nonexistent_xyz_12345.md",
                "origin": "context",
                "quote": "__nonexistent_xyz_12345.md 应存在",
                "why": "背景前提",
            },
        ],
    }
    evidence = SpecEvidence(tool_results=[], written_paths=set(), git_changed=set(), repo_root=str(REPO_ROOT))
    out = spec_verify(snap, evidence, "whatever", str(REPO_ROOT))

    assert out["criteria"][0]["found"] is False
    assert out["criteria_informational"] == [out["criteria"][0]]
    assert out.get("verdict") == "PASS"


def test_spec_verify_none_snapshot_returns_empty():
    """snapshot 为 None → 空增量，不崩。"""
    evidence = SpecEvidence(tool_results=[], written_paths=set(), git_changed=set(), repo_root=str(REPO_ROOT))
    out = spec_verify(None, evidence, "whatever", str(REPO_ROOT))
    assert out == {
        "criteria": [],
        "criteria_informational": [],
        "criteria_unverifiable": [],
    }


def test_spec_verify_no_criteria_returns_empty():
    """snapshot 无 criteria → 空增量。"""
    snap = {"some_other_key": 1}
    evidence = SpecEvidence(tool_results=[], written_paths=set(), git_changed=set(), repo_root=str(REPO_ROOT))
    out = spec_verify(snap, evidence, "whatever", str(REPO_ROOT))
    assert out["criteria"] == []
    assert out["criteria_informational"] == []
    assert out["criteria_unverifiable"] == []
