"""回归: final_answer 定稿净化 + 幽灵工具提示词 (2026-09-20 "执行乱" 审计)。

根因: 1) 系统提示要求 LLM 在工具调用前输出 <thinking> 推理, 但中断路径
   (middleware kill / 轮次耗尽) 把思考碎片 + 中间态文本原样泄漏成最终答案
   (Baidu 热搜会话: "<thinking>...我先获取..."; deepseek-harness 会话:
   "I'll continue the analysis...");
   2) _PENDING_INTENT_RE 漏掉 "I'll" / "我先" 开头的中间态 → 兜底层1放行;
   3) prompts/system/base.txt 指令 LLM 优先用 codegraph_* 五个工具 —
   工具注册表里根本不存在 → LLM 幻觉调用, 执行跑偏; explore.txt 引用的
   Glob/Grep/Read/Bash 也是别的系统的工具名。
"""
from core.multi_agent_v2.agents.text_utils import strip_thinking_blocks
from core.multi_agent_v2.agents.react_core import _is_interim_statement

# ── thinking 剥离 (双事故原文) ──

def test_baidu_thinking_leak_stripped():
    raw = ("<thinking>\n我需要先确认现有骨架文件的实际内容。策略：先获取更完整的数据。\n</thinking>\n\n"
           "我先获取一份更完整的百度热搜实时榜单数据。")
    assert strip_thinking_blocks(raw) == "我先获取一份更完整的百度热搜实时榜单数据。"


def test_unclosed_thinking_tail_stripped():
    assert strip_thinking_blocks("数据: X <thinking>我正在分析…") == "数据: X"


def test_answer_with_thinking_and_delivery_keeps_delivery():
    out = strip_thinking_blocks("<thinking>想了一下</thinking>\n✅ 分析报告已生成: /tmp/r.html")
    assert out == "✅ 分析报告已生成: /tmp/r.html"


def test_plain_answer_untouched():
    assert strip_thinking_blocks("正常回答 123") == "正常回答 123"


# ── 中间态声明识别 (兜底层1 双保险) ──

def test_english_interim_rejected():
    assert _is_interim_statement("I'll continue the analysis by directly collecting the remaining structural information using shell commands.")


def test_chinese_interim_rejected():
    assert _is_interim_statement("我先获取一份更完整的百度热搜实时榜单数据。")


def test_completed_answer_not_interim():
    assert not _is_interim_statement("分析完成，报告已生成 ✅ 保存至 ~/Desktop/report.html")


# ── 接线锚 (改回旧逻辑即复发) ──

def test_react_core_wires_sanitize_and_interim():
    import re as _re
    src = open("core/multi_agent_v2/agents/react_core.py", encoding="utf-8").read()
    # 2026-11-30 T5: import 行允许带多个名字 (8cd31e59 加了 humanize_tool_intent),
    # 钉「strip_thinking_blocks 来自 .text_utils」而非钉整行字面量。
    _m = _re.search(r"from \.text_utils import ([^\n]+)", src)
    assert _m, "react_core 必须 import .text_utils"
    assert "strip_thinking_blocks" in _m.group(1), "strip_thinking_blocks 必须来自 .text_utils"
    assert "strip_thinking_blocks(_last_reply)" in src, "兜底层1 必须剥离 thinking"
    assert "not _is_interim_statement(_last_reply)" in src, "兜底层1 必须补中间态检查"


def test_base_txt_no_ghost_tools():
    """不变量: 不得把 codegraph_* 当作"必须优先"的硬指令 (它是可选 MCP 工具,
    未连接时 LLM 按硬指令调用会落空空转 — 2026-09-20 审计实证)。
    允许条件性提及, 但工具映射必须落到恒可用的内置工具。"""
    src = open("prompts/system/base.txt", encoding="utf-8").read()
    assert "codegraph_explore FIRST" not in src, "codegraph 不得再是硬指令"
    assert "analyze_project_structure" in src, "必须映射到恒可用的内置工具"


def test_explore_txt_uses_real_tool_names():
    src = open("prompts/agents/explore.txt", encoding="utf-8").read()
    assert "Use Glob" not in src and "Use Bash" not in src, "explore.txt 仍引用他系统工具名"
    assert "search_files" in src and "execute_shell" in src
