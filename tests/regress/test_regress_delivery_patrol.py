"""回归守卫: 交付后整体体检 (delivery_patrol, 2026-12-13)。

场景: 三道途中考官只管「做没做坏 / 该做的全做没做」，全部放行后没有人
「整体回头看一圈」——交付物文件在不在盘上、是不是空文件、验证票据最后
一句是什么、任务书逐条打勾到底几比几，全靠人肉翻账本。

修法: spec_evidence.delivery_patrol_report 收尾一次性总复查，只产结构化
体检报告（checklist / deliverables / verification / verdict），不改
exit_reason；react_core 收尾把报告挂进返回值 + 账本。

守卫:
  1. 任务书逐条打勾：10 条只做 5 条 → done=5 / hard_missing=5
  2. context 来源缺项不算硬缺项（WARN 不是 FAIL）
  3. 单项全绿但交付物文件不在盘上 / 零字节 → 整体 FAIL（这正是"巡检"价值）
  4. 验证票据取最后一次判定得出的 pass/fail，unknown 跳过
  5. 无任务书准则不炸、不误杀
  6. XIAOLEI_SPEC_CROSSCHECK=off → mandatory_missing 语义回滚
  7. 收尾接线守卫：返回值含 delivery_patrol 键
"""
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pytest  # noqa: E402

from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    SpecEvidence,
    delivery_patrol_report,
)


@pytest.fixture(autouse=True)
def _env_on(monkeypatch):
    monkeypatch.setenv("XIAOLEI_SPEC_CROSSCHECK", "auto")
    monkeypatch.setenv("XIAOLEI_SPEC_EVIDENCE", "auto")
    yield


def _crit(value, kind="symbol", origin="task"):
    return {
        "id": f"{kind}:{value}".lower(), "kind": kind, "value": value,
        "origin": origin, "quote": value, "why": "任务书点名",
    }


def _snap(*crits):
    return {"raw": "任务书原文", "version": 1, "criteria": list(crits)}


def _run(command, passed=True):
    base = "5/5 checks passed" if passed else "1 failed"
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": command}},
        "success": passed,
        "result": f"{base}\n返回码 {0 if passed else 1}",
    }


class TestChecklistPatrol:
    def test_ten_criteria_five_done(self, tmp_path):
        """任务书 10 条只做 5 条 → 打勾 5/10，另外 5 条进 hard_missing。"""
        done = [_crit(f"done_symbol_{i}") for i in range(5)]
        missing = [_crit(f"ghost_symbol_{i}") for i in range(5)]
        # 已做的符号写进盘上文件，_symbol_implemented 命中
        (tmp_path / "impl.py").write_text(
            "\n".join(f"def {c['value']}(): pass" for c in done), encoding="utf-8"
        )
        (tmp_path / "doc.md").write_text("交付物正文", encoding="utf-8")
        ev = SpecEvidence(repo_root=str(tmp_path), written_paths={str(tmp_path / "doc.md")})

        rep = delivery_patrol_report(
            _snap(*(done + missing)), "交付物正文", str(tmp_path), ev, []
        )

        assert rep["total"] == 10
        assert rep["done"] == 5
        assert rep["ratio"] == 0.5
        assert len(rep["checklist"]) == 10
        assert [c["state"] for c in rep["checklist"]].count("done") == 5
        assert len(rep["hard_missing"]) == 5
        assert rep["verdict"] == "FAIL"

    def test_context_missing_is_warn_not_fail(self, tmp_path):
        """上下文里顺带提过的条目没做 → 不算任务书硬缺项。"""
        (tmp_path / "doc.md").write_text("正文", encoding="utf-8")
        ev = SpecEvidence(written_paths={str(tmp_path / "doc.md")})
        rep = delivery_patrol_report(
            _snap(_crit("ghost_context_thing", origin="context")),
            "正文", str(tmp_path), ev, [],
        )
        assert rep["hard_missing"] == []
        assert rep["verdict"] == "WARN"
        assert rep["checklist"][0]["state"] == "missing"

    def test_no_criteria_no_false_alarm(self, tmp_path):
        """没有任务书准则 → 空 checklist、PASS，不误杀。"""
        rep = delivery_patrol_report(
            {"raw": "随便聊聊", "version": 1}, "答复", str(tmp_path), SpecEvidence(), []
        )
        assert rep["checklist"] == []
        assert rep["total"] == 0
        assert rep["verdict"] == "PASS"

    def test_env_off_rolls_mandatory_back(self, tmp_path, monkeypatch):
        """XIAOLEI_SPEC_CROSSCHECK=off → 点名 command 零证据回到 unverified。"""
        monkeypatch.setenv("XIAOLEI_SPEC_CROSSCHECK", "off")
        rep = delivery_patrol_report(
            _snap(_crit("npx skills find", kind="command")),
            "正文", str(tmp_path), SpecEvidence(), [],
        )
        assert rep["enabled"] is False
        assert rep["checklist"][0]["state"] == "unverified"
        assert rep["hard_missing"] == []
        assert rep["verdict"] == "WARN"


class TestWholeDeliverablePatrol:
    def test_all_criteria_green_but_file_missing_is_fail(self, tmp_path):
        """单项全绿但交付物文件不在盘上 → 整体 FAIL（逐条打勾看不见的洞）。"""
        (tmp_path / "impl.py").write_text("def present_symbol(): pass\n", encoding="utf-8")
        ev = SpecEvidence(
            repo_root=str(tmp_path),
            written_paths={str(tmp_path / "gone.md")},  # 声称写了，盘上没有
        )
        rep = delivery_patrol_report(
            _snap(_crit("present_symbol")),
            "正文", str(tmp_path), ev, [],
        )
        assert rep["done"] == 1  # 逐条看是全绿
        assert rep["verdict"] == "FAIL"  # 整体看不是
        assert str(tmp_path / "gone.md") in rep["deliverables"]["missing"]

    def test_empty_deliverable_flagged(self, tmp_path):
        """零字节文件是假交付 → FAIL。"""
        empty = tmp_path / "empty.md"
        empty.write_text("", encoding="utf-8")
        ev = SpecEvidence(written_paths={str(empty)})
        rep = delivery_patrol_report(
            {"raw": "", "version": 1}, "正文", str(tmp_path), ev, []
        )
        assert rep["deliverables"]["empty"] == [str(empty)]
        assert rep["verdict"] == "FAIL"

    def test_verification_takes_latest_decided(self, tmp_path):
        """验证票据取最后一次判定得出的 pass/fail，中间 unknown 跳过。"""
        runs = [
            _run("pytest tests/a.py", passed=True),
            {"tool_call": {"name": "execute_shell", "arguments": {"command": "ls"}},
             "success": True, "result": "a.py"},
            _run("pytest tests/b.py", passed=False),
        ]
        rep = delivery_patrol_report(
            {"raw": "", "version": 1}, "正文", str(tmp_path), SpecEvidence(), runs
        )
        assert rep["verification"]["runs"] >= 2
        assert rep["verification"]["latest"]["verdict"] == "fail"
        assert rep["verdict"] == "WARN"


class TestFinalizationWiring:
    def test_return_dict_exposes_patrol(self):
        """收尾返回值必须透出整体体检报告（外层/CLI 消费入口）。"""
        src = (PROJECT_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(
            encoding="utf-8"
        )
        assert '"delivery_patrol": _patrol' in src
        assert "delivery_patrol_report" in src


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
