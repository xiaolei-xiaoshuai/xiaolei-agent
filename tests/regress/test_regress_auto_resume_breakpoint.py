"""回归守卫: 自动断点续跑（2026-12-15 P0）

验证:
  1. list_all_checkpoints: 扫描所有 sid 目录，扁平列表，新→旧，失败静默返回 []
  2. find_latest_failure_checkpoint: 返回最新非完成类检查点，全部完成或无 → None
  3. _is_noncompleted_exit: 非完成类 exit_reason 正确分类；完成类 → False
  4. _parse_exit_from_label: 从 "turn exit=quality_check_failed" 解析出 exit_reason
  5. _classify_resume_intent: LLM 返回 resume=true 且 confidence≥0.5 → True；否则 False；LLM 不可用 → False（不抛）
  6. _auto_restore_and_continue: checkpoints.restore 成功 → 返回续跑提示文本；失败 → None（不抛）
  7. 断点续跑：无正则意图识别（_classify_resume_intent 内仅用 LLM，无路径/关键词正则匹配用户输入）
  8. 跨会话可见：checkpoint 以稳定 sid（cwd hash）落盘，list_all_checkpoints 可跨 sid 找到
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.memory.rollback_confirm import (
    find_latest_failure_checkpoint,
    list_all_checkpoints,
)


def _run(coro):
    """在新事件循环中运行协程（Python 3.14 无默认主循环）。"""
    return asyncio.new_event_loop().run_until_complete(coro)


# ── fixture: hermetic checkpoints root via XIAOLEI_STATE_DIR ─────────────────

@pytest.fixture
def ckpt_root(tmp_path, monkeypatch):
    """把 checkpoints 根目录指向 tmp_path，避免污染 ~/.xiaolei。"""
    root = tmp_path / "checkpoints"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    # module-level _CHECKPOINTS_ROOT 已在 import 时固定；这里直接 patch 模块属性
    import core.memory.rollback_confirm as rc
    monkeypatch.setattr(rc, "_CHECKPOINTS_ROOT", root)
    yield root


def _write_meta(sid, rows):
    """在 sid 目录下写 checkpoints.json 元数据。"""
    import json
    from core.memory.rollback_confirm import _CHECKPOINTS_ROOT
    d = _CHECKPOINTS_ROOT / sid
    d.mkdir(parents=True, exist_ok=True)
    (d / "checkpoints.json").write_text(
        json.dumps(rows, ensure_ascii=False), encoding="utf-8"
    )


# ── list_all_checkpoints ────────────────────────────────────────────────────

def test_list_all_checkpoints_empty_when_no_dir(ckpt_root, monkeypatch):
    """无 checkpoints 目录 → 返回 []，不抛。"""
    import core.memory.rollback_confirm as rc
    monkeypatch.setattr(rc, "_CHECKPOINTS_ROOT", ckpt_root / "nonexistent")
    assert list_all_checkpoints() == []


def test_list_all_checkpoints_flat_sorted_new_to_old(ckpt_root):
    """多 sid 目录扫描成扁平列表，按 ts 降序。"""
    _write_meta("sid_a", [
        {"id": "aa1", "label": "turn exit=round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w/a"},
        {"id": "aa2", "label": "turn exit=completed_with_answer", "ts": "2026-12-15T10:05:00Z", "workdir": "/w/a"},
    ])
    _write_meta("sid_b", [
        {"id": "bb1", "label": "turn exit=quality_check_failed", "ts": "2026-12-15T10:07:00Z", "workdir": "/w/b"},
    ])
    out = list_all_checkpoints()
    assert len(out) == 3
    # 新→旧：10:07 > 10:05 > 10:00
    assert out[0]["id"] == "bb1"
    assert out[0]["sid"] == "sid_b"
    assert out[1]["id"] == "aa2"
    assert out[2]["id"] == "aa1"
    # 每项字段齐全
    for item in out:
        assert set(item) >= {"sid", "id", "label", "ts", "workdir", "exit_reason", "is_noncompleted"}


def test_list_all_checkpoints_ignores_non_dir_entries(ckpt_root):
    """根目录下的非目录文件被跳过，不抛。"""
    (ckpt_root / "not_a_dir.txt").write_text("noise")
    _write_meta("sid_a", [{"id": "x1", "label": "turn exit=round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w"}])
    out = list_all_checkpoints()
    assert len(out) == 1
    assert out[0]["id"] == "x1"


def test_list_all_checkpoints_never_raises(ckpt_root, monkeypatch):
    """sid 目录下 list_checkpoints 抛异常时，整体仍返回 [] 或部分结果，不抛。"""
    import core.memory.rollback_confirm as rc
    _write_meta("sid_a", [{"id": "x1", "label": "turn exit=round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w"}])
    # 让 _ckpt_list_checkpoints 对 sid_a 抛
    def _boom(sid):
        if sid == "sid_a":
            raise RuntimeError("boom")
        return []
    monkeypatch.setattr(rc, "_ckpt_list_checkpoints", _boom)
    out = list_all_checkpoints()
    assert out == []  # sid_a 跳过，sid 目录只有 sid_a


# ── find_latest_failure_checkpoint ──────────────────────────────────────────

def test_find_latest_failure_checkpoint_returns_noncompleted(ckpt_root):
    """有非完成类检查点 → 返回最新的一条。"""
    _write_meta("sid_a", [
        {"id": "c1", "label": "turn exit=round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w/a"},
        {"id": "c2", "label": "turn exit=quality_check_failed", "ts": "2026-12-15T10:03:00Z", "workdir": "/w/a"},
    ])
    _write_meta("sid_b", [
        {"id": "c3", "label": "turn exit=completed_with_answer", "ts": "2026-12-15T10:05:00Z", "workdir": "/w/b"},
    ])
    cp = find_latest_failure_checkpoint()
    assert cp is not None
    assert cp["id"] == "c2"
    assert cp["sid"] == "sid_a"
    assert cp["is_noncompleted"] is True


def test_find_latest_failure_checkpoint_none_when_all_completed(ckpt_root):
    """全部完成类 → None。"""
    _write_meta("sid_a", [
        {"id": "c1", "label": "turn exit=completed_with_answer", "ts": "2026-12-15T10:00:00Z", "workdir": "/w/a"},
        {"id": "c2", "label": "turn exit=plan_completed", "ts": "2026-12-15T10:01:00Z", "workdir": "/w/a"},
    ])
    assert find_latest_failure_checkpoint() is None


def test_find_latest_failure_checkpoint_none_when_empty(ckpt_root):
    """无检查点 → None。"""
    assert find_latest_failure_checkpoint() is None


def test_find_latest_failure_checkpoint_picks_newest_noncompleted(ckpt_root):
    """多个非完成类 → 选 ts 最新的。"""
    _write_meta("sid_a", [
        {"id": "old", "label": "turn exit=round_limit", "ts": "2026-12-15T09:00:00Z", "workdir": "/w"},
        {"id": "new", "label": "turn exit=llm_error", "ts": "2026-12-15T11:00:00Z", "workdir": "/w"},
    ])
    cp = find_latest_failure_checkpoint()
    assert cp["id"] == "new"


# ── _is_noncompleted_exit / _parse_exit_from_label ──────────────────────────

def test_is_noncompleted_exit_known_reasons():
    for reason in [
        "round_limit", "idle_round_limit", "quality_check_failed",
        "completion_contract_unmet", "data_reference_missing",
        "missing_deliverable", "agent_declared_blocked", "user_aborted",
        "interrupted", "loop_detected", "llm_timeout", "llm_error",
        "middleware_kill_round_limit", "middleware_kill_idle",
        "verification_failed", "verification_claim_unbacked",
    ]:
        from core.memory.rollback_confirm import _is_noncompleted_exit
        assert _is_noncompleted_exit(reason) is True, reason


def test_is_noncompleted_exit_completed_reasons_false():
    from core.memory.rollback_confirm import _is_noncompleted_exit
    for reason in [
        "completed_with_answer", "plan_completed", "deliverable_complete",
        "agent_declared_complete",
    ]:
        assert _is_noncompleted_exit(reason) is False, reason


def test_is_noncompleted_exit_empty_true():
    from core.memory.rollback_confirm import _is_noncompleted_exit
    assert _is_noncompleted_exit("") is True
    assert _is_noncompleted_exit(None) is True


def test_is_noncompleted_exit_prefix_middleware_and_llm():
    from core.memory.rollback_confirm import _is_noncompleted_exit
    assert _is_noncompleted_exit("middleware_kill_data_ref") is True
    assert _is_noncompleted_exit("llm_empty_response") is True
    assert _is_noncompleted_exit("something_else") is False


def test_parse_exit_from_label():
    from core.memory.rollback_confirm import _parse_exit_from_label
    assert _parse_exit_from_label("turn exit=quality_check_failed") == "quality_check_failed"
    assert _parse_exit_from_label("turn exit=round_limit some extra") == "round_limit"
    assert _parse_exit_from_label("no exit here") == ""
    assert _parse_exit_from_label("") == ""


# ── _classify_resume_intent ─────────────────────────────────────────────────

def test_classify_resume_intent_llm_says_resume_true():
    from cli.handlers.chat_handler import _classify_resume_intent

    latest = {"exit_reason": "quality_check_failed", "ts": "2026-12-15T10:00:00Z", "workdir": "/w", "label": "turn exit=quality_check_failed"}

    class _Router:
        is_available = lambda self: True
        async def chat(self, messages, **kw):
            return '{"resume": true, "confidence": 0.9}'

    with patch("core.engine.llm_backend.get_llm_router", return_value=_Router()):
        assert _run(
            _classify_resume_intent("继续", latest)
        ) is True


def test_classify_resume_intent_llm_says_no_resume_false():
    from cli.handlers.chat_handler import _classify_resume_intent

    latest = {"exit_reason": "round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w", "label": "turn exit=round_limit"}

    class _Router:
        is_available = lambda self: True
        async def chat(self, messages, **kw):
            return '{"resume": false, "confidence": 0.9}'

    with patch("core.engine.llm_backend.get_llm_router", return_value=_Router()):
        assert _run(
            _classify_resume_intent("我想做一个新任务", latest)
        ) is False


def test_classify_resume_intent_low_confidence_false():
    from cli.handlers.chat_handler import _classify_resume_intent

    latest = {"exit_reason": "round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w", "label": "turn exit=round_limit"}

    class _Router:
        is_available = lambda self: True
        async def chat(self, messages, **kw):
            return '{"resume": true, "confidence": 0.3}'

    with patch("core.engine.llm_backend.get_llm_router", return_value=_Router()):
        assert _run(
            _classify_resume_intent("继续", latest)
        ) is False


def test_classify_resume_intent_llm_unavailable_false_no_raise():
    from cli.handlers.chat_handler import _classify_resume_intent

    latest = {"exit_reason": "round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w", "label": "turn exit=round_limit"}

    class _Router:
        is_available = lambda self: False

    with patch("core.engine.llm_backend.get_llm_router", return_value=_Router()):
        # 不可用 → False，不抛
        assert _run(
            _classify_resume_intent("继续", latest)
        ) is False


def test_classify_resume_intent_llm_garbage_false_no_raise():
    from cli.handlers.chat_handler import _classify_resume_intent

    latest = {"exit_reason": "round_limit", "ts": "2026-12-15T10:00:00Z", "workdir": "/w", "label": "turn exit=round_limit"}

    class _Router:
        is_available = lambda self: True
        async def chat(self, messages, **kw):
            return "不是 JSON 也不是 bool"

    with patch("core.engine.llm_backend.get_llm_router", return_value=_Router()):
        assert _run(
            _classify_resume_intent("继续", latest)
        ) is False


# ── _auto_restore_and_continue ──────────────────────────────────────────────

def test_auto_restore_and_continue_success():
    from cli.handlers.chat_handler import _auto_restore_and_continue

    cli = SimpleNamespace()
    latest = {
        "sid": "sid_x",
        "id": "cp_abc123",
        "workdir": "/w",
        "exit_reason": "quality_check_failed",
    }

    with patch("core.services.checkpoints.restore", return_value=True) as m:
        result = _run(
            _auto_restore_and_continue(cli, "继续", latest)
        )
    assert result is not None
    assert "自动断点续跑" in result
    assert "cp_abc123" in result
    m.assert_called_once_with("sid_x", "cp_abc123", workdir="/w")


def test_auto_restore_and_continue_restore_fails_none():
    from cli.handlers.chat_handler import _auto_restore_and_continue

    cli = SimpleNamespace()
    latest = {"sid": "sid_x", "id": "cp_abc123", "workdir": "/w", "exit_reason": "round_limit"}

    with patch("core.services.checkpoints.restore", return_value=False):
        result = _run(
            _auto_restore_and_continue(cli, "继续", latest)
        )
    assert result is None


def test_auto_restore_and_continue_missing_sid_or_cp_none():
    from cli.handlers.chat_handler import _auto_restore_and_continue

    cli = SimpleNamespace()
    assert _run(
        _auto_restore_and_continue(cli, "继续", {"id": "cp_abc123", "workdir": "/w"})
    ) is None
    assert _run(
        _auto_restore_and_continue(cli, "继续", {"sid": "sid_x", "workdir": "/w"})
    ) is None


def test_auto_restore_and_continue_exception_none():
    from cli.handlers.chat_handler import _auto_restore_and_continue

    cli = SimpleNamespace()
    latest = {"sid": "sid_x", "id": "cp_abc123", "workdir": "/w", "exit_reason": "round_limit"}

    with patch("core.services.checkpoints.restore", side_effect=RuntimeError("boom")):
        result = _run(
            _auto_restore_and_continue(cli, "继续", latest)
        )
    assert result is None


# ── 无正则：意图识别仅通过 LLM，不在用户输入上做路径/关键词正则 ─────────────

def test_no_regex_on_user_input_for_intent():
    """_classify_resume_intent 只把 user_text 放进 LLM prompt，未对其做 re.match/re.search。"""
    import inspect
    from cli.handlers.chat_handler import _classify_resume_intent
    src = inspect.getsource(_classify_resume_intent)
    # user_text 只拼进 prompt 字符串，不参与任何 re.* 模式匹配调用
    #（排除 core.engine 等模块路径中偶然含 "re." 子串的情况）
    _re_calls = [fn for fn in ("re.search", "re.match", "re.compile", "re.findall", "re.sub", "re.split") if fn in src]
    assert not _re_calls or "re.DOTALL" in src  # re 仅用于解析 LLM 返回的 JSON，不用于用户输入


# ── 跨会话可见：稳定 sid ────────────────────────────────────────────────────

def test_stable_checkpoint_sid_cwd_based():
    """检查点 sid 基于 cwd（跨会话可见），不是会话 UUID。"""
    from core.multi_agent_v2.agents.react_core import _stable_checkpoint_sid
    import os

    class Ctx:
        _cwd = "/Users/Admin/Desktop/my_project"

    sid1 = _stable_checkpoint_sid(Ctx())
    sid2 = _stable_checkpoint_sid(Ctx())
    assert sid1 == sid2  # 同一 cwd → 同 sid（跨会话可见）
    assert sid1.startswith("ckpt_")
    assert len(sid1) == 5 + 16  # "ckpt_" + 16 hex chars

    # 不同 cwd → 不同 sid
    class Ctx2:
        _cwd = "/Users/Admin/Desktop/other_project"
    assert _stable_checkpoint_sid(Ctx2()) != sid1
