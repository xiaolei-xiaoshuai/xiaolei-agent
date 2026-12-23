# tests/regress/test_regress_project_memory_prompt.py
"""项目级长期记忆的提示词接线守卫（纯文本断言，零 IO）。

光注册工具 + 注入上下文不够——LLM 必须被告知：
  ① 何时该主动调 project_memory_save（工具描述文件）；
  ② 如何理解注入的 <memory type=project> 块（base.txt 记忆模型段）；
本守卫防止这两处提示词被误删，否则功能会「管道通、大模型不用」。

遵循既有 test_regress_memory_model_prompt.py 的结构断言口径（段头唯一、add-only）。
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]


def _base() -> str:
    return (_ROOT / "prompts" / "system" / "base.txt").read_text(encoding="utf-8")


def _tool_desc() -> str:
    return (_ROOT / "prompts" / "tools" / "project_memory_save.txt").read_text(encoding="utf-8")


class TestProjectMemoryToolDesc:
    def test_tool_desc_exists_and_nontrivial(self):
        t = _tool_desc()
        assert len(t) > 300, "工具描述过短，LLM 无法判断何时用"

    def test_tool_desc_teaches_when_to_use(self):
        t = _tool_desc()
        assert "WHEN TO USE" in t
        assert "用户说" in t or "记住" in t, "必须教「用户明说记住就写」"

    def test_tool_desc_covers_four_categories(self):
        t = _tool_desc()
        for cat in ("project", "user", "feedback", "reference"):
            assert cat in t, f"工具描述缺 {cat} 类说明"
        assert "Reason:" in t and "Scope:" in t, "feedback 必须教导含 Reason/Scope"


class TestProjectMemoryBaseInstruction:
    def test_project_memory_explained_in_base(self):
        t = _base()
        assert "<memory type=project>" in t
        assert "【项目记忆】" in t, "旧路径注入块也要被解释"

    def test_active_save_instruction_present(self):
        t = _base()
        assert "project_memory_save" in t, "base.txt 必须教主动调用写入工具"
        assert "主动" in t and "不是指令" in t

    def test_headers_still_unique(self):
        # 新增的是 ### 子标题，不得破坏 ## 段头唯一性（对齐既有守卫）
        headers = re.findall(r"^##\s+(.+)$", _base(), re.MULTILINE)
        assert len(headers) == len(set(headers)), f"重复段头: {headers}"


class TestToolDefWiring:
    def test_build_tool_def_reads_prompt_file(self):
        import inspect
        from core.memory.project_memory_tool import build_tool_def
        src = inspect.getsource(build_tool_def)
        assert "get_tool_desc" in src, "工具描述必须走 prompt 文件而非硬编码"
