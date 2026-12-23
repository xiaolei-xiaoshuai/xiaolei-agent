"""回归守卫: 方案 A —— 取消 15 步硬上限, goal-round 续轮有界续跑 (2026-11-18).

背景 (`Hermes执行记录/2026-11-18-任务结束路径全量清单与round-limit取消分析.md`):
terminal-bench 任务在 15 轮被 `round_limit` 判死, 但交付物还在推进中。方案 A:
  1. max_iterations 三处来源抬到 50 (RunContext 默认 / 子代理 / per-goal 提升);
  2. 新增 `_goal_round_active(ctx)` —— 轮次到顶但续轮仍活着时, 允许**有界**续跑
     (最多 +_GOAL_ROUND_MAX_EXTENSION 轮), 只有续轮推不动才走 round_limit。

关键实现约束 (本文件钉住): 报告字面只说"给 post-loop 的 round_limit 判定加 guard",
但主循环在 L6987 就因 `react_depth >= max_iterations` 退出了, `on_llm_invoke`
也在 L3796 提前 return —— 只在 post-loop 加 guard 是 no-op 且会让 exit_reason
空着。所以 guard 必须同时接到: 主循环条件 / on_llm_invoke / 深度闸 / post-loop。

红线: 续轮必须有硬顶 (`_GOAL_ROUND_MAX_EXTENSION`), 不能无限跑;
`_result_success` 对 round_limit + 空正文仍必须判 False (防假完成)。
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.agents.react_core as rc  # noqa: E402


def _ctx(depth=50, base=50, **kw):
    d = {
        "interrupted": False,
        "final_answer": None,
        "max_iterations": base,
        "react_depth": depth,
        "_pending_reply": "",
    }
    d.update(kw)
    return SimpleNamespace(**d)


def _active(monkeypatch, *, production=True, deliverable=False, acceptable=False):
    monkeypatch.setattr(rc, "_p03_production_flag", lambda ctx: production)
    monkeypatch.setattr(rc, "_has_real_deliverable", lambda ctx: deliverable)
    monkeypatch.setattr(rc, "_text_answer_acceptable", lambda ctx, text: acceptable)


def test_goal_round_active_true_at_cap_with_unmet_deliverable(monkeypatch):
    """产出型 + 无交付物 + 正文不算答案 + 未超硬顶 → 续轮活着。"""
    _active(monkeypatch)
    assert rc._goal_round_active(_ctx(depth=50, base=50)) is True
    assert rc._goal_round_active(_ctx(depth=59, base=50)) is True


def test_goal_round_active_bounded_hard_cap(monkeypatch):
    """超过 max_iterations + 硬顶 → 一律不再续, 杜绝无限跑。"""
    _active(monkeypatch)
    ext = rc._GOAL_ROUND_MAX_EXTENSION
    assert ext > 0
    assert rc._goal_round_active(_ctx(depth=50 + ext, base=50)) is False
    assert rc._goal_round_active(_ctx(depth=50 + ext + 5, base=50)) is False


def test_goal_round_active_false_for_non_production(monkeypatch):
    """非产出型任务不续轮 —— 文本即完成, 没有要追的交付物。"""
    _active(monkeypatch, production=False)
    assert rc._goal_round_active(_ctx(depth=50, base=50)) is False


def test_goal_round_active_false_when_deliverable_or_answer(monkeypatch):
    """已有交付物 / 正文已可接受 → 目标达成, 不该续轮。"""
    _active(monkeypatch, deliverable=True)
    assert rc._goal_round_active(_ctx(depth=50, base=50)) is False
    _active(monkeypatch, deliverable=False, acceptable=True)
    assert rc._goal_round_active(_ctx(depth=50, base=50)) is False


def test_goal_round_active_false_when_interrupted_or_answered(monkeypatch):
    """被中断 / 已有 final_answer → 不续轮。"""
    _active(monkeypatch)
    assert rc._goal_round_active(_ctx(depth=50, base=50, interrupted=True)) is False
    assert rc._goal_round_active(_ctx(depth=50, base=50, final_answer="done")) is False


def test_goal_round_active_false_when_verified(monkeypatch):
    """_deliverable_verified 任一为真 → 不续轮。"""
    _active(monkeypatch)
    assert rc._goal_round_active(
        _ctx(depth=50, base=50, _deliverable_verified=True)) is False


def test_goal_round_active_never_throws_on_weird_ctx(monkeypatch):
    """残缺 ctx 不炸 —— 主循环每一轮都会调它, 异常必须退 False。"""
    assert rc._goal_round_active(None) is False
    assert rc._goal_round_active(SimpleNamespace()) is False


def test_result_success_still_false_for_round_limit():
    """红线: round_limit + 空正文绝不算成功 (防止 guard 引出假完成)。"""
    assert rc._result_success("", "round_limit") is False
    assert rc._result_success("some answer", "round_limit") is False


_SRC = (PROJECT_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text()


def test_source_guard_wired_into_all_cap_checks():
    """guard 必须接在四处上限判定 —— 只改 post-loop 是 no-op。"""
    # 主循环退出条件 (L6987)
    assert "ctx.react_depth < ctx.max_iterations or _goal_round_active(ctx)" in _SRC
    # on_llm_invoke 提前 return (L3796)
    assert ("ctx.react_depth >= ctx.max_iterations and not _goal_round_active(ctx)"
            in _SRC)
    # post-loop round_limit 归因 (L7849) — double-quote string literal in source
    assert ("and not _goal_round_active(ctx)\n        and not getattr(ctx, \"exit_reason\", \"\")"
            in _SRC)
    # 深度闸跟着有界上限抬, 否则续一轮就被 ReActDepthMiddleware 掐死
    assert "max_depth = max(30, ctx.max_iterations + _GOAL_ROUND_MAX_EXTENSION)" in _SRC


def test_source_guard_max_iterations_bumped_to_50():
    """三处 max_iterations 来源抬到 50 (RunContext 默认 / 子代理 / per-goal)。"""
    mw = (PROJECT_ROOT / "core" / "multi_agent_v2" / "agents" / "middleware.py").read_text()
    sp = (PROJECT_ROOT / "core" / "multi_agent_v2" / "agents" / "subagent" / "spawn.py").read_text()
    assert "max_iterations: int = 50" in mw
    assert "_MAX_SUBAGENT_ROUNDS = 50" in sp
    # 2026-11-30 T3: 谜题任务同样抬轮次上限 → 第三处。
    assert _SRC.count("ctx.max_iterations = max(ctx.max_iterations, 50)") == 3
