"""回归守卫: 权限/ShellGuard 阻断的 shell 运行不记成"验证器失败"
(2026-12-14 现场 b96676a9 根因 C)

事故: 主代理 lsof/curl 探 8001/8000 端口撞 ShellGuard 禁止清单,
denial_result 结构 success=False + permission_denied_by_user=True。
旧 verification_verdict 把**任何** success=False 一律判 "fail"
→ 被禁的端口探测记成"本会话最后一次验证器运行 = failed"
→ 收尾时假 verification_failed 弹窗。

根因: verdict 层不区分"命令真跑了且挂了"和"命令根本没跑(权限门拦截)"。
阻断结果里没有任何验证器输出可判 —— 把它当 fail 是口径错误。

修法: _is_guard_blocked_shell(result) 认结构化权限标记
(顶层 permission_denied_by_user / 内层 result.result 的
permission_denied_by_user|permission_banned|permission_canceled),
命中时 verification_verdict 直接归 (None, "")。latest_verification
本就跳过 None → 被禁的探测自动回退到真正跑过的验证器; 只有阻断时
回退到 None (本会话没有可用验证事实, 宁缺勿误杀)。

红线: ① 只认**结构化**权限标记 —— 真实跑挂的验证器 (success=True +
退出码 1 / 输出硬失败) 不带这些标记, 照旧 fail; ② 普通 success=False
工具错误 (无权限标记) 照旧 fail; ③ 真 pass 不受影响。
"""

import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import verify_claim as vc


def _banned_probe(command="lsof -i :8001"):
    """denial_result 结构 (permission_gate.denial_result, 顶层 + 内层双标记)。"""
    return {
        "success": False,
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "result": {
            "error": f"已禁止执行: {command} —— 该命令在权限禁止清单内 (外泄/提权风险)",
            "permission_denied_by_user": True,
            "permission_banned": True,
            "permission_reason": "该命令在权限禁止清单内",
        },
        "permission_denied_by_user": True,
        "quality": "fail",
    }


def _canceled_probe():
    """canceled_result 结构 (用户取消, 命令未执行)。"""
    return {
        "success": False,
        "tool_call": {"name": "execute_shell", "arguments": {"command": "curl 10.0.0.4:8000"}},
        "result": {
            "error": "用户取消了命令",
            "permission_denied_by_user": True,
            "permission_canceled": True,
            "permission_reason": "用户取消",
            "canceled_tools": ["execute_shell"],
        },
        "permission_denied_by_user": True,
    }


def _real_verifier_pass():
    """真跑过且通过的验证器 (本地 executor 结构化回执)。"""
    return {
        "success": True,
        "tool_call": {"name": "execute_shell", "arguments": {"command": "bash verify.sh"}},
        "result": {"exit_code": 0, "stdout": "OK: 9/9 checks passed", "stderr": ""},
    }


def _real_verifier_fail():
    """真跑挂的验证器: success=True (工具没坏), 退出码事实 = 1。"""
    return {
        "success": True,
        "tool_call": {"name": "execute_shell", "arguments": {"command": "bash verify.sh"}},
        "result": {"exit_code": 1, "stdout": "FAILED 2/10 checks", "stderr": ""},
    }


def _plain_tool_error():
    """普通工具错误 (无权限标记): 文件不存在等。"""
    return {
        "success": False,
        "tool_call": {"name": "execute_shell", "arguments": {"command": "cat /tmp/nope.sh && bash /tmp/nope.sh"}},
        "result": {"content": [{"type": "text", "text": "cat: /tmp/nope.sh: No such file or directory"}]},
    }


# ── verdict 层 ────────────────────────────────────────────────────

def test_banned_probe_verdict_none():
    verdict, evidence = vc.verification_verdict(_banned_probe())
    assert verdict is None
    assert evidence == ""


def test_banned_probe_inner_flags_only():
    """只带内层标记 (顶层无 permission_denied_by_user) 也要识别。"""
    r = _banned_probe()
    del r["permission_denied_by_user"]
    assert vc.verification_verdict(r) == (None, "")


def test_banned_probe_only_permission_banned_inner():
    r = {
        "success": False,
        "tool_call": {"name": "execute_shell", "arguments": {"command": "lsof -i :8001"}},
        "result": {"permission_banned": True, "error": "banned"},
    }
    assert vc.verification_verdict(r) == (None, "")


def test_canceled_probe_verdict_none():
    assert vc.verification_verdict(_canceled_probe()) == (None, "")


def test_real_verifier_failure_still_fail():
    verdict, evidence = vc.verification_verdict(_real_verifier_fail())
    assert verdict == "fail"
    assert evidence  # 证据行保留


def test_real_verifier_pass_still_pass():
    verdict, _ = vc.verification_verdict(_real_verifier_pass())
    assert verdict == "pass"


def test_plain_tool_error_still_fail():
    verdict, _ = vc.verification_verdict(_plain_tool_error())
    assert verdict == "fail"


def test_guard_predicate_shapes():
    assert vc._is_guard_blocked_shell(_banned_probe()) is True
    assert vc._is_guard_blocked_shell(_canceled_probe()) is True
    assert vc._is_guard_blocked_shell(_real_verifier_fail()) is False
    assert vc._is_guard_blocked_shell(_real_verifier_pass()) is False
    assert vc._is_guard_blocked_shell(_plain_tool_error()) is False
    assert vc._is_guard_blocked_shell(None) is False
    assert vc._is_guard_blocked_shell({"success": False}) is False


# ── latest_verification 回退链 ────────────────────────────────────

def test_latest_falls_back_past_banned_probe():
    """[pass, banned] —— 被禁探测判 None 跳过, 回退到真 pass。"""
    runs = vc.latest_verification([_real_verifier_pass(), _banned_probe()])
    assert runs is not None
    assert runs["verdict"] == "pass"


def test_latest_returns_none_when_only_banned():
    """只有被禁探测时没有可用验证事实 → None (宁缺勿误杀, 不造 fail)。"""
    assert vc.latest_verification([_banned_probe()]) is None


def test_runs_records_banned_as_unknown():
    """verification_runs 仍记账 (verdict=None), 上层按需渲染, 不静默丢条目。"""
    runs = vc.verification_runs([_real_verifier_fail(), _banned_probe()])
    assert len(runs) == 2
    assert [r["verdict"] for r in runs] == ["fail", None]


# ── 源码结构守卫 (防未来重排复活 bug) ────────────────────────────

def test_guard_check_before_success_fail_branch():
    """_is_guard_blocked_shell 必须在 success-is-False 判 fail 之前命中,
    否则阻断结果先掉进 fail 分支, 本守卫白写。"""
    src = Path(vc.__file__).read_text()
    i = src.index("def verification_verdict")
    j = src.index("def verification_runs")
    body = src[i:j]
    assert body.index("_is_guard_blocked_shell(result)") < body.index(
        '.get("success") is False'
    ), "阻断豁免必须排在 success=False 判 fail 之前"
