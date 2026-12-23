"""回归守卫: 共有开发经验文件发现 (2026-12-20)

OpenCode / Claude Code / Codex 共有的"怎么做项目"文件不再只认 AGENTS.md：
默认 AGENTS.md + CLAUDE.md + .cursorrules + GEMINI.md，XIAOLEI_AGENTS_FILES
逗号分隔可覆盖。

钉死：
  ① 默认文件名列表 + env 覆盖（空/非法回退默认）
  ② discover_files 每层每个文件名都发现，global → 近 → 远顺序稳定
  ③ XIAOLEI_AGENTS_{GLOBAL,PROJECT} 开关仍各自生效
  ④ get_project_rules 把多份文件的相关节都注入
  ⑤ 注入标题泛化（不再写死 "·AGENTS.md"）
  ⑥ 折叠摘要提示语泛化（仍保留 AGENTS.md 关键字，旧守卫不破）
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.memory import project_context_loader as pcl

DEFAULT_NAMES = ("AGENTS.md", "CLAUDE.md", ".cursorrules", "GEMINI.md")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in (
        "XIAOLEI_AGENTS_FILES", "XIAOLEI_AGENTS_GLOBAL", "XIAOLEI_AGENTS_PROJECT",
        "XIAOLEI_AGENTS_CONFIGURED", "XIAOLEI_PROJECT_RULES", "XIAOLEI_AGENTS_DIFF",
    ):
        monkeypatch.delenv(k, raising=False)
    pcl.reset_cache()
    yield
    pcl.reset_cache()


class TestFileNames:
    def test_defaults(self):
        assert pcl._instruction_files() == DEFAULT_NAMES

    def test_env_override(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENTS_FILES", "AGENTS.md, CLAUDE.md")
        assert pcl._instruction_files() == ("AGENTS.md", "CLAUDE.md")

    def test_empty_env_falls_back(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENTS_FILES", "   ")
        assert pcl._instruction_files() == DEFAULT_NAMES


class TestDiscovery:
    def test_all_common_files_discovered(self, tmp_path):
        (tmp_path / ".git").mkdir()
        for n in DEFAULT_NAMES:
            (tmp_path / n).write_text(f"# {n}\n## 硬性约束\n规则 {n}。", encoding="utf-8")
        names = [p.name for _, p in pcl.discover_files(cwd=str(tmp_path))]
        assert names == list(DEFAULT_NAMES)

    def test_order_global_then_near_then_far(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        cfg = home / ".config/xiaolei"
        cfg.mkdir(parents=True)
        (cfg / "AGENTS.md").write_text("global", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        (tmp_path / ".git").mkdir()
        (tmp_path / "AGENTS.md").write_text("root", encoding="utf-8")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "CLAUDE.md").write_text("sub", encoding="utf-8")
        files = pcl.discover_files(cwd=str(sub))
        assert [lbl for lbl, _ in files] == ["global", "project", "project"]
        assert [p.name for _, p in files] == ["AGENTS.md", "CLAUDE.md", "AGENTS.md"]

    def test_switches_still_work(self, tmp_path, monkeypatch):
        (tmp_path / "AGENTS.md").write_text("a", encoding="utf-8")
        (tmp_path / "CLAUDE.md").write_text("c", encoding="utf-8")
        monkeypatch.setenv("XIAOLEI_AGENTS_PROJECT", "0")
        assert not [1 for lbl, _ in pcl.discover_files(cwd=str(tmp_path)) if lbl == "project"]

    def test_global_switch_still_works(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        cfg = home / ".config/xiaolei"
        cfg.mkdir(parents=True)
        (cfg / "CLAUDE.md").write_text("global", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XIAOLEI_AGENTS_GLOBAL", "0")
        assert not [1 for lbl, _ in pcl.discover_files(cwd=str(tmp_path)) if lbl == "global"]

    def test_env_controls_which_files(self, tmp_path, monkeypatch):
        (tmp_path / "AGENTS.md").write_text("a", encoding="utf-8")
        (tmp_path / "CLAUDE.md").write_text("c", encoding="utf-8")
        monkeypatch.setenv("XIAOLEI_AGENTS_FILES", "CLAUDE.md")
        names = [p.name for _, p in pcl.discover_files(cwd=str(tmp_path))]
        assert names == ["CLAUDE.md"]


class TestInjection:
    def test_rules_from_all_files(self, tmp_path):
        for n in ("AGENTS.md", "CLAUDE.md"):
            (tmp_path / n).write_text(f"# t\n## 硬性约束\n禁止 {n} 违法。", encoding="utf-8")
        out = pcl.get_project_rules(task="测试", cwd=str(tmp_path))
        assert "<project_rules>" in out
        assert "AGENTS.md" in out and "CLAUDE.md" in out

    def test_injection_title_generic(self):
        from core.memory import memory_middleware as mm
        src = Path(mm.__file__).read_text(encoding="utf-8")
        assert "【项目规则·AGENTS.md】" not in src
        assert "【项目规则】" in src

    def test_continuation_hint_generic(self):
        src = (PROJECT_ROOT / "core/memory/task_continuation.py").read_text(encoding="utf-8")
        assert "项目规则(AGENTS.md/CLAUDE.md 等)" in src
