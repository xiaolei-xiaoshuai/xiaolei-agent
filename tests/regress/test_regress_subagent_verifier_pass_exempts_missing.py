"""回归守卫: 子代理验证器通过时, 产出文件缺失不判死 (58ef4a58 现场)

事故: 会话 58ef4a58 委派子代理 52d54f3a7d1f 做 04 题 (pytest 全绿),
但子代理没调 write_file (只做环境/路径适配, 用 sed 改 tests)。spawn 的
产出校验 (L1894) 把"没 write_file 预期文件"一律判 success=False +
state=error → 主代理拿到"子代理失败"信号 → 闭口等子代理却等不到完成
→ 整个会话静默死 (用户看到「结束了但没完成、没弹窗、真的不动了」)。

修法 (spawn.py L1853): 产出校验前查**本会话有没有通过的验证器记录**
(verify_claim.latest_verification, verdict=pass 且晚于最后写文件)。
有 → 产出文件缺失不判死 (验证器是 ground truth), 留痕
`deliverable_missing_but_verified` 但不改 state。无验证器通过记录 →
照旧判死 (防误放"真没做"的任务)。

红线: ① 验证器没跑/跑红 → 照旧判死 (52d54f3a7d1f 的反面: 真没完成);
② 验证器通过 + 文件缺失 → 豁免判死但留痕; ③ 不碰读取完整性守卫 (P0-2C)。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import verify_claim as vc


def _write_result(path, content):
    return {
        "success": True,
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": content}},
        "result": {"ok": True},
    }


def _verifier_pass_result(cmd="python3 -m pytest tests/"):
    """子代理跑通 pytest (全绿) 的工具记录。"""
    return {
        "success": True,
        "tool_call": {"name": "execute_shell",
                      "arguments": {"command": cmd}},
        "result": {"ok": True,
                   "content": [{"text": "2 passed in 0.05s\n"
                                         "PASSED tests/test_regex_matches_dates\n"
                                         "PASSED tests/test_logs_file_exists\n"}]},
        "metadata": {"exit": 0},
    }


def _verifier_fail_result():
    """子代理跑 pytest 但失败。"""
    return {
        "success": True,
        "tool_call": {"name": "execute_shell",
                      "arguments": {"command": "python3 -m pytest tests/"}},
        "result": {"ok": True,
                   "content": [{"text": "1 failed, 1 passed in 0.05s\n"
                                         "FAILED tests/test_logs_file_exists\n"}]},
        "metadata": {"exit": 1},
    }


# ── 判定层: 子代理验证器通过识别 ──────────────────────────────────────

def test_subagent_verifier_passed_recognized():
    """子代理跑通 pytest → latest_verification verdict=pass。"""
    tool_results = [
        _verifier_pass_result(),
    ]
    lv = vc.latest_verification(tool_results)
    assert lv is not None
    assert lv.get("verdict") == "pass", (
        f"pytest 全绿应判 pass, 实际 {lv}")


def test_subagent_verifier_fail_not_passed():
    """子代理跑 pytest 但红 → 不算通过。"""
    tool_results = [_verifier_fail_result()]
    lv = vc.latest_verification(tool_results)
    assert lv is None or lv.get("verdict") != "pass"


def test_no_verifier_none():
    """子代理没跑验证器 → latest_verification None。"""
    tool_results = [_write_result("/x/logs.txt", "log line")]
    lv = vc.latest_verification(tool_results)
    assert lv is None, f"没跑验证器应 None, 实际 {lv}"


# ── 豁免语义: 模拟 spawn L1853 的判据 ────────────────────────────────

def _spawn_would_kill_on_missing(verifier_result, missing_file="/app/regex.txt"):
    """复刻 spawn L1853-1900 的判定: 验证器通过 → 豁免; 否则判死。

    返回 (success, state)。验证器通过时 success 保持 True (不判死)。
    """
    tool_results = [verifier_result] if verifier_result else []
    success = True
    state = "completed"
    _lv = vc.latest_verification(tool_results)
    _verified = bool(_lv and _lv.get("verdict") == "pass")
    _still_missing = [missing_file]  # 模拟"预期文件没 write_file 也没落盘"
    if _still_missing and not _verified:
        success = False
        state = "error"
    return success, state


def test_verifier_pass_exempts_kill():
    """52d54f3a7d1f 现场: 验证器全绿 + 文件没 write_file → 不判死。"""
    success, state = _spawn_would_kill_on_missing(_verifier_pass_result())
    assert success is True, "验证器通过时不得因文件缺失判死"
    assert state == "completed"


def test_verifier_fail_still_kills():
    """验证器跑红 + 文件缺失 → 照旧判死 (防误放)。"""
    success, state = _spawn_would_kill_on_missing(_verifier_fail_result())
    assert success is False, "验证器失败 + 文件缺失应判死"
    assert state == "error"


def test_no_verifier_still_kills():
    """没跑验证器 + 文件缺失 → 照旧判死 (52d54f3a7d1f 的反面红线)。"""
    success, state = _spawn_would_kill_on_missing(None)
    assert success is False, "没跑验证器 + 文件缺失应判死"
    assert state == "error"


# ── spawn 源码守卫: 豁免逻辑确实接了 latest_verification ─────────────

def test_spawn_wires_verifier_exemption():
    """spawn.py 产出校验分支必须引用验证器通过判据 (防回归被删)。"""
    spawn_src = (REPO_ROOT / "core" / "multi_agent_v2" / "agents" /
                 "subagent" / "spawn.py").read_text(encoding="utf-8")
    assert "latest_verification" in spawn_src, "spawn 必须接 verify_claim.latest_verification"
    assert "deliverable_missing_but_verified" in spawn_src, (
        "豁免分支必须留痕 deliverable_missing_but_verified")
    # 验证器通过时不得把 success 改 False
    _line = "deliverable_missing_but_verified"
    assert spawn_src.count("session.state = \"error\"") >= 1, "保留原判死路径"
