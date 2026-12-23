"""2026-11-30 `waiting_for_user` 真实场景端到端测试。

覆盖完整「等待 → 用户确认 → 续驱动 → 任务完成」闭环：

1. 内层 ReAct 返回等待态结果（success=False + answer 以「需要您的确认」开头
   或 clarification_options 非空）；
2. 外层循环 run_iteration 定标 exit_reason="waiting_for_user"，done 保持 False，
   卡死计数清零（不被误判 task_stuck）；
3. 完成门 _postcondition_gate 在等待态下直接返回 waiting_for_user_preserved，
   不清空 final_answer；
4. 用户操作完成后（latest_user_reply 附注），重新驱动同一任务，内层按
   回复结论行动，任务成功收尾（exit_reason="all_done"）。
"""

import asyncio
import sys
import types

sys.path.insert(0, "/Volumes/应用及项目扩展/小雷版agent")

from core.multi_agent_v2.agents.loop_manager import (
    LoopManager,
    _is_waiting_handoff,
)
from core.multi_agent_v2.agents.react_core import (
    _is_waiting_state,
    _postcondition_gate,
)


# ---------------------------------------------------------------------------
# 模拟 RunContext（仅暴露被访问属性）
# ---------------------------------------------------------------------------
def _mk_ctx(interrupted=False, final_answer="", clarification_options=None,
            react_depth=5):
    return types.SimpleNamespace(
        interrupted=interrupted,
        final_answer=final_answer,
        clarification_options=clarification_options,
        plan=[],
        react_depth=react_depth,
        tool_results=[],
        _agent_declared_complete=False,
        _verification_blocked=False,
        _written_files=[],
    )


# ---------------------------------------------------------------------------
# 场景 A：完成门在等待态下保护 final_answer，不拦截
# ---------------------------------------------------------------------------
def test_completion_gate_preserves_waiting_state():
    """等待态下，_postcondition_gate 不清空 final_answer，直接放行。"""
    ctx = _mk_ctx(
        interrupted=True,
        final_answer="需要您的确认：\n\n请在网站完成注册后告诉我",
        clarification_options=[{"label": "已完成，继续", "action": "accepted"}],
    )
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is False
    assert reason == "waiting_for_user_preserved"
    assert ctx.final_answer.startswith("需要您的确认")
    assert ctx.clarification_options is not None


def test_completion_gate_preserves_prefix_only_waiting():
    """只有正文前缀（无 options）的等待态也必须被保留。"""
    ctx = _mk_ctx(
        interrupted=True,
        final_answer="需要您的确认：\n\n请输入邮箱验证码",
        clarification_options=None,
    )
    should_continue, reason = _postcondition_gate(ctx)
    assert should_continue is False
    assert reason == "waiting_for_user_preserved"
    assert ctx.final_answer.startswith("需要您的确认")


def test_is_waiting_state_detects_both_signals():
    """_is_waiting_state 应同时识别 options 信号和前缀信号。"""
    ctx_opts = _mk_ctx(interrupted=True,
                       clarification_options=[{"label": "x", "action": "y"}])
    assert _is_waiting_state(ctx_opts) is True

    ctx_prefix = _mk_ctx(interrupted=True,
                         final_answer="需要您的确认：\n\n某事",
                         clarification_options=None)
    assert _is_waiting_state(ctx_prefix) is True

    ctx_not = _mk_ctx(interrupted=False,
                      final_answer="需要您的确认：\n\n某事")
    assert _is_waiting_state(ctx_not) is False


# ---------------------------------------------------------------------------
# 场景 B：外层循环——等待不是失败，不计卡死，done 保持 False
# ---------------------------------------------------------------------------
def _waiting_result():
    return {
        "success": False,
        "answer": "需要您的确认：\n\n请在网站完成注册后告诉我",
        "clarification_options": [
            {"label": "已完成，继续", "action": "accepted"},
            {"label": "取消任务", "action": "rejected"},
        ],
    }


def _success_result():
    return {"success": True, "answer": "注册已完成，API Key 已写入配置文件。"}


def test_outer_loop_waiting_not_stuck_not_done():
    """等待任务不计卡死，done 保持 False，exit_reason=waiting_for_user。"""
    m = LoopManager("u1", "s1")
    m.start_loop(["注册APIKey"], [], max_iterations=10)
    m._stuck[0] = 2  # 已有 2 连败，再来一轮普通失败就会拉 task_stuck

    out = asyncio.run(m.run_iteration(lambda desc: _waiting_result()))

    assert out["exit_reason"] == "waiting_for_user"
    assert out["waiting"] is True
    assert out["waiting_task"] == "注册APIKey"
    assert m.done is False
    assert m.tasks[0]["done"] is False
    assert m.tasks[0]["waiting"] is True
    # 等待不计卡死：计数清零（不是 2→3 拉闸）
    assert m._stuck[0] == 0


def test_outer_loop_waiting_beats_stuck():
    """即便另一任务已触发卡死阈值，等待任务仍优先定标 waiting_for_user。"""
    m = LoopManager("u1", "s1")
    m.start_loop(["等用户", "普通任务"], [], max_iterations=10)
    m._stuck = {0: 2, 1: 2}  # 两个任务都只差一轮就拉闸

    def mixed(desc):
        if desc == "等用户":
            return _waiting_result()
        return _success_result()

    out = asyncio.run(m.run_iteration(mixed))

    assert out["exit_reason"] == "waiting_for_user"
    assert m.done is False


# ---------------------------------------------------------------------------
# 场景 C：用户确认后续驱动，任务继续完成（完整闭环）
# ---------------------------------------------------------------------------
def test_user_confirmation_resumes_and_completes():
    """等待 → 用户确认 → 重新驱动 → 任务成功，完整闭环。"""
    m = LoopManager("u1", "s1")
    m.start_loop(["注册APIKey"], [], max_iterations=10)

    # 第一轮：等待用户确认
    out1 = asyncio.run(m.run_iteration(lambda desc: _waiting_result()))
    assert out1["exit_reason"] == "waiting_for_user"
    assert m.done is False

    # 用户完成操作（-c / tick / /goal add 重新驱动，带 latest_user_reply）
    m.latest_user_reply = "已在网站完成注册，API Key 已获取"
    out2 = asyncio.run(m.run_iteration(lambda desc: _success_result()))

    assert out2["exit_reason"] == "all_done"
    assert m.done is True
    assert m.tasks[0]["done"] is True


def test_waiting_resumable_after_multiple_rounds():
    """多轮等待后续驱动，不累积卡死计数。"""
    m = LoopManager("u1", "s1")
    m.start_loop(["要凭证"], [], max_iterations=10)

    # 连续 3 轮等待，都不应拉 card 死
    for _ in range(3):
        out = asyncio.run(m.run_iteration(lambda desc: _waiting_result()))
        assert out["exit_reason"] == "waiting_for_user"
        assert m.done is False

    assert m._stuck[0] == 0

    # 用户提供凭证后，任务完成
    m.latest_user_reply = "凭证是 sk-123456"
    out = asyncio.run(m.run_iteration(lambda desc: _success_result()))
    assert out["exit_reason"] == "all_done"
    assert m.done is True


# ---------------------------------------------------------------------------
# 场景 D：_is_waiting_handoff 识别两类交接信号
# ---------------------------------------------------------------------------
def test_is_waiting_handoff_structured_options():
    assert _is_waiting_handoff(
        {"success": False, "clarification_options": [{"label": "a", "action": "x"}]}
    ) is True


def test_is_waiting_handoff_prefix_only():
    """编号行不足 2 条时 clarification_options 未置位，前缀仍在。"""
    assert _is_waiting_handoff(
        {"success": False, "answer": "需要您的确认：\n\n请给我凭证"}
    ) is True


def test_is_waiting_handoff_not_waiting():
    assert _is_waiting_handoff({"success": True, "answer": "ok"}) is False
    assert _is_waiting_handoff({"success": False, "answer": "boom"}) is False
    assert _is_waiting_handoff(None) is False


if __name__ == "__main__":
    # 允许直接 python 运行，方便快速验证
    import traceback

    tests = [
        test_completion_gate_preserves_waiting_state,
        test_completion_gate_preserves_prefix_only_waiting,
        test_is_waiting_state_detects_both_signals,
        test_outer_loop_waiting_not_stuck_not_done,
        test_outer_loop_waiting_beats_stuck,
        test_user_confirmation_resumes_and_completes,
        test_waiting_resumable_after_multiple_rounds,
        test_is_waiting_handoff_structured_options,
        test_is_waiting_handoff_prefix_only,
        test_is_waiting_handoff_not_waiting,
    ]
    passed = failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS {t.__name__}")
            passed += 1
        except Exception as e:
            print(f"FAIL {t.__name__}: {e}")
            traceback.print_exc()
            failed += 1
    print(f"\n{passed} passed, {failed} failed, {len(tests)} total")
    sys.exit(1 if failed else 0)
