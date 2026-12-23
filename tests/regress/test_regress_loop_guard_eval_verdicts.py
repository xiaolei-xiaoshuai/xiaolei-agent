"""回归守卫: 「事实锚定」循环守卫的**效果评估harness**钉住 (2026-10-19)。

本文件不是重测中间件行为 (那由 `test_regress_fact_anchored_loop_guard.py` 守),
而是钉住 `scripts/eval_loop_guard_fact_anchored.py` 这份对比回放 harness 的**判定
结论**——防止 harness 本身 bit-rot (场景构造/驱动顺序被改坏后静默给出假结论)。

harness 用真实 `LoopDetectionMiddleware.on_plan_check(ctx)` 驱动两次事故的工具调用
序列 (事故1 百度热搜写循环 / 事故2 claude-code 读循环 + 对照变体), 输出"第几步硬杀"。
改前/改后对照用 `python scripts/eval_loop_guard_fact_anchored.py --compare-vs-head`
(git worktree 建 HEAD 旧树, 子进程跑同一脚本)。

此处断言的是**改后 (事实锚定)** 的预期判决:
  · 事故1 合法进展 (内容在变) → 不杀;
  · 事故1 对照 (内容完全相同) → 杀;
  · 事故2 穿插读别的文件 → 不杀; 纯同文件占位读 → 杀; 真实内容读 → 不杀;
  · 目录探查输出变化 → 不告警; 输出完全相同 → 告警;
  · 红线探针: 同目录输出全同且计数一次性跨线 → 仍硬杀 (Layer 6b 红线未松);
  · 红线探针: 两文件交替全占位读 (世界没变) → 仍硬杀
    (2026-10-19 效果评估收窄修复: 曾一度被 distinct>=2 降级放过)。
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tests.eval_loop_guard_fact_anchored import run_all  # noqa: E402


@pytest.fixture(scope="module")
def verdicts():
    return run_all()


# ── 事故1: 写循环 ──────────────────────────────────────────────────────────
def test_accident1_legit_progress_not_killed(verdicts):
    r = verdicts["middleware_scenarios"]["accident1_legit_progress"]
    assert r["kill_step"] is None, (
        f"百度热搜事故回归: '内容在变'的重复写被硬杀于第 {r['kill_step']} 步")
    assert "write_file 写入" not in r["last_error"]


def test_accident1_control_same_content_still_killed(verdicts):
    r = verdicts["middleware_scenarios"]["accident1_control_same_content"]
    assert r["kill_step"] == 10, f"连续写同内容必须硬杀 (实际 {r['kill_step']})"
    assert "未变" in r["last_error"]


# ── 事故2: 读循环 ──────────────────────────────────────────────────────────
def test_accident2_interleaved_not_killed(verdicts):
    r = verdicts["middleware_scenarios"]["accident2_legit_interleaved"]
    assert r["kill_step"] is None, (
        f"claude-code 事故回归: 穿插读别的文件仍被硬杀于第 {r['kill_step']} 步")


def test_accident2_pure_placeholder_still_killed(verdicts):
    """红线不变: 连续无进展占位读必须硬杀。

    迁移 (2026-10-21 双计修复): 旧实现的待执行 pending 扫描和结果扫描会给
    **同一次读**各 +1 (一次读记 2), 所以第 3 步就撞 hard@5; 修好后一次读恰好
    记 1 → 硬杀点回到 hard@5 的语义位置 = 第 5 步。断言"是否硬杀"不变, 只把
    步数改成真·第 5 次 (双计本身的守卫见 test_regress_read_loop_no_double_count.py)。
    """
    r = verdicts["middleware_scenarios"]["accident2_control_pure_placeholder"]
    assert r["kill_step"] == 5, f"连续无进展占位读必须硬杀 (实际 {r['kill_step']})"


def test_accident2_real_content_not_killed(verdicts):
    r = verdicts["middleware_scenarios"]["accident2_control_real_content"]
    assert r["kill_step"] is None, "读到真实内容 (有进展) 不得硬杀"


# ── 目录探查 (Layer 6b) ────────────────────────────────────────────────────
def test_dir_shell_varying_output_not_warned(verdicts):
    r = verdicts["middleware_scenarios"]["accident2_dir_shell_varying"]
    assert r["kill_step"] is None
    # 首告警步 = 第 5 步的 [模式循环] (通用检测, 与本层无关);
    # 关键是第 4 步不再出现旧实现的 [语义循环] 误导告警。
    warns = [w for t in r["trace"] for w in t["new_warnings"]]
    assert not any("语义循环" in w for w in warns), (
        f"输出变化的目录探查不得触发 [语义循环]: {warns}")


def test_dir_shell_identical_still_warned(verdicts):
    r = verdicts["middleware_scenarios"]["accident2_dir_shell_identical"]
    warns = [w for t in r["trace"] for w in t["new_warnings"]]
    assert any("语义循环" in w for w in warns), "输出全同的重复探查仍须告警"


# ── 红线 / 收窄探针 ────────────────────────────────────────────────────────
def test_layer6b_redline_intact_batched(verdicts):
    r = verdicts["middleware_scenarios"]["probe_dir_identical_batched"]
    assert r["kill_step"] is not None, "同目录输出全同且跨线 → Layer 6b 红线不得消失"


def test_alternating_two_file_placeholder_still_hard_killed(verdicts):
    """红线: 两文件交替全占位读 (世界没变) → 仍硬杀, 不容 distinct>=2 稀释。

    迁移 (2026-10-19 效果评估收窄修复): 原名
    `test_narrowing_two_file_placeholder_not_killed`, 曾如实钉住"降级不杀"的
    收窄区间 — 该区间被认定为漏杀 (真死循环), 已在 Layer 6a 收紧 ("本批至少
    一次有进展读"才降级)。故断言翻转为"仍硬杀", 守卫目标不变 (同为该探针)。
    """
    r = verdicts["middleware_scenarios"]["probe_alternating_two_file_placeholder"]
    assert r["kill_step"] is not None, (
        "两文件交替全占位读 (世界没变) 必须硬杀 — distinct>=2 不得稀释真死循环")
    assert "强制停止" in (r["last_error"] or ""), (
        f"应为硬杀 (强制停止), 实际 last_error={r['last_error']!r}")


# ── Part B: execute_shell 探查去重 (tool_registry 事实锚定) ─────────────────
def test_shell_dedup_identical_output_still_refused(verdicts):
    r = verdicts["shell_dedup_scenarios"]["shell_dedup_identical_output"]
    assert r["first_reject_call"] == 3, "同一命令连续 3 次同输出必须硬拒"


def test_shell_dedup_varying_output_not_refused(verdicts):
    r = verdicts["shell_dedup_scenarios"]["shell_dedup_varying_output"]
    assert r["first_reject_call"] is None, "输出不同的重复探查不得被拒 (旧实现误拒)"


def test_shell_dedup_same_intent_varying_output_not_refused(verdicts):
    r = verdicts["shell_dedup_scenarios"]["shell_dedup_same_intent_varying_output"]
    assert r["first_reject_call"] is None, "同意图不同结果不得被拒"
