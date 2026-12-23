"""真·LLM 端到端复现 — 2026-10-19 两次事故场景（百度热搜 / 项目分析）

目的: 在真实 LLM 下验证「事实锚定循环守卫」改造的效果:
  事故1: 反复 write_file 改报告（内容在变=有进展）→ 不再被"写 10 次"误杀
  事故2: 反复 read_file 同一文件（穿插读别的文件）→ 不再被"读 5 次"误杀

用法:
  XIAOLEI_REAL_LLM=1 python -m pytest tests/v2/test_real_incident_replay.py -v -s --tb=short
"""
import asyncio
import os
import sys
import pytest
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

pytestmark = [pytest.mark.asyncio, pytest.mark.real_llm]


def _summarize(result: dict) -> str:
    """把一次 run_react 结果压成可读摘要（不打印全量）"""
    tool_results = result.get("tool_results") or []
    tools = [r.get("tool_call", {}).get("name", "") for r in tool_results]
    counter = Counter(tools)
    kill_markers = [
        "循环检测", "已被写入", "已被读取", "探查被拒", "反复写入被拦截",
        "middleware_kill", "loop_check_force_stop",
    ]
    killed = any(
        any(m in str(r.get("result", "")) for m in kill_markers)
        for r in tool_results
    ) or str(result.get("exit_reason", "")).startswith("middleware_kill")
    answer = str(result.get("final_answer", "") or result.get("output", ""))
    return (
        f"success={result.get('success', False)} "
        f"exit_reason={result.get('exit_reason', '')} "
        f"工具调用总数={len(tools)} "
        f"分布={dict(counter)} "
        f"被循环检测拦截={killed} "
        f"最终答案长度={len(answer)}\n"
        f"答案开头: {answer[:200]!r}"
    )


# ── 事故1: 百度热搜 ──────────────────────────────────────────────
# 原始事故: 31 次调用 / 重复 18 / 被中间件 Layer 5 "文件写入 10 次" 硬杀
# 期望改后: 任务完成（报告写全），不再被循环检测中途强杀

DESKTOP = os.path.expanduser("~/Desktop")
INCIDENT1_REPORT = os.path.join(DESKTOP, "incident1_replay_report.html")


async def test_incident1_baidu_hot_search_no_false_kill():
    """事故1复现: 搜索百度热搜 → 生成报告。断言: 不被循环检测误杀"""
    from core.multi_agent_v2.agents.react_core import run_react
    if os.path.exists(INCIDENT1_REPORT):
        os.remove(INCIDENT1_REPORT)
    result = await run_react(
        task_description=f"搜索百度热搜，并把结果整理成一份 HTML 报告写到 {INCIDENT1_REPORT}",
        max_rounds=10,
    )
    print("\n" + "═" * 60)
    print("事故1（百度热搜）复现结果:")
    print(_summarize(result))
    print("═" * 60)
    # 核心断言: 不是被循环检测杀掉的
    exit_reason = str(result.get("exit_reason", ""))
    assert not exit_reason.startswith("middleware_kill"), (
        f"❌ 仍被中间件循环检测误杀: exit_reason={exit_reason}\n{_summarize(result)}"
    )
    wr = [r for r in (result.get("tool_results") or [])
          if r.get("tool_call", {}).get("name") in ("write_file", "edit_file")
          and r.get("success")]
    assert wr, "至少应有一次成功的写入"
    # 交付物存在且非空
    assert os.path.exists(INCIDENT1_REPORT), f"报告未生成: {INCIDENT1_REPORT}"
    with open(INCIDENT1_REPORT, encoding="utf-8") as f:
        content = f.read()
    assert len(content) > 2000, f"报告太小: {len(content)} 字符"
    # 没有 section 门禁的"空骨架"
    from core.multi_agent_v2.tools.report_check import empty_report_sections
    assert not empty_report_sections(content), (
        "报告 section 未填充（空骨架）: " + str(empty_report_sections(content))
    )


# ── 事故2: 项目分析 ──────────────────────────────────────────────
# 原始事故: 50 次调用 / 被中间件 Layer 6a "README 已被读取 5 次无写入" 硬杀
# 期望改后: 分析完成，不再被读循环误杀

PROJECT_DIR = "/Volumes/应用及项目扩展/claude-code-best-practice-main"


async def test_incident2_project_analysis_no_false_kill():
    """事故2复现: 分析一个多文档项目。断言: 不被读循环误杀，产出分析"""
    from core.multi_agent_v2.agents.react_core import run_react
    result = await run_react(
        task_description=f"分析 {PROJECT_DIR} 这个项目，给我一份结构化分析总结",
        max_rounds=10,
    )
    print("\n" + "═" * 60)
    print("事故2（项目分析）复现结果:")
    print(_summarize(result))
    print("═" * 60)
    exit_reason = str(result.get("exit_reason", ""))
    assert not exit_reason.startswith("middleware_kill"), (
        f"❌ 仍被中间件循环检测误杀: exit_reason={exit_reason}\n{_summarize(result)}"
    )
    answer = str(result.get("final_answer", "") or result.get("output", ""))
    assert len(answer) > 300, f"分析太短: {len(answer)}"
    assert "由于任务中途终止" not in answer, "答案里仍带'中途终止'字样（仍是被迫收尾）"
