"""回归: JS Workflow 跨阶段上下文注入前剥离 <thinking> 块。

根因 (2026-09-20 审计, ~/.xiaolei/goals 实测): 前序阶段 LLM 输出被截断时
残留未闭合 <thinking> 碎片, js_workflow 把 str(output)[:3000] 原样注入下一阶段
任务文本 ("Star增速: <thinking> 我已经反复抓取..."), 污染后续阶段输入。
"""
from core.multi_agent_v2.workflow.js_workflow import _strip_thinking_blocks


def test_closed_pair_removed():
    assert _strip_thinking_blocks("A <thinking>草稿</thinking> B") == "A  B"  # 块删除, 两侧原文保留 (含原双空格)


def test_unclosed_tail_truncated():
    out = _strip_thinking_blocks("数据: X <thinking>我正在分析…")
    assert "thinking" not in out
    assert out == "数据: X"


def test_plain_text_untouched():
    assert _strip_thinking_blocks("正常报告 123") == "正常报告 123"


def test_injection_site_wired():
    """回归锚: 阶段结果注入处必须走 _strip_thinking_blocks (改回裸 str(output) 会复发)。"""
    src = open("core/multi_agent_v2/workflow/js_workflow.py", encoding="utf-8").read()
    assert "_strip_thinking_blocks(str(output))" in src
