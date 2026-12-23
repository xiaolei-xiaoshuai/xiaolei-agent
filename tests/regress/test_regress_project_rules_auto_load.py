"""回归守卫: 工程化能力档1 —— AGENTS.md 项目规则自动加载 (2026-12-04)

钉死三件事:
  ① extract_relevant_sections: 硬规则节永远优先, 相关节按任务关键词提取, 封顶
  ② get_project_rules: 从 cwd 向上找 AGENTS.md, 缺文件/失败静默, 开关可关
  ③ memory_middleware / coordinator 两条注入链都带上了项目规则块
"""
import asyncio
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.memory import project_context_loader as pcl


SAMPLE = """# 指南
前言文字。

## 测试纪律（MUST）
scripts/run_tests.sh 必须 exit 0。

## 回归守卫约定
修 bug 必带最小回归测试。

## 无关章节：下午茶
今天喝咖啡。

## 硬性约束
禁止真实写生产目录。
"""


class TestExtractRelevantSections:
    def test_hard_rules_always_included(self):
        out = pcl.extract_relevant_sections(SAMPLE, task="随便一句话")
        assert "测试纪律" in out or "run_tests.sh" in out
        assert "回归守卫" in out or "回归测试" in out

    def test_related_section_included(self):
        out = pcl.extract_relevant_sections(SAMPLE, task="查一下下午茶和咖啡")
        assert "下午茶" in out, "相关节（命中'下午茶/咖啡'关键词）应入选"

    def test_chinese_ngram_matching(self):
        # 中文长句必须拆出 2/3-gram，否则整句当一词匹配不到标题
        out = pcl.extract_relevant_sections(SAMPLE, task="把回归守卫约定读一遍")
        assert "回归测试" in out, "n-gram 应让'回归守卫'节入选"

    def test_max_chars_cap(self):
        out = pcl.extract_relevant_sections(SAMPLE, task="测试", max_chars=60)
        assert len(out) <= 60

    def test_single_long_section_does_not_starve_others(self):
        # 真实 AGENTS.md 的"测试纪律"节 3581 字，单节不能吃光 2KB 把其它硬规则挤掉
        text = (
            "## 测试纪律\n" + "跑测试。" * 500 + "\n\n"
            "## 回归守卫约定\n修 bug 必带回归测试。\n\n"
            "## 硬性约束\n禁止写生产目录。"
        )
        out = pcl.extract_relevant_sections(text, task="测试", max_chars=1200)
        assert "回归守卫" in out and "硬性约束" in out, "多个硬规则节都应在预算内入选"
        assert len(out) <= 1200

    def test_empty_text(self):
        assert pcl.extract_relevant_sections("") == ""


class TestGetProjectRules:
    def test_finds_agents_md_and_injects(self, tmp_path, monkeypatch):
        (tmp_path / "AGENTS.md").write_text(SAMPLE, encoding="utf-8")
        pcl.reset_cache()
        monkeypatch.delenv("XIAOLEI_PROJECT_RULES", raising=False)
        out = pcl.get_project_rules(task="测试", cwd=str(tmp_path))
        assert "<project_rules>" in out
        assert "run_tests.sh" in out

    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XIAOLEI_PROJECT_RULES", raising=False)
        assert pcl.get_project_rules(task="x", cwd=str(tmp_path)) == ""

    def test_switch_off(self, tmp_path, monkeypatch):
        (tmp_path / "AGENTS.md").write_text(SAMPLE, encoding="utf-8")
        monkeypatch.setenv("XIAOLEI_PROJECT_RULES", "0")
        assert pcl.get_project_rules(task="x", cwd=str(tmp_path)) == ""

    def test_searches_parent_dirs(self, tmp_path, monkeypatch):
        (tmp_path / "AGENTS.md").write_text(SAMPLE, encoding="utf-8")
        child = tmp_path / "sub" / "deep"
        child.mkdir(parents=True)
        monkeypatch.delenv("XIAOLEI_PROJECT_RULES", raising=False)
        pcl.reset_cache()
        out = pcl.get_project_rules(task="x", cwd=str(child))
        assert "<project_rules>" in out, "应从父目录找到 AGENTS.md"


class TestInjectionChains:
    def test_v1_middleware_injects_rules(self, tmp_path, monkeypatch):
        from core.memory import project_memory as pm
        from core.memory.memory_middleware import MemoryMiddleware

        pm.set_projects_root(str(tmp_path / "projects"))
        monkeypatch.setenv("XIAOLEI_PROJECT_MEMORY_MIRROR", "0")
        monkeypatch.delenv("XIAOLEI_PROJECT_RULES", raising=False)
        monkeypatch.chdir(tmp_path)
        (tmp_path / "AGENTS.md").write_text(SAMPLE, encoding="utf-8")
        pcl.reset_cache()
        try:
            result = asyncio.run(MemoryMiddleware().get_user_context("u1", "测试"))
            assert "项目规则" in result
            assert "run_tests.sh" in result
        finally:
            pm.reset_projects_root()

    def test_v2_coordinator_injects_rules(self, tmp_path, monkeypatch):
        from core.memory import project_memory as pm
        from core.memory.coordinator import MemoryCoordinator

        pm.set_projects_root(str(tmp_path / "projects"))
        monkeypatch.setenv("XIAOLEI_PROJECT_MEMORY_MIRROR", "0")
        monkeypatch.delenv("XIAOLEI_PROJECT_RULES", raising=False)
        monkeypatch.chdir(tmp_path)
        (tmp_path / "AGENTS.md").write_text(SAMPLE, encoding="utf-8")
        pcl.reset_cache()
        try:
            result = asyncio.run(MemoryCoordinator().get_context_for_llm("u1", "测试"))
            assert "project_rules" in result
            assert "run_tests.sh" in result
        finally:
            pm.reset_projects_root()
