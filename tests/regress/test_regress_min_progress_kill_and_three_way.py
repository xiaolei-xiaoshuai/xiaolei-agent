# tests/regress/test_regress_min_progress_kill_and_three_way.py
"""修④ 回归守卫: min_progress 早判 (P1-1, 必需文件类 0 写 + 空闲超 T 提前止损)
+ 修⑧ 回归守卫: 三分诊断文案 (对齐 Claude Code stall/lost-reply/abandoned 三分)
(2026-11-04, 批 2)。

根因 (P1-1 弱模型「假活」现场): stallMs 看门狗只判「连续 900s 无任何产出」,
弱模型 15min 里跑 2 次工具、写 0 个必需文件**看起来是活的** (工具批成功
照样刷活动戳), 拖满 900s/3600s 才死于契约门。修法: stall 轮询里加
「空闲且零产出」早判 — 必需文件类任务 (extract_expected_write_paths 非空)
在 T 秒 (默认 120s) 内 0 写成功 + 空闲超 T → no_progress 提前止损
(∈ 修①契约白名单 → 定向重派, 不烧 LLM 3 次预算)。38min 持续写单文件
(工具批每 40~128s 刷一次活动戳) 永不命中, 不误杀。

修⑧ 三分诊断: 终局按死因序列出 (零产出 / 静默 / 验证契约), 建议调哪个 env
(对齐 Claude Code 官方文档 6 次重启全败的三分逐字文案语义)。

红线 (本文件断言):
  · 非必需文件类任务 → min_progress 不生效 (分析/纯文本零产出合法, 不误杀);
  · 起跑豁免 GRACE 秒内 (默认 45s, 给首调 LLM ~127.7s 留余量) → 不判死;
  · 必需文件类 0 写 + idle > T → no_progress (进①白名单, 早停不烧满预算);
  · 必需文件类 0 写 + idle 未到 T → 不判死 (继续等, 交 stallMs/cap);
  · 任一旋钮 <=0 → 回滚旧行为 (纯函数 False);
  · 三分诊断按 exit_reason 归类, 未知 reason → 空串 (不刷噪音);
  · 三分诊断不改变早停签名 (_failure_sig 只用 gate 翻判后的 diagnostic)。
"""
import os

import pytest

import core.multi_agent_v2.orchestration.orchestrator as orch


# ── ④ min_progress 纯函数级 ─────────────────────────────────────────────

def test_min_progress_kill_when_required_and_idle_over_t():
    """必需文件类 + 0 写 + idle > T → 判死 (no_progress 提前止损)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=130.0, elapsed=130.0,
        t=120.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is True


def test_min_progress_no_kill_when_idle_within_t():
    """必需文件类 + 0 写 + idle < T → 不判死 (继续等, 交 stallMs/cap)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=100.0, elapsed=100.0,
        t=120.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is False


def test_min_progress_no_kill_for_analytic_task():
    """非必需文件类 (分析/纯文本) → 不判死, 零产出合法 (不误杀)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=9999.0, elapsed=9999.0,
        t=120.0, grace=45.0, cap=600.0,
        is_required=False,
    ) is False


def test_min_progress_grace_window_no_kill():
    """起跑豁免 (elapsed < GRACE=45s) → 不判死 (给首调 LLM ~127.7s 留余量)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=44.0, elapsed=44.0,
        t=120.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is False


def test_min_progress_cap_kill_even_if_t_large():
    """最大存活到点 (elapsed >= CAP) → 判死 (即使 T 调很大也止损)。"""
    assert orch._min_progress_watchdog_kill(
        idle_s=30.0, elapsed=600.0,
        t=999.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is True


def test_min_progress_all_disabled_returns_false():
    """任一旋钮 <=0 → 回滚旧行为 (纯函数 False, 不判死)。"""
    # T <= 0 (关 min_progress)
    assert orch._min_progress_watchdog_kill(
        idle_s=999.0, elapsed=999.0, t=0.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is False
    # CAP <= 0 (关)
    assert orch._min_progress_watchdog_kill(
        idle_s=999.0, elapsed=999.0, t=120.0, grace=45.0, cap=0.0,
        is_required=True,
    ) is False


def test_min_progress_env_defaults():
    """env 未设时默认值正确 (T=240, GRACE=45, CAP=600)。

    2026-11-05（批 4 修⑩）语义迁移: T 默认 120 → 240。现场 run 1793803589 证明
    120s 只够 1.5 次 LLM 调用（本机 p95 ≈70s），节点首次写盘前通常要 2-3 次调用，
    导致「已经写盘成功」的节点也在 121s 被误杀。测试未删，只改断言值。
    """
    for _k in ("XIAOLEI_AGENT_MIN_PROGRESS_T", "XIAOLEI_AGENT_MIN_PROGRESS_GRACE",
               "XIAOLEI_AGENT_MIN_PROGRESS_CAP"):
        os.environ.pop(_k, None)
    assert orch.min_progress_t() == 240.0
    assert orch.min_progress_grace() == 45.0
    assert orch.min_progress_cap() == 600.0


def test_min_progress_env_override(monkeypatch):
    """env 显式覆盖 → 解析值生效 (T=60, GRACE=30, CAP=300)。"""
    monkeypatch.setenv("XIAOLEI_AGENT_MIN_PROGRESS_T", "60")
    monkeypatch.setenv("XIAOLEI_AGENT_MIN_PROGRESS_GRACE", "30")
    monkeypatch.setenv("XIAOLEI_AGENT_MIN_PROGRESS_CAP", "300")
    assert orch.min_progress_t() == 60.0
    assert orch.min_progress_grace() == 30.0
    assert orch.min_progress_cap() == 300.0


def test_make_min_progress_check_required_file_task(tmp_path):
    """任务正文含「写到 <path>」→ make_min_progress_check 返回 True (必需文件类)。"""
    p = tmp_path / "out" / "a.py"
    assert orch.make_min_progress_check(
        f"请把脚本写到 {p}, 包含 __main__ 自测入口") is True


def test_make_min_progress_check_analytic_task(tmp_path):
    """分析/纯文本任务 (无可提取必需文件) → False (min_progress 不生效, 不误杀)。"""
    assert orch.make_min_progress_check("总结上游节点的结果并给出优化建议") is False


def test_make_min_progress_check_ignores_scaffold(tmp_path):
    """任务正文被 SharedBus 摘要污染 (上游「运行 a.py」字样) → 不提取为必需文件。"""
    p = tmp_path / "a.py"
    dirty = (
        f"请把脚本写到 {p}\n\n"
        "📋 其他 Agent 已有成果:\n  └─ 使用说明（运行 a.py）… 交付物已通过系统验证"
    )
    # 剥离脚手架后只剩本节点要求 (a.py 在 tmp_path 下, 非 SharedBus 块内裸名)
    assert orch.make_min_progress_check(dirty) is True


def test_min_progress_watchdog_kill_boundaries():
    """边界值: idle == T 不判死 (严格 >), elapsed == CAP 判死 (>=)。"""
    # idle == T (120 == 120) → 不判死 (严格大于才判)
    assert orch._min_progress_watchdog_kill(
        idle_s=120.0, elapsed=120.0, t=120.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is False
    # elapsed == CAP (600 == 600) → 判死 (最大存活到点)
    assert orch._min_progress_watchdog_kill(
        idle_s=30.0, elapsed=600.0, t=120.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is True
    # idle < T 但 elapsed > CAP → 判死 (cap 优先于 idle 判定)
    assert orch._min_progress_watchdog_kill(
        idle_s=10.0, elapsed=601.0, t=120.0, grace=45.0, cap=600.0,
        is_required=True,
    ) is True


# ── ⑧ 三分诊断纯函数级 ──────────────────────────────────────────────────

def _ar(exit_reason: str, success: bool = False):
    return orch.AgentResult(
        success=success, exit_reason=exit_reason, label="lbl",
        error="x" if not success else "",
    )


def test_three_way_diagnosis_no_progress_is_zero_class():
    """no_progress (修④ min_progress 早判) → 零产出类诊断。"""
    diag = orch._three_way_diagnosis(_ar("no_progress"))
    assert "零产出" in diag
    assert "MIN_PROGRESS" in diag or "STALL_MS" in diag  # 建议调哪个 env


def test_three_way_diagnosis_required_file_missing_is_zero_class():
    """required_file_missing (修② gate 判死) → 零产出类诊断。"""
    diag = orch._three_way_diagnosis(_ar("required_file_missing"))
    assert "零产出" in diag


def test_three_way_diagnosis_completion_contract_unmet_is_zero_class():
    """completion_contract_unmet → 零产出类诊断。"""
    diag = orch._three_way_diagnosis(_ar("completion_contract_unmet"))
    assert "零产出" in diag


def test_three_way_diagnosis_llm_timeout_is_silent_class():
    """llm_timeout → 静默类诊断 (建议调 STALL_MS / 查 429 冷却)。"""
    diag = orch._three_way_diagnosis(_ar("llm_timeout"))
    assert "静默" in diag


def test_three_way_diagnosis_agent_timeout_is_silent_class():
    """agent_timeout (撞 wall) → 静默类诊断。"""
    diag = orch._three_way_diagnosis(_ar("agent_timeout"))
    assert "静默" in diag


def test_three_way_diagnosis_verification_failed_is_verify_class():
    """verification_failed → 验证/契约类诊断。"""
    diag = orch._three_way_diagnosis(_ar("verification_failed"))
    assert "验证/契约" in diag


def test_three_way_diagnosis_user_aborted_returns_empty():
    """user_aborted (用户中止) → 空串 (不诊断, 用户主动非系统故障)。"""
    assert orch._three_way_diagnosis(_ar("user_aborted")) == ""


def test_three_way_diagnosis_unknown_reason_returns_empty():
    """未知 reason (不在三分类) → 空串 (不刷噪音)。"""
    assert orch._three_way_diagnosis(_ar("some_unknown_reason")) == ""


def test_attach_three_way_diagnosis_appends_not_overwrites():
    """附加三分诊断 → 追加到已有 diagnostic, 不覆盖 (宁漏勿误杀)。"""
    ar = _ar("no_progress")
    ar.diagnostic = "原始诊断"
    orch._attach_three_way_diagnosis(ar)
    assert "原始诊断" in ar.diagnostic
    assert "零产出" in ar.diagnostic


def test_attach_three_way_diagnosis_noop_on_success():
    """成功结果 → 不附加诊断 (no-op)。"""
    ar = _ar("plan_completed", success=True)
    ar.diagnostic = ""
    orch._attach_three_way_diagnosis(ar)
    assert "零产出" not in (ar.diagnostic or "")


def test_attach_three_way_diagnosis_noop_on_user_aborted():
    """用户中止 → 不附加诊断 (no-op, 非系统故障)。"""
    ar = _ar("user_aborted")
    orch._attach_three_way_diagnosis(ar)
    assert "零产出" not in (ar.diagnostic or "")
    assert "静默" not in (ar.diagnostic or "")


def test_three_way_diagnosis_does_not_change_early_stop_sig():
    """三分诊断附加到 diagnostic 后, _failure_sig 只算 gate 翻判后的 diagnostic。

    红线: ⑧ 若加在 failover_retry 之前 (改了 gate 后的 diagnostic),
    早停签名会与重派轮不一致 → 早停失效烧满预算。
    本测试验证: gate 翻判 (不附加诊断) 的 sig == 重派后 gate 翻判的 sig。
    """
    import hashlib

    def _gate_flip():
        ar = orch.AgentResult(
            success=True, exit_reason="completed_with_answer",
            label="lbl", metadata={"did_write_paths": [], "verification_pass": False},
        )
        # 模拟 gate 翻判: 必需文件缺失 → required_file_missing + 固定 diagnostic
        ar.success = False
        ar.exit_reason = "required_file_missing"
        ar.diagnostic = "required_file_missing: 1/1 个必需文件缺失"
        return ar

    ar1 = _gate_flip()
    sig1 = orch._failure_sig(ar1)
    # 重派后 (fake agent 再次返回 success=True 被 gate 翻判)
    ar2 = _gate_flip()
    sig2 = orch._failure_sig(ar2)
    assert sig1 == sig2, (
        f"gate 翻判后 diagnostic 固定 → sig 必须相同 (早停依赖), "
        f"sig1={sig1} sig2={sig2}")
    # 附加三分诊断后 sig 会变 (但 ⑧ 在 failover_retry 之后才附加, 不影响早停)
    orch._attach_three_way_diagnosis(ar1)
    sig3 = orch._failure_sig(ar1)
    assert sig3 != sig1, "附加诊断后 sig 变 (预期行为, 不影响早停因 ⑧ 在 retry 之后)"
