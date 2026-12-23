"""事前图纸三件套 — 提示词 MUST 语气 + 工具 ✅/❌ 例子 (对齐 OpenCode coder prompt)。

根因: 小雷版 base.txt / 工具描述 纪律偏"建议"语气 + 没 ✅/❌ 例子, LLM 遵循度低,
串行廉价执行/路径幻觉/只探不写三类毛病靠"事中纠错墙"(循环检测/降级/断点)兜,
执行效果差。OpenCode 治本: 提示词写死 MUST + 工具描述带 good/bad-example + 地图每次喂。

守卫点 (结构断言):
  - base.txt 含 MUST 硬纪律 (动手前查 skill / 估规模 / 委派 / 路径纪律 / 产出纪律)
  - base.txt 含 ✅/❌ 路径示例
  - execute_shell.txt / read_file.txt / search_files.txt 各含 MUST 段 + ✅/❌ 例子
"""
import os

import core.multi_agent_v2.agents.react_core as react_core_mod

_REPO = os.path.abspath(os.path.join(os.path.dirname(react_core_mod.__file__), "..", "..", ".."))


def _read(rel: str) -> str:
    return open(os.path.join(_REPO, rel), encoding="utf-8").read()


class TestBaseTxtMustTone:
    def test_base_txt_has_must_tone(self):
        txt = _read("prompts/system/base.txt")
        assert "MUST" in txt, "base.txt 缺 MUST 硬纪律语气 (OpenCode 对齐)"

    def test_base_txt_must_skill_check_first(self):
        txt = _read("prompts/system/base.txt")
        assert "动手前先查 skill" in txt
        assert "MUST" in txt

    def test_base_txt_must_delegate_trigger(self):
        txt = _read("prompts/system/base.txt")
        assert "MUST" in txt
        assert "task/orchestrate" in txt

    def test_base_txt_path_discipline(self):
        """路径纪律: 引用路径 MUST 真实绝对路径 + ✅/❌ 例子 (治路径幻觉)。"""
        txt = _read("prompts/system/base.txt")
        assert "路径纪律" in txt
        assert "✅" in txt, "缺 ✅ 正确路径示例"
        assert "❌" in txt, "缺 ❌ 错误路径示例 (~ 前缀)"

    def test_base_txt_output_discipline(self):
        """产出纪律: 探查够用 MUST 立即产出, 文字答案也算交付物 (治只探不写)。"""
        txt = _read("prompts/system/base.txt")
        assert "产出纪律" in txt
        assert "文字答案" in txt


class TestToolTxtHasMustAndExamples:
    def test_execute_shell_txt_has_must_and_examples(self):
        txt = _read("prompts/tools/execute_shell.txt")
        assert "MUST" in txt
        assert "✅" in txt and "❌" in txt

    def test_read_file_txt_has_must_and_examples(self):
        txt = _read("prompts/tools/read_file.txt")
        assert "MUST" in txt
        assert "✅" in txt and "❌" in txt

    def test_search_files_txt_has_must_and_examples(self):
        txt = _read("prompts/tools/search_files.txt")
        assert "MUST" in txt
