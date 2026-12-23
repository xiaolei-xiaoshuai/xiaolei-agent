# tests/regress/test_regress_report_filename.py
"""T8-3 回归守卫 — 报告产出文件名不得取自用户原文

事故 2026-09-20 (session 8689441d1633): 回退分支把用户抱怨消息
("/Users/.../百度热搜分析报告.html`这个文件里面什么内容也没有呀") 弱清洗成文件名
→ 产出 `_Users_leiyuxuan_Desktop_百度热搜分析报告_html_这.html` 垃圾文件,
且用户指向的原文件始终未被修复。
修复: resolve_report_target_path — 任务含显式 .html 路径 → 原地修复; 否则固定名
analysis_report_YYYYMMDD_HHMM.html。
"""
import re

from core.multi_agent_v2.tools.report_check import resolve_report_target_path

REACT_CORE = "core/multi_agent_v2/agents/react_core.py"

INCIDENT_TASK = "/Users/leiyuxuan/Desktop/百度热搜分析报告.html`这个文件里面什么内容也没有呀"


class TestResolveReportTargetPath:
    def test_incident_task_repairs_in_place(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        out = resolve_report_target_path(INCIDENT_TASK, str(tmp_path / "D"))
        assert out == "/Users/leiyuxuan/Desktop/百度热搜分析报告.html"
        assert "_" not in out  # 无任何弱清洗痕迹

    def test_plain_request_uses_fixed_name(self, tmp_path):
        out = resolve_report_target_path("搜索百度热搜并在桌面生成分析报告", str(tmp_path / "D"))
        assert out.startswith(str(tmp_path / "D") + "/")
        assert re.search(r"analysis_report_\d{8}_\d{4}\.html$", out), out
        assert "百度" not in out  # 用户原文不得入文件名

    def test_quoted_path_still_extracted(self, tmp_path):
        out = resolve_report_target_path('请更新 "/Users/a/Desktop/r.html" 这个文件', str(tmp_path / "D"))
        assert out == "/Users/a/Desktop/r.html"


class TestNoRawTaskFilenameRegression:
    def test_weak_sanitizer_removed_from_react_core(self):
        src = open(REACT_CORE, encoding="utf-8").read()
        assert '"".join(c if c.isalnum()' not in src, "用户原文弱清洗文件名逻辑回潮"
        assert "resolve_report_target_path" in src, "resolve_report_target_path 接线丢失"
