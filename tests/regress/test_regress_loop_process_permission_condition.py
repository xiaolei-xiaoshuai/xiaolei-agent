"""2026-11-29 外层循环「过程许可」类验收条件过滤回归守卫（现场 0d47ab51 §3 死结）。

根因：条件文案里的过程约束句（「需要停下来/不好操作的地方等用户接管」）被登记
成验收条件 → 证据门永远产不出「用户已接管」证据，0/N 永不满 → 循环必死
（task_stuck / max_iterations）。

修法（core.multi_agent_v2.agents.loop_manager._split_process_permission +
process_constraints 字段）：
  - 条件按 [；;。] 切句，命中过程许可语义的短句（≤40 字、人称紧跟 等/需要/请，
    或「需要停下来」自述句式）摘出 → 进 process_constraints 并附注到首个任务
    desc（内层仍看得见「哪里该停手等人」）；验收条件只留真条件。
  - 真条件（「确认输出与预期一致」「测试通过」「文件含 API Key」）不误摘
    （保守口径：人称紧跟动词才命中，「确认/测试通过」无前缀人称不命中）。
  - 门控 XIAOLEI_LOOP_PROCESS_PERMISSION=0/off → 原样登记（回滚旧行为）。

红线：
  - 不误摘真验收条件；
  - 过程约束必须附注到任务 desc（内层要看得见停手点），不能静默丢弃；
  - process_constraints 随账本 persist/restore 往返（跨会话续接后仍附注）。
"""
from __future__ import annotations

import pytest

from core.multi_agent_v2.agents.loop_manager import (
    LoopManager,
    _PROCESS_PERMISSION_CLAUSE_RE,
    _split_process_permission,
)

# 现场 0d47ab51 的真实条件句（死结原型）
INCIDENT_COND = "需要停下来/不好操作的地方等用户接管"


class TestSplitPure:
    def test_incident_condition_fully_dropped(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        kept, dropped = _split_process_permission(INCIDENT_COND)
        assert kept == ""
        assert dropped  # 整句被摘

    def test_mixed_condition_splits_clauses(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        # 真条件 + 过程许可句，分号隔开 → 真条件留下、过程句摘出
        kept, dropped = _split_process_permission(
            "文件包含 API Key；需要停下来等用户接管"
        )
        assert "文件包含 API Key" in kept
        assert not _PROCESS_PERMISSION_CLAUSE_RE.search(kept)
        assert dropped == ["需要停下来等用户接管"]

    def test_real_acceptance_conditions_not_dropped(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        for real in [
            "确认输出与预期一致",
            "测试通过",
            "文件里包含 API Key",
            "构建成功且无 warning",
            "done.txt 累计三行",
        ]:
            kept, dropped = _split_process_permission(real)
            assert dropped == [], real
            assert kept == real

    def test_gate_off_registers_verbatim(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_PROCESS_PERMISSION", "0")
        kept, dropped = _split_process_permission(INCIDENT_COND)
        assert kept == INCIDENT_COND
        assert dropped == []

    def test_gate_off_variants(self, monkeypatch):
        for v in ("off", "false", "no"):
            monkeypatch.setenv("XIAOLEI_LOOP_PROCESS_PERMISSION", v)
            kept, dropped = _split_process_permission("等用户接管")
            assert kept == "等用户接管" and dropped == [], v


class TestStartLoopIntegration:
    def _lm(self):
        return LoopManager("u", "s")

    def test_permission_condition_not_registered(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        lm = self._lm()
        lm.start_loop(
            ["注册 APIKey"],
            ["文件包含 API Key；需要停下来等用户接管"],
        )
        descs = [c["desc"] for c in lm.conditions]
        # 真条件保留、过程许可句不进入验收条件
        assert any("API Key" in d for d in descs)
        assert not any(_PROCESS_PERMISSION_CLAUSE_RE.search(d) for d in descs)
        # 过程约束登记进 process_constraints 并附注到首任务 desc
        assert lm.process_constraints
        assert "过程约束" in lm.tasks[0]["desc"]
        assert any("等用户接管" in t["desc"] for t in [lm.tasks[0]])

    def test_pure_permission_condition_leaves_zero_conditions(
        self, monkeypatch
    ):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        lm = self._lm()
        lm.start_loop(["注册 APIKey"], [INCIDENT_COND])
        assert lm.conditions == []
        # 空条件 → 验收只看任务完成（check_all_conditions 空集 True）
        assert lm.check_all_conditions() is True

    def test_mixed_keeps_real_condition(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        lm = self._lm()
        lm.start_loop(["任务"], ["测试通过；需要您确认"])
        descs = [c["desc"] for c in lm.conditions]
        assert descs == ["测试通过"]
        assert lm.process_constraints == ["需要您确认"]


class TestAddConditionIntegration:
    def _lm_started(self):
        lm = LoopManager("u", "s")
        lm.start_loop(["任务 A", "任务 B"], [])
        return lm

    def test_add_permission_condition_not_registered(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        lm = self._lm_started()
        lm.add_condition("等用户接管")
        assert lm.conditions == []
        assert lm.process_constraints == ["等用户接管"]
        # 附注到首个未完成任务（任务 A）
        assert "过程约束" in lm.tasks[0]["desc"]
        assert "等用户接管" in lm.tasks[0]["desc"]

    def test_add_mixed_condition_splits(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        lm = self._lm_started()
        lm.add_condition("文件包含结果；需要停下来等用户操作")
        assert [c["desc"] for c in lm.conditions] == ["文件包含结果"]
        assert lm.process_constraints == ["需要停下来等用户操作"]

    def test_add_real_condition_unaffected(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        lm = self._lm_started()
        lm.add_condition("测试通过")
        assert [c["desc"] for c in lm.conditions] == ["测试通过"]
        assert lm.process_constraints == []


class TestPersistRestore:
    def test_process_constraints_roundtrip(self, monkeypatch, tmp_path):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        from core.memory import conversation_ledger as cl
        monkeypatch.setattr(cl, "HISTORY_ROOT", tmp_path / "history")

        lm = LoopManager("u", "s")
        lm.start_loop(["任务"], ["测试通过；需要您确认"])
        assert lm.process_constraints == ["需要您确认"]
        lm.persist()

        # 从账本读回 meta，roundtrip 进新实例
        from core.memory.loop_continuation import load_loop_state
        state = load_loop_state(lm.loop_id, "u")
        assert state is not None
        assert state.get("process_constraints") == ["需要您确认"]

        lm2 = LoopManager("u", "s")
        lm2.restore_from_state(state)
        assert lm2.process_constraints == ["需要您确认"]

    def test_restore_absent_key_keeps_current(self):
        lm = LoopManager("u", "s")
        lm.start_loop(["任务"], [])
        lm.process_constraints = ["X"]
        # 旧账本（无该键）→ 保持当前值
        lm.restore_from_state({"tasks": []})
        assert lm.process_constraints == ["X"]


class TestRestoreLegacyResplit:
    """存量补救：旧账本把过程许可句登记成验收条件（死结原型 cf934e6e：
    「需要停下来，或者是不好操作的地方，或者是注册的时候，等我，然后我再
    交给你接管。」）→ restore 时再过一遍同一门控切分，摘出句退役、真
    条件保留、附注进任务 desc；门控关则原样不动。"""

    INCIDENT_STATE = {
        "loop_id": "L-LEGACY",
        "iteration": 2,
        "done": False,
        "exit_reason": "task_stuck",
        "tasks": [{"desc": "使用ego浏览器来帮我打开魔塔社区注册免费的APIKey",
                    "done": False}],
        "conditions": [
            {"desc": "需要停下来，或者是不好操作的地方，或者是注册的时候，"
                     "等我，然后我再交给你接管。",
             "satisfied": False}
        ],
    }

    def test_legacy_process_clause_retired(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        lm = LoopManager("u", "s")
        lm.restore_from_state(dict(self.INCIDENT_STATE))
        # 过程句整句退役 → 零验收条件（空集 = 只看任务完成，不再死结）
        assert lm.conditions == []
        assert lm.process_constraints  # 摘出句登记进过程约束
        # 首任务 desc 附注了停手点（内层仍看得见）
        assert "过程约束" in lm.tasks[0]["desc"]
        assert lm.check_all_conditions() is True

    def test_legacy_mixed_condition_keeps_real_part(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        state = dict(self.INCIDENT_STATE)
        state["conditions"] = [
            {"desc": "文件包含 API Key；需要停下来等用户接管", "satisfied": False}
        ]
        lm = LoopManager("u", "s")
        lm.restore_from_state(state)
        assert [c["desc"] for c in lm.conditions] == ["文件包含 API Key"]
        assert lm.process_constraints == ["需要停下来等用户接管"]

    def test_legacy_gate_off_keeps_verbatim(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LOOP_PROCESS_PERMISSION", "0")
        lm = LoopManager("u", "s")
        lm.restore_from_state(dict(self.INCIDENT_STATE))
        # 回滚：存量条件原样保留（旧死结行为）
        assert len(lm.conditions) == 1
        assert lm.conditions[0]["desc"].startswith("需要停下来")
        assert lm.process_constraints == []

    def test_real_conditions_unaffected(self, monkeypatch):
        monkeypatch.delenv("XIAOLEI_LOOP_PROCESS_PERMISSION", raising=False)
        state = dict(self.INCIDENT_STATE)
        state["conditions"] = [
            {"desc": "测试通过", "satisfied": False},
            {"desc": "文件含结果", "satisfied": True},
        ]
        lm = LoopManager("u", "s")
        lm.restore_from_state(state)
        assert [c["desc"] for c in lm.conditions] == ["测试通过", "文件含结果"]
        assert [c["satisfied"] for c in lm.conditions] == [False, True]
