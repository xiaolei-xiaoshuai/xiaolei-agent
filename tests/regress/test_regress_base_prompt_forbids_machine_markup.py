"""回归守卫: 系统提示词明令禁止「把工具调用/结果写成机器记号文本」(2026-12-15 5487d822 治本)。

现场: 模型在 thinking 与最终答案里伪造 <tool_result> 外壳的「update_goal 成功记录」,
把计划脚手架包进去当整轮唯一输出 (0 工具调用, 假完成)。检测器 (tool_parser) 是
事后防线, 提示词是事前防线 —— 规则缺席时变体只会越换越多。
本守卫钉死 base.txt 的硬规则在场且语气为 MUST/禁止, 不许被后续 prompt 重构洗掉。
"""
import os

from core.multi_agent_v2.agents import react_core


def _repo_root() -> str:
    root = os.path.dirname(react_core.__file__)
    for _ in range(3):  # core/multi_agent_v2/agents → 仓根
        root = os.path.dirname(root)
    return root


def test_base_prompt_forbids_machine_markup_in_text():
    with open(os.path.join(_repo_root(), "prompts", "system", "base.txt"),
              encoding="utf-8") as f:
        text = f.read()
    # 规则必须在场: 点名新变体外壳 + 老记号 + 原生工具调用出路
    assert "<tool_result>" in text
    assert "<function_calls>" in text
    assert "<invoke>" in text
    assert "原生工具调用" in text
    # 语气必须是硬规则 (MUST/禁止), 不是建议
    rule_line = next(ln for ln in text.splitlines() if "<tool_result>" in ln)
    assert ("禁止" in rule_line) or ("MUST" in rule_line)
