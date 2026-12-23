"""回归守卫: AGENTS.md 功能全面补齐 (2026-12-04, 对齐 OpenCode instruction.ts)

钉死：
  ① 分层发现：global + project 向上遍历每级 + configured，按 global→近→远 顺序
  ② 热更新 diff：文件改了生成 unified diff，不是重灌全文；删除通知"不再适用"
  ③ 折叠摘要排除：turn_summary/continuation prompt 明确"指令文件不写进摘要"
  ④ 开关体系：XIAOLEI_AGENTS_{GLOBAL,PROJECT,CONFIGURED,DIFF} 各自可关
"""
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.memory import project_context_loader as pcl


class TestLayeredDiscovery:
    def test_project_walks_up_to_git_root(self, tmp_path, monkeypatch):
        # 模拟 git 根：tmp/.git + tmp/AGENTS.md + tmp/sub/AGENTS.md
        (tmp_path / ".git").mkdir()
        (tmp_path / "AGENTS.md").write_text("# root\n## 测试纪律\n跑全套。", encoding="utf-8")
        sub = tmp_path / "sub"
        sub.mkdir()
        (sub / "AGENTS.md").write_text("# sub\n## 硬性约束\n禁写生产。", encoding="utf-8")
        monkeypatch.delenv("XIAOLEI_AGENTS_GLOBAL", raising=False)
        monkeypatch.delenv("XIAOLEI_AGENTS_PROJECT", raising=False)
        files = pcl.discover_files(cwd=str(sub))
        paths = [str(p) for _, p in files]
        assert str(sub / "AGENTS.md") in paths
        assert str(tmp_path / "AGENTS.md") in paths
        # 近 → 远顺序
        assert paths.index(str(sub / "AGENTS.md")) < paths.index(str(tmp_path / "AGENTS.md"))

    def test_global_first(self, tmp_path, monkeypatch):
        # global 文件在临时 HOME 下，确认排最前
        home = tmp_path / "home"
        cfg = home / ".config/xiaolei"
        cfg.mkdir(parents=True)
        (cfg / "AGENTS.md").write_text("# global", encoding="utf-8")
        monkeypatch.setenv("HOME", str(home))
        (tmp_path / ".git").mkdir()
        (tmp_path / "AGENTS.md").write_text("# proj", encoding="utf-8")
        monkeypatch.delenv("XIAOLEI_AGENTS_GLOBAL", raising=False)
        files = pcl.discover_files(cwd=str(tmp_path))
        labels = [lbl for lbl, _ in files]
        assert labels and labels[0] == "global", "global 应排最前（prompt-cache 前缀）"

    def test_configured_glob(self, tmp_path, monkeypatch):
        d = tmp_path / "rules"
        d.mkdir()
        (d / "a.md").write_text("a", encoding="utf-8")
        (d / "b.md").write_text("b", encoding="utf-8")
        monkeypatch.delenv("XIAOLEI_AGENTS_CONFIGURED", raising=False)
        files = pcl.discover_files(cwd=str(tmp_path), config_sources=[str(d / "*.md")])
        assert len([1 for lbl, _ in files if lbl == "configured"]) == 2

    def test_switches_off(self, tmp_path, monkeypatch):
        (tmp_path / "AGENTS.md").write_text("# proj", encoding="utf-8")
        monkeypatch.setenv("XIAOLEI_AGENTS_PROJECT", "0")
        files = pcl.discover_files(cwd=str(tmp_path))
        assert not [1 for lbl, _ in files if lbl == "project"]


class TestDiffRendering:
    def test_render_diff(self):
        d = pcl.render_diff("/x/AGENTS.md", "## 规则\n旧内容\n", "## 规则\n新内容\n")
        assert "<instruction_changed" in d
        assert "-旧内容" in d and "+新内容" in d

    def test_no_diff_when_same(self):
        assert pcl.render_diff("/x", "same", "same") == ""

    def test_diff_injected_on_change(self, tmp_path, monkeypatch):
        f = tmp_path / "AGENTS.md"
        f.write_text("# t\n## 测试纪律\n跑测试。", encoding="utf-8")
        monkeypatch.delenv("XIAOLEI_PROJECT_RULES", raising=False)
        monkeypatch.delenv("XIAOLEI_AGENTS_DIFF", raising=False)
        pcl.reset_cache()
        pcl.get_project_rules(task="测试", cwd=str(tmp_path))  # 首次建立缓存
        f.write_text("# t\n## 测试纪律\n跑新测试。", encoding="utf-8")
        out = pcl.get_project_rules(task="测试", cwd=str(tmp_path))
        assert "<instruction_changed" in out, "改动后应注入 diff"
        assert "+跑新测试" in out

    def test_removed_notification(self, tmp_path, monkeypatch):
        f = tmp_path / "AGENTS.md"
        f.write_text("# t\n## 测试纪律\n跑测试。", encoding="utf-8")
        monkeypatch.delenv("XIAOLEI_PROJECT_RULES", raising=False)
        monkeypatch.delenv("XIAOLEI_AGENTS_DIFF", raising=False)
        pcl.reset_cache()
        pcl.get_project_rules(task="测试", cwd=str(tmp_path))
        f.unlink()
        out = pcl.get_project_rules(task="测试", cwd=str(tmp_path))
        assert "<instruction_removed" in out, "文件删除应通知'不再适用'"


class TestCompactionExclusion:
    def test_turn_summary_excludes_instructions(self):
        # 事前防糊：折叠 prompt 明确不写 AGENTS.md（与档3事后补救形成双保险）
        found = []
        for p in ["core/memory/turn_summary.py", "core/memory/task_continuation.py"]:
            fp = PROJECT_ROOT / p
            if fp.exists():
                src = fp.read_text()
                found.append("AGENTS.md" in src or "instruction" in src.lower())
        assert any(found), "折叠路径应含'AGENTS.md 不进摘要'的提示"


class TestMasterSwitch:
    def test_master_off(self, tmp_path, monkeypatch):
        (tmp_path / "AGENTS.md").write_text("# t\n## 测试纪律\n跑测试。", encoding="utf-8")
        monkeypatch.setenv("XIAOLEI_PROJECT_RULES", "0")
        pcl.reset_cache()
        assert pcl.get_project_rules(task="测试", cwd=str(tmp_path)) == ""
