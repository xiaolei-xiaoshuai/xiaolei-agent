"""回归: 规划模式 plan_gate 死锁修复（2026-11-22 真机 session 1a934101）。

## 现场
真机 T0 规划模式跑「杭州2000元旅游推荐报告」：计划写到 plans/<sid>.md 成功，
但完成契约因"缺少必需文件"判 success=False → plan_gate 触发条件 `result.success`
不满足 → 三分支弹窗（执行/不执行/补充）永不出现 → 无法选"执行计划"切 T1
→ 永远卡规划模式，反复"确认继续"白烧 28 次工具调用。

## 修法
触发判据从 `result.success` 改为「计划已落盘」（`plan_gate.plan_ready()`）：
规划轮的产出是计划本身而非交付物，只要 plans/<sid>.md 存在非空就应给选择权。
"""
import os
import tempfile

from cli.plan_gate import plan_ready


class _FakeParser:
    def __init__(self, sid):
        self.plan_mode = True
        self.session_id = sid


def test_plan_ready_true_when_plan_file_exists(monkeypatch):
    """计划文件存在且非空 → plan_ready=True（规划轮有可执行产出）。"""
    with tempfile.TemporaryDirectory() as d:
        sid = "sid-with-plan"
        path = os.path.join(d, f"{sid}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("# 计划\n\n1. 写骨架\n2. 分段填充\n")
        monkeypatch.setattr(
            "core.multi_agent_v2.agents.plan_mode_gate.plan_file_path",
            lambda session_id="": path,
        )
        assert plan_ready(sid) is True


def test_plan_ready_false_when_no_plan(monkeypatch):
    """计划文件不存在 → plan_ready=False（没计划就不该弹执行弹窗）。"""
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.plan_mode_gate.plan_file_path",
        lambda session_id="": "/nonexistent/plans/none.md",
    )
    assert plan_ready("no-plan") is False


def test_plan_ready_false_when_plan_empty(monkeypatch):
    """计划文件存在但空 → plan_ready=False。"""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "empty.md")
        open(path, "w").close()
        monkeypatch.setattr(
            "core.multi_agent_v2.agents.plan_mode_gate.plan_file_path",
            lambda session_id="": path,
        )
        assert plan_ready("empty") is False


def test_deadlock_condition_is_fixed_by_plan_ready(monkeypatch):
    """死锁条件复现: success=False + 计划已落盘 → 新判据 True（旧判据 False）。"""
    from types import SimpleNamespace
    result = SimpleNamespace(success=False, exit_reason="completion_contract_unmet")
    old_condition = result.success                       # 旧: False → 不弹（死锁）
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "sid.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("# 计划：生成报告\n")
        monkeypatch.setattr(
            "core.multi_agent_v2.agents.plan_mode_gate.plan_file_path",
            lambda session_id="": path,
        )
        new_condition = result.success or plan_ready("sid")   # 新: True → 弹
    assert old_condition is False, "旧判据应复现死锁"
    assert new_condition is True, "新判据应解除死锁"
