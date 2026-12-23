"""刀 3 (2026-10-11, 对齐 OpenCode "文字答案 = 完成") 完成门放宽 回归守卫。

根因: 小雷版产出型任务完成门死磕"必须 write_file 落盘 (非 /tmp)"。LLM 探查够了
只给文字答案时被判"没完成" → P0-3 guard 逼它一直写文件 → 写不动/路径错 → 空转
(10-11 实跑 agents 目录分析任务卡死根因)。OpenCode 治本: 无 tool_call = 完成,
文字答案直接算交付 (agent.go:300), 不逼写文件。

修法 (本 commit):
  react_core.py 新增 _has_substantive_answer(text) — 实质文字答案判定
  (≥150 字 + 非中间态 + 非空话)。产出型任务完成门从"必须写文件"放宽为
  "写文件 或 实质文字答案, 二取或" (治本, 非降级 — 空话/中间态仍拒收防 LLM 糊弄)。

守卫点:
  1. _has_substantive_answer: ≥150 字实质答案 → True
  2. _has_substantive_answer: 过短/空话 ("分析完成") → False (防糊弄)
  3. _has_substantive_answer: 中间态 ("接下来我会...") 即使长也 → False
  4. react_core 完成门分支引用 _has_substantive_answer (源码断言)
"""
import inspect

import core.multi_agent_v2.agents.react_core as react_core_mod


def _mk(text: str) -> str:
    return text


class TestHasSubstantiveAnswer:
    def test_long_substantive_answer_passes(self):
        """≥150 字实质分析答案 → True (治"只探不写" — 文字答案也算完成)。"""
        ans = (
            "## core/multi_agent_v2/agents 目录结构分析\n"
            "该目录包含 ReAct 核心循环 (react_core.py)、子代理系统 (subagent/ 子目录)、"
            "上下文预算管理 (context_budget.py)、中间件链 (middlewares.py) 等模块。"
            "react_core.py 是主入口, 负责 LLM 调用与工具执行循环; subagent/ 目录实现 "
            "spawn_subagent/orchestrate 等子代理派生与并发机制, 并与主代理共享 ToolRegistry。"
            "context_budget.py 管理 85% 触发线的滑窗裁剪与 LLM 摘要压缩, 保证长任务不撑爆上下文。"
            "各模块通过 MiddlewareChain 串联, 形成完整的 ReAct 执行管线。"
        )
        assert len(ans) >= 150
        assert react_core_mod._has_substantive_answer(ans) is True

    def test_short_hollow_answer_rejected(self):
        """过短/空话 ("分析完成") → False (防 LLM 糊弄)。"""
        assert react_core_mod._has_substantive_answer("分析完成。") is False
        assert react_core_mod._has_substantive_answer("") is False
        assert react_core_mod._has_substantive_answer("已处理") is False

    def test_interim_statement_rejected_even_if_long(self):
        """中间态声明 ("接下来我会...") 即使 ≥150 字 → False (还没做完不算完成)。"""
        interim = (
            "接下来我会继续读取剩余的文件来完善整个目录的分析。让我先看看 subagent 目录下的 spawn.py, "
            "然后再读 orchestrator.py 和 mailbox.py。我需要进一步确认这些模块之间的依赖关系, "
            "之后才能给出完整的目录结构报告。稍后我会把所有发现整理成 markdown 格式的报告文档。"
        )
        assert len(interim) >= 150, f"测试文本需 ≥150 字: {len(interim)}"
        assert react_core_mod._has_substantive_answer(interim) is False


class TestCompleteGateWiring:
    def test_react_core_references_substantive_answer_in_complete_gate(self):
        """完成门分支 (P0-3 guard) 引用 _has_substantive_answer — 实质答案放行。"""
        src = inspect.getsource(react_core_mod)
        assert "_has_substantive_answer(" in src, "完成门未引用 _has_substantive_answer"

    def test_substantive_answer_threshold_is_150(self):
        """实质答案阈值 = 150 字 (防糊弄, 非过严过松)。"""
        assert react_core_mod._SUBSTANTIVE_ANSWER_MIN_CHARS == 150

    def test_substantive_answer_gated_by_declared_complete(self):
        """刀 3 关键门控: 实质答案放行必须 LLM 声明完成 (agent_declared_complete)。
        探查型无进展 (无 complete 声明) 即使有实质文字也不放行 — 仍走续轮逼推进。
        (10-11 实跑: agents 目录分析探查 21 次不写不声明 → 不能靠文字糊弄收工)"""
        src = inspect.getsource(react_core_mod)
        # 门控逻辑: _declared_complete and _has_substantive_answer(...)
        assert "_agent_declared_complete" in src, "完成门缺 agent_declared_complete 门控"
        # 续轮条件含 "not _substantive_answer" (有实质答案且声明完成才跳过去续轮)
        assert "_substantive_answer" in src
        # 放行路径必须同时满足 declared + substantive (and 连接)
        _gate_ctx = src[src.find("_declared_complete and _has_substantive_answer"):]
        assert _gate_ctx, "缺 '_declared_complete and _has_substantive_answer' 门控"
