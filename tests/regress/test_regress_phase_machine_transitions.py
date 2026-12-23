"""回归: 方案② phase 状态机 — 把 ~30 散点 exit_reason 收敛为声明式 phase 转移表。

守卫目标 (hermetic, 纯函数):
  1) next_phase: 空 reason → 原地停留 (防误杀合法的"原地再跑一轮")
  2) next_phase: 完成类 reason → wrapping (对齐 task_continuation._COMPLETED_EXIT_REASONS 单一来源)
  3) next_phase: 数据 grounding 门拒收 (data_reference_missing/missing_deliverable) → verifying
  4) next_phase: 未完成/暂停/错误类 reason → blocked (终态)
  5) next_phase: 未知非完成类 reason → blocked (兜底, 与 task_continuation 未完成语义一致)
  6) is_final_phase: 仅 blocked 是终态 (wrapping 非终态, 允许 LLM 最后一轮补答)
  7) initial_phase: 默认 exploring
  8) phase_sequence: 给定 reason 序列推演出 phase 序列 (纯函数)
  9) SubagentSession 默认 phase="exploring" + create() 不破坏 phase 默认
  10) SubagentSessionManager._save_session/_load_sessions 持久化 phase 字段 (round-trip)
"""
import json
import os

from core.multi_agent_v2.agents.subagent.phase_machine import (
    PHASE_EXPLORING, PHASE_PLANNING, PHASE_ACTING, PHASE_VERIFYING,
    PHASE_WRAPPING, PHASE_BLOCKED, FINAL_PHASES,
    next_phase, is_final_phase, initial_phase, phase_sequence,
)
from core.multi_agent_v2.agents.subagent.types import SubagentSession, AgentProfile
from core.memory.task_continuation import _COMPLETED_EXIT_REASONS


# ── next_phase: 空 / 完成类 ─────────────────────────────


def test_next_phase_empty_stays():
    """空 reason → 原地停留 (防误杀)。"""
    for cur in (PHASE_EXPLORING, PHASE_PLANNING, PHASE_ACTING, PHASE_VERIFYING, PHASE_WRAPPING, PHASE_BLOCKED):
        assert next_phase(cur, "") == cur, f"空 reason 须原地停留 (cur={cur})"
        assert next_phase(cur, None) == cur, "None reason 须原地停留"
        assert next_phase(cur, "   ") == cur, "纯空白 reason 须原地停留"


def test_next_phase_completion_class_goes_wrapping():
    """完成类 reason → wrapping (单一来源 task_continuation)。"""
    for reason in sorted(_COMPLETED_EXIT_REASONS):
        assert next_phase(PHASE_EXPLORING, reason) == PHASE_WRAPPING, \
            f"完成类 {reason} 须转 wrapping"
    # 已在 wrapping 则停留 (不弹回)
    for reason in sorted(_COMPLETED_EXIT_REASONS):
        assert next_phase(PHASE_WRAPPING, reason) == PHASE_WRAPPING, \
            f"wrapping + 完成类 {reason} 须停留 wrapping"


def test_next_phase_grounding_gate_to_verifying():
    """数据 grounding 门拒收 → verifying (需回验证)。"""
    assert next_phase(PHASE_EXPLORING, "data_reference_missing") == PHASE_VERIFYING
    assert next_phase(PHASE_EXPLORING, "missing_deliverable") == PHASE_VERIFYING
    # 其它 phase 触发也转 verifying (exit_reason 是全局信号)
    assert next_phase(PHASE_ACTING, "data_reference_missing") == PHASE_VERIFYING


def test_next_phase_blocked_class_to_blocked():
    """未完成/暂停/错误类 reason → blocked (终态)。"""
    blocked_reasons = [
        "agent_declared_blocked", "idle_round_limit", "no_progress_8_rounds",
        "user_aborted", "loop_detected", "round_limit",
        "llm_timeout", "llm_error", "llm_empty_response",
        "middleware_kill_llm", "middleware_kill_plan", "middleware_kill_tool",
        "production_gate_no_deliverable", "interrupted",
    ]
    for reason in blocked_reasons:
        for cur in (PHASE_EXPLORING, PHASE_PLANNING, PHASE_ACTING, PHASE_VERIFYING, PHASE_WRAPPING):
            assert next_phase(cur, reason) == PHASE_BLOCKED, \
                f"未完成类 {reason} (cur={cur}) 须转 blocked"


def test_next_phase_unknown_non_completion_falls_to_blocked():
    """兜底: 未知非完成类 reason → blocked (与 task_continuation 未完成语义一致)。"""
    assert next_phase(PHASE_EXPLORING, "some_brand_new_reason") == PHASE_BLOCKED
    assert next_phase(PHASE_ACTING, "totally_unexpected") == PHASE_BLOCKED
    # 完成类不走兜底 (在 task_continuation 单一来源里 → wrapping)
    assert next_phase(PHASE_EXPLORING, "plan_completed") == PHASE_WRAPPING


# ── 终态 / 初始 / 序列 ───────────────────────────────────


def test_is_final_phase_only_blocked():
    """仅 blocked 是终态; wrapping 非终态 (允许 LLM 最后一轮补答)。"""
    assert is_final_phase(PHASE_BLOCKED) is True
    for p in (PHASE_EXPLORING, PHASE_PLANNING, PHASE_ACTING, PHASE_VERIFYING, PHASE_WRAPPING):
        assert is_final_phase(p) is False, f"{p} 非终态"
    assert FINAL_PHASES == frozenset({PHASE_BLOCKED})


def test_initial_phase_is_exploring():
    assert initial_phase() == PHASE_EXPLORING


def test_phase_sequence_pure():
    """给定 reason 序列推演出 phase 序列 (纯函数, 供守卫断言)。"""
    seq = phase_sequence(
        ["data_reference_missing", "completed_with_answer", "llm_timeout"],
        start=PHASE_EXPLORING,
    )
    # start=exploring
    # + data_reference_missing → verifying
    # + completed_with_answer (完成类, cur=verifying 非 wrapping) → wrapping
    # + llm_timeout → blocked
    assert seq == [PHASE_EXPLORING, PHASE_VERIFYING, PHASE_WRAPPING, PHASE_BLOCKED], \
        f"phase 序列推演不符: {seq}"


def test_phase_sequence_empty_returns_start():
    """空 reason 序列 → 仅 [start]。"""
    assert phase_sequence([], start=PHASE_PLANNING) == [PHASE_PLANNING]


# ── SubagentSession 默认 phase + 持久化 round-trip ─────────


def test_subagent_session_default_phase_exploring():
    """SubagentSession 默认 phase='exploring'; create() 不破坏 phase 默认。"""
    s = SubagentSession.create("parent-x", AgentProfile.EXPLORE, "test task")
    assert s.phase == PHASE_EXPLORING, "create() 后 phase 须默认 exploring"
    # 字段可写
    s.phase = PHASE_BLOCKED
    assert s.phase == PHASE_BLOCKED


def test_subagent_session_save_load_persists_phase(tmp_path, monkeypatch):
    """_save_session/_load_sessions 持久化 phase 字段 (round-trip)。"""
    from core.multi_agent_v2.agents.subagent import types as _types

    # 重定向存储目录到 tmp_path (hermetic, 不碰 ~/.xiaolei)。
    # 注意: 原 _get_storage_dir 会 os.makedirs, patch 后须自行建目录。
    storage = tmp_path / "subagent_sessions"
    storage.mkdir(parents=True)
    monkeypatch.setattr(
        _types.SubagentSessionManager, "_get_storage_dir",
        lambda self: str(storage),
    )

    mgr = _types.SubagentSessionManager()
    # 创建一个 phase 非默认的会话
    s = mgr.create("parent-y", AgentProfile.BUILD, "build task")
    s.phase = PHASE_BLOCKED
    s.state = "error"
    mgr._save_session(s)

    # 新 manager 从盘恢复
    mgr2 = _types.SubagentSessionManager()
    mgr2._load_sessions()
    restored = mgr2.get(s.session_id)
    assert restored is not None, "round-trip 后会话须能恢复"
    assert restored.phase == PHASE_BLOCKED, "phase 字段须随 JSON 持久化恢复"
    assert restored.state == "error"


def test_save_session_includes_phase_key(tmp_path, monkeypatch):
    """_save_session 写出的 JSON 显式含 'phase' 键 (字段契约)。"""
    from core.multi_agent_v2.agents.subagent import types as _types

    storage = tmp_path / "subagent_sessions"
    storage.mkdir(parents=True)
    monkeypatch.setattr(
        _types.SubagentSessionManager, "_get_storage_dir",
        lambda self: str(storage),
    )
    mgr = _types.SubagentSessionManager()
    s = mgr.create("parent-z", AgentProfile.GENERAL, "general task")
    s.phase = PHASE_WRAPPING
    mgr._save_session(s)

    path = storage / f"{s.session_id}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "phase" in data, "JSON 须显式含 phase 键"
    assert data["phase"] == PHASE_WRAPPING
