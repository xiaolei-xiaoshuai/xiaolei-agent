# tests/regress/test_regress_fallback_trigger.py
"""T8-2 回归守卫 — 回退报告生成分支的触发条件: 不完整报告也触发 (就地修复)

事故 2026-09-20 (session c2e09474f1cf): 骨架报告 write_file 报成功 →
回退分支条件 `not _has_report_file` 为假 → 永远跳过 → 空壳文件无人修复。
修复: find_incomplete_report(tool_results) 检测"最近一次成功 html 写入仍有空 SECTION",
回退触发条件放宽为 `not _has_report_file or _incomplete_report`。
"""
import re

from core.multi_agent_v2.tools.report_check import find_incomplete_report, empty_report_sections

REACT_CORE = "core/multi_agent_v2/agents/react_core.py"
SKELETON = "<html><body><!-- SECTION: 概览 -->\n\n<!-- SECTION: 榜单 -->\n<p>x</p></body></html>"
FILLED = "<html><body><!-- SECTION: 概览 --><p>共1条</p><!-- SECTION: 榜单 --><p>x</p></body></html>"


def _tr(path, success=True):
    return {"tool_call": {"name": "write_file", "arguments": {"path": path}}, "success": success}


class TestFindIncompleteReport:
    def test_incomplete_last_write_triggers(self, tmp_path):
        inc = tmp_path / "inc.html"
        inc.write_text(SKELETON, encoding="utf-8")
        assert find_incomplete_report([_tr(str(inc))]) == str(inc)

    def test_complete_report_does_not_trigger(self, tmp_path):
        okf = tmp_path / "ok.html"
        okf.write_text(FILLED, encoding="utf-8")
        assert find_incomplete_report([_tr(str(okf))]) is None

    def test_incomplete_earlier_still_found_when_last_complete(self, tmp_path):
        inc, okf = tmp_path / "a.html", tmp_path / "b.html"
        inc.write_text(SKELETON, encoding="utf-8")
        okf.write_text(FILLED, encoding="utf-8")
        # 只看"最近一次"成功 html 写入 → b 完整 → 不触发
        assert find_incomplete_report([_tr(str(inc)), _tr(str(okf))]) is None
        # 最近一次是 a (不完整) → 触发
        assert find_incomplete_report([_tr(str(okf)), _tr(str(inc))]) == str(inc)

    def test_non_html_writes_ignored(self, tmp_path):
        md = tmp_path / "x.md"
        md.write_text("y", encoding="utf-8")
        assert find_incomplete_report([_tr(str(md))]) is None

    def test_failed_writes_ignored(self, tmp_path):
        inc = tmp_path / "inc.html"
        inc.write_text(SKELETON, encoding="utf-8")
        assert find_incomplete_report([_tr(str(inc), success=False)]) is None


class TestWiringInReactCore:
    def test_trigger_condition_includes_incomplete(self):
        src = open(REACT_CORE, encoding="utf-8").read()
        assert "not _has_report_file or _incomplete_report" in src, "T8-2 触发条件接线丢失"

    def test_find_incomplete_report_called_with_tool_results(self):
        src = open(REACT_CORE, encoding="utf-8").read()
        assert re.search(r"find_incomplete_report\(ctx\.tool_results\)", src)
