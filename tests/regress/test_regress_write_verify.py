# tests/regress/test_regress_write_verify.py
"""T8-1 回归守卫 — write_file 报告 SECTION 完整性校验

事故 2026-09-20 (百度热搜, session c2e09474f1cf):
  LLM "先写骨架再分节填充" 只落盘 3463 字符骨架 (5 个空 SECTION 占位),
  write_file 返回 ✅ 成功 → 假完成; 空壳文件被当成品交付, 浏览器打开"什么内容也没有"。
修复:
  write_file 写 HTML 后扫描落盘内容 — 存在未填充的 <!-- SECTION: xxx --> 时
  返回可行动的 err (列明空 section + 继续填充指令), 而非 ✅。

hermetic: tmp_path 落盘, 不碰生产目录; 通过 registry handler 直调。
"""
import asyncio

import pytest

from core.multi_agent_v2.tools.report_check import (
    empty_report_sections,
    find_incomplete_report,
    report_incomplete_on_disk,
    resolve_report_target_path,
)
from core.multi_agent_v2.tools.tool_registry import get_tool_registry

SKELETON = """<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8"><style>b{}</style></head>
<body><div class="c">
<!-- SECTION: 统计概览 -->

<!-- SECTION: Top 20 -->
  <p>已填充内容</p>
</div></body></html>"""

FILLED = SKELETON.replace(
    "<!-- SECTION: 统计概览 -->\n\n",
    "<!-- SECTION: 统计概览 -->\n<p>共 51 条</p>\n")


def _write(path, content, **extra):
    handler = get_tool_registry().get_handler("write_file")
    assert handler is not None
    return asyncio.run(handler({"path": str(path), "content": content, **extra}))


class TestEmptyReportSections:
    def test_skeleton_lists_unfilled_only(self):
        assert empty_report_sections(SKELETON) == ["统计概览"]

    def test_filled_is_empty_list(self):
        assert empty_report_sections(FILLED) == []

    def test_non_section_html_no_constraint(self):
        assert empty_report_sections("<html><body><h1>ok</h1></body></html>") == []

    def test_on_disk(self, tmp_path):
        p = tmp_path / "r.html"
        p.write_text(SKELETON, encoding="utf-8")
        assert report_incomplete_on_disk(str(p)) is True
        p2 = tmp_path / "f.html"
        p2.write_text(FILLED, encoding="utf-8")
        assert report_incomplete_on_disk(str(p2)) is False
        assert report_incomplete_on_disk(str(tmp_path / "missing.html")) is False
        assert report_incomplete_on_disk("not_html.txt") is False


class TestWriteFileSectionGate:
    def test_skeleton_write_returns_actionable_error(self, tmp_path):
        res = _write(tmp_path / "report.html", SKELETON)
        assert res.get("ok") is False, "空 SECTION 骨架不得再报 ✅"
        msg = str(res.get("data", "") or res.get("error", ""))
        assert "统计概览" in msg            # 列明未填充 section
        assert "未填充" in msg

    def test_filled_report_write_succeeds(self, tmp_path):
        res = _write(tmp_path / "report.html", FILLED)
        assert res.get("ok") is True, "已填充报告必须正常通过"
        assert "已写入" in str(res.get("data", ""))

    def test_plain_html_unaffected(self, tmp_path):
        res = _write(tmp_path / "page.html", "<!DOCTYPE html><html><body><h1>x</h1></body></html>")
        assert res.get("ok") is True

    def test_append_fill_back_makes_gate_pass(self, tmp_path):
        p = tmp_path / "report.html"
        p.write_text(SKELETON.replace("<!-- SECTION: Top 20 -->\n  <p>已填充内容</p>", ""), encoding="utf-8")
        # 两段全空 → 先写应为 err
        r1 = _write(p, p.read_text(encoding="utf-8"))
        assert r1.get("ok") is False
        # 用 force 覆盖为完整文档 → 通过
        r2 = _write(p, FILLED, force=True)
        assert r2.get("ok") is True


class TestFindIncompleteReport:
    def _tr(self, path, success=True, raw_args=False):
        tc = {"name": "write_file", "arguments": {"path": path}}
        if raw_args:
            import json as _j
            tc = {"function": {"name": "write_file", "arguments": _j.dumps({"path": path})}}
        return {"tool_call": tc, "success": success}

    def test_returns_last_incomplete(self, tmp_path):
        inc, okf = tmp_path / "a.html", tmp_path / "b.html"
        inc.write_text(SKELETON, encoding="utf-8")
        okf.write_text(FILLED, encoding="utf-8")
        assert find_incomplete_report([self._tr(str(okf)), self._tr(str(inc))]) == str(inc)
        assert find_incomplete_report([self._tr(str(okf))]) is None

    def test_failed_writes_ignored(self, tmp_path):
        inc = tmp_path / "a.html"
        inc.write_text(SKELETON, encoding="utf-8")
        assert find_incomplete_report([self._tr(str(inc), success=False)]) is None

    def test_llm_raw_tool_call_shape(self, tmp_path):
        inc = tmp_path / "a.html"
        inc.write_text(SKELETON, encoding="utf-8")
        assert find_incomplete_report([self._tr(str(inc), raw_args=True)]) == str(inc)


class TestResolveReportTargetPath:
    def test_explicit_path_extracted_from_user_complaint(self, tmp_path):
        # 事故原文: 路径 + 反引号 + 抱怨文本
        task = f"/Users/x/Desktop/百度热搜分析报告.html`这个文件里面什么内容也没有呀"
        assert resolve_report_target_path(task, str(tmp_path)) == "/Users/x/Desktop/百度热搜分析报告.html"

    def test_tilde_expanded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        assert resolve_report_target_path("~/Desktop/r.html 补一下", str(tmp_path)) == str(tmp_path / "Desktop/r.html")

    def test_no_explicit_path_uses_fixed_name(self, tmp_path):
        out = resolve_report_target_path("搜索百度热搜并在桌面生成分析报告", str(tmp_path))
        assert out.startswith(str(tmp_path) + "/")
        assert out.endswith(".html")
        assert "analysis_report_" in out

    def test_junk_input_never_leaks_into_filename(self, tmp_path):
        # 用户抱怨无 .html 路径时, 文件名不得含用户原文
        out = resolve_report_target_path("这个文件里面什么内容也没有呀", str(tmp_path))
        assert "什么内容" not in out and "也没有" not in out
