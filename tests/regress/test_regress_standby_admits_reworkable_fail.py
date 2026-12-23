# tests/regress/test_regress_standby_admits_reworkable_fail.py
"""回归守卫: 节点 standby 进架决策 — 可回炉失败 (quality_check_failed) 也进架 (2026-11-20)。

来源: 用户拍板「平常状态不死，就是静默等待，直到任务完成结束。要是万一发现一个有
质检的，然后发现有问题了，还可以告诉他问题是什么，然后让他自己去修」(方案见
Hermes执行记录/2026-11-20-节点Agent静默待机与质检判词自修方案.md, 动作 1)。

根因 (T5 四洞之②): 旧 `_standby_release_decided(success)` 只认成功 ——
「QC 失败的节点」（最该被唤醒自修的那个）永远走 reset+归还, 静默待机形同虚设。

修法:
  - `_standby_release_decided(success, exit_reason="")`:
    门控开 且 (成功 或 exit_reason ∈ _REWORK_STANDBY_REASONS) → standby;
    其余一律旧回收语义。REWORK 集初版只含 quality_check_failed（保守, 防把
    真坏状态实例留在架上, 验证命中后再扩）。
  - 门控默认 auto → on（生产默认开待机; 0/off/auto 可回滚老 reset 语义）。

守卫点:
  1. 门控默认值 = on（未设 env 即开）; auto/0/off 显式关;
  2. 进架决策: 成功→进; 失败+QC reason→进; 失败+非 REWORK reason（user_aborted 等）
     →不进（负向对照: 坏状态实例仍走旧回收）;
  3. 无参调用 `_standby_release_decided(False)` 保持 False（向后兼容, 旧调用点
     语义不变）;
  4. 门控关时无论成功/可回炉失败一律旧语义。
"""
import core.multi_agent_v2.orchestration.orchestrator as orch


class TestStandbyGateDefault:
    def test_default_is_now_on(self, monkeypatch):
        """2026-11-20: 默认 auto → on（T5 四洞之①: 默认关 = 生产从不进架）。"""
        monkeypatch.delenv("XIAOLEI_AGENT_STANDBY", raising=False)
        assert orch.agent_standby_enabled() is True, "未设 env 必须默认开（on）"

    def test_explicit_off_forms_still_off(self, monkeypatch):
        for v in ("0", "off", "OFF", "auto", " 0 "):
            monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", v)
            assert not orch.agent_standby_enabled(), f"{v!r} 必须显式关"

    def test_on_forms_still_on(self, monkeypatch):
        for v in ("on", "1", "true", "yes", "ON"):
            monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", v)
            assert orch.agent_standby_enabled(), f"{v!r} 必须开"


class TestReworkSet:
    def test_rework_set_contains_qc_fail(self):
        """REWORK 集必须含 quality_check_failed —— 这是「可修」的代表 reason。"""
        assert "quality_check_failed" in orch._REWORK_STANDBY_REASONS

    def test_user_intent_reasons_never_in_rework_set(self):
        """用户意图类失败永远不进架（负向对照: 不是所有失败都可回炉）。"""
        never = {"user_aborted", "interrupted_by_agent", "loop_detected"}
        assert not (never & set(orch._REWORK_STANDBY_REASONS))


class TestStandbyReleaseDecided:
    def test_success_goes_standby_when_gate_on(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        assert orch._standby_release_decided(True) is True
        assert orch._standby_release_decided(True, "") is True

    def test_qc_fail_goes_standby_when_gate_on(self, monkeypatch):
        """核心: 门控开 + quality_check_failed → 进架（旧实现此处必 False）。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        assert orch._standby_release_decided(False, "quality_check_failed") is True

    def test_qc_fail_no_standby_when_gate_off(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "0")
        assert orch._standby_release_decided(False, "quality_check_failed") is False
        assert orch._standby_release_decided(True, "") is False

    def test_non_rework_fail_still_old_semantics(self, monkeypatch):
        """门控开 + 非 REWORK 失败 → 旧回收（宁漏保不可留坏实例）。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        for reason in ("user_aborted", "no_progress", "llm_error", "agent_timeout",
                       "completion_contract_unmet"):
            assert orch._standby_release_decided(False, reason) is False, reason

    def test_no_arg_failure_call_stays_false(self, monkeypatch):
        """向后兼容: 旧单参调用 `_standby_release_decided(False)` 语义不变。"""
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        assert orch._standby_release_decided(False) is False

    def test_blank_or_junk_exit_reason_treated_as_not_rework(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENT_STANDBY", "on")
        for r in ("", "  ", None):
            assert orch._standby_release_decided(False, r) is False, repr(r)
