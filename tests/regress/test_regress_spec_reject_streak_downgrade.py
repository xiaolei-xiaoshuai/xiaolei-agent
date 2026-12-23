"""回归守卫: 规格缺项连续 N 轮硬拦后降级为 warning-pass (2026-12-05 P3)。

机制 3 (criteria-only)：同一 spec 缺项（origin=task，found=False）连续 N 轮
（默认 3，env XIAOLEI_SPEC_REJECT_STREAK_MAX）在 update_goal(complete) 前置门被
硬驳回 → 该 token 降级：从硬/软缺项列表移除，标记 ctx._spec_unverified=True，
gate 事件 kind="spec_rejected" downgraded=True，QC 三选项弹窗供裁决。

criteria-only 版本：spec_snapshot 使用 criteria 列表（origin=task）代替 legacy items。
"""

import asyncio
import os
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.agents.spec_evidence as se  # noqa: E402
import core.multi_agent_v2.tools.tool_registry as tr  # noqa: E402
from core.multi_agent_v2.tools.tool_result import is_ok  # noqa: E402

REACT_CORE = Path(PROJECT_ROOT, "core/multi_agent_v2/agents/react_core.py")
CHAT_HANDLER = Path(PROJECT_ROOT, "cli/handlers/chat_handler.py")

_STREAK_ENV = "XIAOLEI_SPEC_REJECT_STREAK_MAX"


def _criteria_ctx(spec_criteria, final_answer, tool_results=None):
    """最小 ctx 替身：_handle_update_goal 只读 spec_snapshot / final_answer /
    tool_results，P3 字段 via setattr (_spec_rejects_by_token / _gate_events /
    _spec_unverified / _agent_declared_complete / _agent_complete_reason)。"""

    class _Ctx:
        def __init__(self):
            self.spec_snapshot = {"raw": "", "criteria": spec_criteria}
            self._agent_declared_complete = False
            self.final_answer = final_answer
            self.tool_results = tool_results or []

    return _Ctx()


def _run_complete(ctx):
    return asyncio.run(tr._handle_update_goal({"action": "complete"}, ctx))


def _missing_ctx(spec_criteria):
    """交付物里不落地任何 spec 缺项。"""
    return _criteria_ctx(spec_criteria, "完成了。",
                         [{"success": True, "tool_call": {
                             "name": "write_file",
                             "arguments": {"path": "/tmp/x.py",
                                           "content": "def run(): pass"}} }])


def _reset_streak_cache():
    tr._SPEC_REJECT_STREAK_MAX_CACHE = None


def _set_streak_env(val):
    """设置 streak env 并重置缓存，返回 (旧env, 旧缓存) 供 restore。"""
    old_env = os.environ.get(_STREAK_ENV)
    old_cache = tr._SPEC_REJECT_STREAK_MAX_CACHE
    tr._SPEC_REJECT_STREAK_MAX_CACHE = None
    if val is None:
        os.environ.pop(_STREAK_ENV, None)
    else:
        os.environ[_STREAK_ENV] = str(val)
    return old_env, old_cache


def _restore_streak_env(old_env, old_cache):
    tr._SPEC_REJECT_STREAK_MAX_CACHE = old_cache
    if old_env is None:
        os.environ.pop(_STREAK_ENV, None)
    else:
        os.environ[_STREAK_ENV] = old_env


def _last_downgraded_event(ctx):
    evs = getattr(ctx, "_gate_events", None) or []
    for ev in reversed(evs):
        if ev.get("kind") == "spec_rejected" and ev.get("downgraded") is True:
            return ev
    return None


def _make_flag_criterion(token: str) -> dict:
    return {
        "id": f"flag:{token}",
        "kind": "flag",
        "value": token,
        "origin": "task",
        "quote": f"支持 {token} 选项",
        "why": "任务书要求的 flag",
    }


# ── 同 token 连续 N 轮 FAIL 降级 ──────────────────────────────────────────

class TestSpecStreakMax:
    def test_default_is_3(self):
        _reset_streak_cache()
        assert tr._spec_streak_max() == 3

    def test_env_zero_rollback_to_hard_block(self):
        old_env, old_cache = _set_streak_env("0")
        try:
            _reset_streak_cache()
            assert tr._spec_streak_max() == 0
        finally:
            _restore_streak_env(old_env, old_cache)

    def test_env_off_rollback(self):
        old_env, old_cache = _set_streak_env("off")
        try:
            _reset_streak_cache()
            assert tr._spec_streak_max() == 0
        finally:
            _restore_streak_env(old_env, old_cache)

    def test_env_five(self):
        old_env, old_cache = _set_streak_env("5")
        try:
            _reset_streak_cache()
            assert tr._spec_streak_max() == 5
        finally:
            _restore_streak_env(old_env, old_cache)

    def test_env_garbage_falls_back_to_3(self):
        old_env, old_cache = _set_streak_env("abc")
        try:
            _reset_streak_cache()
            assert tr._spec_streak_max() == 3
        finally:
            _restore_streak_env(old_env, old_cache)


class TestSpecRejectStreak:
    """同一 token 缺席连续 N 轮 → 第 N 轮降级为 ok + ⚠️ + _spec_unverified。"""

    def test_streak_1_and_2_still_block(self, monkeypatch):
        _reset_streak_cache()
        # 关掉 flag 代码搜索，保持「--dry 缺席」的测试意图
        monkeypatch.setattr(se, "_flag_implemented", lambda token, repo_root: False)
        crit = [_make_flag_criterion("--dry")]
        ctx = _missing_ctx(crit)
        r1 = _run_complete(ctx)
        assert not is_ok(r1), "第 1 轮缺项必须硬驳回"
        assert ctx._spec_rejects_by_token["--dry"] == 1
        r2 = _run_complete(ctx)
        assert not is_ok(r2), "第 2 轮缺项必须硬驳回"
        assert ctx._spec_rejects_by_token["--dry"] == 2

    def test_streak_3_downgrades_to_ok_with_unverified_mark(self, monkeypatch):
        _reset_streak_cache()
        monkeypatch.setattr(se, "_flag_implemented", lambda token, repo_root: False)
        crit = [_make_flag_criterion("--dry")]
        ctx = _missing_ctx(crit)
        r1 = _run_complete(ctx)
        assert not is_ok(r1)
        r2 = _run_complete(ctx)
        assert not is_ok(r2)
        r3 = _run_complete(ctx)
        assert is_ok(r3), "第 3 轮同一缺项应降级为 ok"
        assert "⚠️" in str(r3)
        assert ctx._spec_unverified is True
        assert ctx._agent_declared_complete is True
        ev = _last_downgraded_event(ctx)
        assert ev is not None, "应留下 downgraded=True 的 spec_rejected gate 事件"
        assert ev["token"] == "--dry"
        assert ev["streak"] == 3
        assert ev["downgraded"] is True

    def test_downgrade_clears_streak_restarts_from_one(self, monkeypatch):
        _reset_streak_cache()
        monkeypatch.setattr(se, "_flag_implemented", lambda token, repo_root: False)
        crit = [_make_flag_criterion("--dry")]
        ctx = _missing_ctx(crit)
        _run_complete(ctx)  # 1
        _run_complete(ctx)  # 2
        _run_complete(ctx)  # 3 → downgrade, 清零
        assert ctx._spec_rejects_by_token == {}
        r4 = _run_complete(ctx)  # 重新从 1 计
        assert not is_ok(r4), "清零后再缺席应从第 1 轮硬驳回"
        assert ctx._spec_rejects_by_token["--dry"] == 1

    def test_other_token_still_hard_blocked_after_one_downgraded(self, monkeypatch):
        _reset_streak_cache()
        monkeypatch.setattr(se, "_flag_implemented", lambda token, repo_root: False)
        crit_dry = [_make_flag_criterion("--dry")]
        crit_out = [_make_flag_criterion("--out")]
        # --dry 缺席，--out 落地 → --dry 连续 3 轮降级；--out 从未缺席
        ctx = _criteria_ctx(crit_dry + crit_out, "完成了，已落地 --out。",
                            [{"success": True, "tool_call": {
                                "name": "write_file",
                                "arguments": {"path": "/tmp/x.py",
                                              "content": "def run(): pass --out"}} }])
        r1 = _run_complete(ctx)
        assert not is_ok(r1)
        r2 = _run_complete(ctx)
        assert not is_ok(r2)
        r3 = _run_complete(ctx)
        assert is_ok(r3), "--dry 第 3 轮降级放行，--out 落地不阻断"
        assert ctx._spec_unverified is True
        # 此后 --dry 再缺席且 --out 也缺席 → --out 照旧硬驳（降级不连累其它 token）
        ctx2 = _criteria_ctx(crit_dry + crit_out, "完成了。",
                             [{"success": True, "tool_call": {
                                 "name": "write_file",
                                 "arguments": {"path": "/tmp/x.py",
                                               "content": "def run(): pass"}} }])
        r4 = _run_complete(ctx2)
        assert not is_ok(r4), "--out 缺席必须硬驳回，不因 --dry 曾降级而放行"
        assert "--out" in str(r4)

    def test_env_zero_no_downgrade_pure_hard_block(self, monkeypatch):
        monkeypatch.setattr(se, "_flag_implemented", lambda token, repo_root: False)
        old_env, old_cache = _set_streak_env("0")
        try:
            _reset_streak_cache()
            crit = [_make_flag_criterion("--dry")]
            ctx = _missing_ctx(crit)
            for _ in range(3):
                r = _run_complete(ctx)
                assert not is_ok(r), "env=0 回滚纯硬驳，不得降级"
            assert not getattr(ctx, "_spec_unverified", False), "不得打 _spec_unverified"
            assert _last_downgraded_event(ctx) is None, "不得留下 downgraded 事件"
        finally:
            _restore_streak_env(old_env, old_cache)


# ── 普通放行也清零连续计数（该 token 已通过）──────────────────────────────

class TestSpecPassClears:
    def test_pass_clears_streak_then_restarts(self, monkeypatch):
        _reset_streak_cache()
        monkeypatch.setattr(se, "_flag_implemented", lambda token, repo_root: False)
        crit = [_make_flag_criterion("--dry")]
        # 缺席 2 轮（计数 2），再落地 → 普通放行并清零
        ctx = _missing_ctx(crit)
        assert not is_ok(_run_complete(ctx))
        assert not is_ok(_run_complete(ctx))
        assert ctx._spec_rejects_by_token["--dry"] == 2
        ctx_pass = _criteria_ctx(crit, "完成了 --dry 只打印不执行。",
                                 [{"success": True, "tool_call": {
                                     "name": "write_file",
                                     "arguments": {"path": "/tmp/x.py",
                                                   "content": "def run(): pass --dry"}} }])
        r_pass = _run_complete(ctx_pass)
        assert is_ok(r_pass), "token 已落地不应阻断 complete"
        assert ctx_pass._spec_rejects_by_token == {}, "普通放行应清零该 token 连续计数"
        # 清零后再缺席 → 从 1 重新计，不立即降级
        ctx_again = _missing_ctx(crit)
        assert not is_ok(_run_complete(ctx_again))
        assert ctx_again._spec_rejects_by_token["--dry"] == 1


# ── 源码结构：三选项弹窗与双路径消费 ──────────────────────────────────────

class TestSourceStructure:
    def test_react_core_has_third_qc_option(self):
        text = REACT_CORE.read_text(encoding="utf-8")
        assert "PICK_ACTION_ACCEPT_PASS_SPEC" in text, "react_core 应挂「放行 spec 缺失」第 3 项"
        assert "放行 spec 缺失" in text, "react_core QC 弹窗应出现第 3 项选项文本"

    def test_chat_handler_consumes_accepted_pass_spec(self):
        text = CHAT_HANDLER.read_text(encoding="utf-8")
        assert "PICK_ACTION_ACCEPT_PASS_SPEC" in text, "chat_handler 应消费 accepted_pass_spec"
        assert "放行 spec 缺失（未验证标记）" in text


# ── 非交互自动续跑优先放行 spec 缺失 ──────────────────────────────────────

class TestNonInteractiveAutoContinue:
    def test_prefers_accepted_pass_spec(self):
        from cli.handlers.chat_handler import _non_interactive_auto_continue  # noqa: E402
        meta = {"verification_blocked_retries": 0}
        opts = [
            {"action": "accepted", "label": "继续修复验证"},
            {"action": "accepted_pass_spec", "label": "放行 spec 缺失（未验证标记）"},
            {"action": "rejected", "label": "就此收手"},
        ]
        auto, sel = _non_interactive_auto_continue(meta, opts)
        assert auto is True
        assert sel.action == "accepted_pass_spec"

    def test_falls_back_to_first_opt_without_pass_spec(self):
        from cli.handlers.chat_handler import _non_interactive_auto_continue  # noqa: E402
        meta = {"verification_blocked_retries": 0}
        opts = [{"action": "accepted", "label": "继续修复验证"}]
        auto, sel = _non_interactive_auto_continue(meta, opts)
        assert auto is True
        assert sel.action == "accepted"

    def test_retries_exhausted_no_auto(self):
        from cli.handlers.chat_handler import _non_interactive_auto_continue  # noqa: E402
        meta = {"verification_blocked_retries": 1}
        opts = [{"action": "accepted_pass_spec", "label": "放行 spec 缺失（未验证标记）"}]
        auto, sel = _non_interactive_auto_continue(meta, opts)
        assert auto is False
        assert sel is None

    def test_empty_opts_no_auto(self):
        from cli.handlers.chat_handler import _non_interactive_auto_continue  # noqa: E402
        meta = {"verification_blocked_retries": 0}
        auto, sel = _non_interactive_auto_continue(meta, [])
        assert auto is False
        assert sel is None
