"""回归守卫: 工程化能力档2 —— project_briefing 项目护照 (2026-12-04)

钉死：
  ① 纯函数从 AGENTS.md 提取 技术栈/测试命令/目录红线/参考写法
  ② format_briefing_block 渲染 + 空内容不渲染
  ③ project_briefing 工具注册 + handler
  ④ spawn 的 full_task 注入项目护照（有回滚开关）
"""
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.memory import project_briefing as pb


AGENTS = """# 指南

## 测试纪律
scripts/run_tests.sh 必须 exit 0；也可 `python -m pytest tests/`。
禁止用 pytest -q 单次绿冒充本轮验收。

## 硬性约束
别动 core/mcp/plugin_bridge.py（他人工作线）。
禁止真实写生产目录 ~/.xiaolei/。

## 参考写法
照抄 `app/tools/class.yaml` 与 `tests/test_class_write.py` 的结构。
"""


class TestBriefingExtraction:
    def test_test_commands(self):
        cmds = pb.extract_test_commands(AGENTS)
        assert any("run_tests.sh" in c for c in cmds)
        assert any("pytest" in c for c in cmds)

    def test_boundaries(self):
        b = pb.extract_boundaries(AGENTS)
        assert any("plugin_bridge" in x for x in b)

    def test_boundaries_only_from_hard_sections(self):
        # 普通叙述句里的"禁止/不许回来"不是红线（那是历史 bug 复盘）
        text = (
            "## 硬性约束\n- **禁止写生产目录** `~/.xiaolei/`\n\n"
            "## 某 bug 复盘\n当时不许回来；守卫 tests/xxx.py 修好了。"
        )
        b = pb.extract_boundaries(text)
        assert any("生产目录" in x for x in b)
        assert not any("不许回来" in x for x in b), "普通叙述句不应误当红线"
        assert not any("**" in x for x in b), "不应残留 markdown 粗体噪音"

    def test_reference_only_from_signal_lines(self):
        text = (
            "## 测试纪律\nflaky: `tests/perf_guards/test_scale_shape.py` 偶发红\n\n"
            "## 硬性约束\n参考写法照抄 `app/tools/class.yaml` 的结构"
        )
        refs = pb.extract_reference_files(text)
        assert "app/tools/class.yaml" in refs
        assert "tests/perf_guards/test_scale_shape.py" not in refs, "flaky 清单不是参考写法"

    def test_reference_files(self):
        refs = pb.extract_reference_files(AGENTS)
        assert any("class.yaml" in r for r in refs)
        assert any("test_class_write.py" in r for r in refs)

    def test_detect_stack(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        (tmp_path / "package.json").write_text("", encoding="utf-8")
        stack = pb.detect_stack(str(tmp_path))
        assert "Python" in stack and "Node/npm" in stack

    def test_build_from_agents_text(self, tmp_path):
        b = pb.build_project_briefing(cwd=str(tmp_path), agents_text=AGENTS)
        assert b["has_agents_md"] is True
        assert b["test_commands"]

    def test_format_block(self):
        b = pb.build_project_briefing(cwd="/x", agents_text=AGENTS)
        block = pb.format_briefing_block(b)
        assert "<project_briefing>" in block
        assert "验收命令" in block
        assert "目录/文件红线" in block

    def test_empty_no_block(self):
        assert pb.format_briefing_block({"stack": [], "test_commands": [], "boundaries": [], "reference_files": []}) == ""


class TestBriefingTool:
    def test_registered(self):
        from core.multi_agent_v2.tools.tool_registry import _SANDBOX_TOOL_DEFS
        assert any(t.name == "project_briefing" for t in _SANDBOX_TOOL_DEFS)

    def test_handler(self, tmp_path, monkeypatch):
        import asyncio
        from core.multi_agent_v2.tools import tool_registry as tr
        (tmp_path / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
        (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
        r = asyncio.run(tr._handle_project_briefing({"path": str(tmp_path)}))
        assert r.get("ok") is True
        assert "project_briefing" in str(r) or "验收命令" in str(r)


class TestSubagentInjection:
    def test_spawn_injects_briefing(self):
        src = (PROJECT_ROOT / "core/multi_agent_v2/agents/subagent/spawn.py").read_text()
        assert "get_briefing_block" in src
        assert "XIAOLEI_PROJECT_BRIEFING" in src
        assert "<project_briefing>" in pb.format_briefing_block(
            pb.build_project_briefing(cwd=str(PROJECT_ROOT), agents_text=AGENTS)
        )
