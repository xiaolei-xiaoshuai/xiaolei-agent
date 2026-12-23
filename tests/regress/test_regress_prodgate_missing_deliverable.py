"""P0-prodgate 回归: 产出型任务"零交付 + 问句收尾"不再假完成。

根因 (react_core.py 收尾咽喉点, ~2560):
  无 plan 纯 ReAct 路径下, 收尾 LLM 总结常以"是否需要我现在生成该文件？"
  这类问句收尾, 被当 final_answer 放行, 任务却一个文件都没写就标记完成。
  真实日志 session 138c032c: 用户要"在桌面生成 汇总报告.html", agent 只读了
  5 个文件就回"是否需要我现在生成该 HTML 文件？", 任务 complete, HTML 未生成。

修复位置:
  - core/multi_agent_v2/agents/react_core.py: _PRODUCTION_KEYWORDS /
    _production_gate() 纯函数 + 收尾前调用门 (exit_reason=production_gate_no_deliverable)

守卫目标 (纯函数断言, hermetic 不碰 ~/.xiaolei / 外网):
  1) 要文件 + 没写文件 + 问句收尾  → 三标志 (True, False, True)
  2) 要文件 + 写了文件             → has_deliverable True
  3) 要文件 + 没写 + 陈述句收尾     → used_question_closing False (不误伤纯文本结论)
  4) 非产出型任务(闲聊)            → is_production False
  5) 否定句"不要写文件"           → is_production False (被 _PROD_NEGATIONS 拦)
  6) 大小写归一: HTML/生成 英文命中  → is_production True
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import _production_gate


def _ctx(task, final_answer="", write_ok=True, extra_tools=()):
    tool_results = []
    if extra_tools:
        tool_results.extend(extra_tools)
    ns = SimpleNamespace()
    ns.task_description = task
    ns.tool_results = tool_results
    ns.final_answer = final_answer
    return ns


def _write_result(path="/Users/x/Desktop/汇总报告.html", success=True):
    return {"tool_call": {"name": "write_file"}, "success": success, "result": path}


def test_question_closing_zero_delivery_flags():
    # 1) 要文件 + 没写 + 问句收尾
    c = _ctx("总结这些问题并在桌面生成汇总报告.html",
             final_answer="以下是总结……\n\n是否需要我现在生成该 HTML 文件？")
    is_prod, has_deliv, used_q = _production_gate(c)
    assert is_prod is True
    assert has_deliv is False
    assert used_q is True, "问句收尾必须被识别为 used_question_closing"


def test_deliverable_written_suppresses_flag():
    # 2) 要文件 + 写了文件 → has_deliverable True
    c = _ctx("在桌面生成汇总报告.html",
             final_answer="是否需要我现在生成该 HTML 文件？",
             extra_tools=(_write_result(),))
    _, has_deliv, _ = _production_gate(c)
    assert has_deliv is True, "write_file 成功必须算已交付"


def test_statement_closing_not_flagged():
    # 3) 要文件 + 没写 + 陈述句(非问句)收尾 → 不误伤纯文本分析结论
    c = _ctx("分析这个项目并给出结论",
             final_answer="结论: 该项目是 X 架构, 主要风险是 Y。")
    _, _, used_q = _production_gate(c)
    assert used_q is False, "陈述句结论不应触发问句收尾标志"


def test_chat_is_not_production():
    # 4) 非产出型(闲聊)→ is_production False
    c = _ctx("今天天气怎么样", final_answer="今天晴天。")
    is_prod, _, _ = _production_gate(c)
    assert is_prod is False


def test_negated_file_request_not_production():
    # 5) 否定句 "不要写文件" → 被 _PROD_NEGATIONS 拦, is_production False
    c = _ctx("分析这些文件, 不要写文件, 直接口头回答即可",
             final_answer="好的, 结论是……")
    is_prod, _, _ = _production_gate(c)
    assert is_prod is False, "明确不要写文件的任务不能判为产出型"


def test_english_and_html_keywords_hit():
    # 6) 英文/HTML 关键词也命中产出型
    c = _ctx("generate an HTML report on the desktop", final_answer="ok?")
    is_prod, has_deliv, used_q = _production_gate(c)
    assert is_prod is True, "generate/html 英文关键词必须命中"
    assert has_deliv is False
    assert used_q is True, "英文问句 ok? 也算问句收尾"
