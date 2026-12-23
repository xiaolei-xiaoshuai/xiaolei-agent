"""回归: 思维链「复杂任务先写计划」+ <thinking> 折叠展示 (2026-11-13)。

根因/现状:
  1. base.txt 只有一句「工具调用前 <thinking> 里写 ≤50 词推理」—— 长短任务同一档
     「意图注释」, 复杂多步任务没有升级「先规划」(对标 OpenCode TS 的 reasoning
     effort 分档 / Claude Code extended thinking: 大任务思考更深)。
  2. ReasoningMiddleware.on_plan_check 把 <thinking> 前 200 字直接 dump 到终端
     (对齐 OpenCode/Claude Code 应是**折叠展示**: 一行标记, 不刷屏; 全量思考链
     已归档 artifacts/reasoning.md, 要翻旧账看那里)。

修法:
  - base.txt「Think before acting」: 复杂/多步任务 MUST 先在 <thinking> 写 1-3 句
    计划 (目标/子任务分解/第一步/主要风险) 再动手; 简单单步调用保持 ≤50 词短意图;
    「NEVER include <thinking> blocks in final answer」保留 (2026-09-20 泄漏教训)。
  - ReasoningMiddleware.on_plan_check: dump 200 字 → 一行折叠标记 `💭 思考 · N 字`。

守卫目标 (hermetic):
  1) thinking.txt 含复杂任务升级计划措辞 (复杂 + 分解 + 计划/规划), 且保留 ≤50 词短意图行
  2) base.txt 保留「NEVER include <thinking> blocks in your final answer」
  3) ReasoningMiddleware 不再 dump 200 字片段, 有折叠标记行 (💭)
  4) thinking.txt「## 思考框架」仍只出现一次 (identity_anchor 既有守卫语义)

  迁移注记 (2026-11-16): P1 条件 prompt 架构把 thinking 框架移入独立的
  system/thinking.txt, 仅 ctx.thinking_mode=True 时注入 (守卫
  test_regress_thinking_conditional_prompt)。本测试的「复杂任务计划 / 思考框架」
  断言从 base.txt 迁到 thinking.txt；base.txt 只保留简短泄漏护栏行。
"""
import inspect
import os

import core.multi_agent_v2.agents.react_core as react_core_mod
from core.multi_agent_v2.agents.middlewares import ReasoningMiddleware

_REPO = os.path.abspath(os.path.join(os.path.dirname(react_core_mod.__file__), "..", "..", ".."))


def _read(rel: str) -> str:
    return open(os.path.join(_REPO, rel), encoding="utf-8").read()


def test_base_txt_escalates_planning_for_complex_tasks():
    """复杂/多步任务必须升级成「先写计划」, 不是所有任务同一档 50 词注释。

    P1 条件 prompt 架构 (2026-11-16): thinking 框架在 system/thinking.txt,
    非 base.txt。"""
    txt = _read("prompts/system/thinking.txt")
    assert "复杂任务计划" in txt, "缺「复杂任务计划」升级段 (复杂/多步 → 先写计划)"
    assert "计划" in txt, "缺「先写计划」措辞"
    assert "分解" in txt, "计划必须含子任务分解"
    # 简单单步调用的短意图行必须保留 (不能一刀切加长) — 兼容「≤ 50 words」/「≤ 50 词」
    assert "≤ 50" in txt, "简单单步调用的短意图行必须保留 (不能一刀切加长)"


def test_base_txt_thinking_leak_guard_kept():
    """<thinking> 不许泄漏进最终答复 (2026-09-20 Baidu 热搜会话教训, 不许顺走)。"""
    txt = _read("prompts/system/base.txt")
    assert "NEVER include <thinking> blocks in your final answer" in txt


def test_reasoning_middleware_collapsed_display():
    """折叠展示: 一行 💭 标记, 不再 dump 前 200 字 (OpenCode/Claude Code 同款取舍)。"""
    src = inspect.getsource(ReasoningMiddleware.on_plan_check)
    assert "💭" in src, "折叠标记行缺失"
    assert "[:200]" not in src, "200 字片段 dump 不许回来"
    assert "Thought: {txt}" not in src, "旧 dump 文案不许回来"


def test_base_txt_think_before_acting_single_block():
    """思考段头不重复 (与 identity_anchor 守卫同语义, 防改着改着复制了一份)。

    迁移注记 (2026-11-14): 原英文 'Think before acting:' 块已被并行线重构成
    「## 思考框架 + ## 复杂任务计划」两段, 「不重复」语义迁到新段头。
    2026-11-16: P1 条件 prompt 架构把这些段头移入 thinking.txt, 本断言随之迁移。
    """
    txt = _read("prompts/system/thinking.txt")
    assert txt.count("## 思考框架") == 1, "「## 思考框架」段头不应重复"
    assert txt.count("## 复杂任务计划") == 1, "「## 复杂任务计划」段头不应重复"
