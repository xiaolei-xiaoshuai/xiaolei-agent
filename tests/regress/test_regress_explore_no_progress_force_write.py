"""回归: 刀5「探查无进展强制收尾」哨兵已移除, 压缩后改为指令引导 (2026-11-13 用户拍板)。

迁移说明 (语义变更, 测试未删): 本文件原守卫刀5哨兵 (_force_write_if_explore_stalled /
_has_explore_no_progress) 的注入语义。58ef4a58 现场: 上下文压缩后 agent 合法重查重读素材,
刀5 却按全程累计计数 → 连撞「≥8 shell 且 0 写」反复注入强制收尾 (4 连), 把正在修 03 题的
agent 按头停手。用户拍板: 哨兵不要了, 压缩保持机制 (不工具化 — 工具化「永远可能不触发」,
且破坏直接压缩的流畅), 改为**让模型知道压缩过后该怎么处理** — 对标 OpenCode 压缩后
checkpoint 引导 (基于摘要续做 / 不从头重做 / 重读素材正常 / 无需向用户提及压缩过程)。

修复位置:
  - react_core.py: 刀5 哨兵函数与 LLM 调用前注入点已删 (刀6 有界机制不受影响)
  - context_budget.py::_set_replay_instructions: 压缩后注入「压缩后行为规范」
    (不从头重做 / 重查重读是正常行为 / 不向用户提及压缩过程)

守卫目标 (hermetic):
  1) 刀5 哨兵的函数体与 LLM 调用前注入点不再存在
  2) 压缩后重放指令带「压缩后行为规范」三条
  3) 真实压缩路径 (ContextBudgetManager 模板模式) 成功后 ctx.forced_instructions
     含引导文案, 且不含旧刀5「别再探查/立即调用 write_file」强制收尾措辞
  4) 刀6 (轮末有界注入, test_regress_explore_no_write_force.py) 常量保留
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents import react_core as rc


def test_sentinel_def_and_callsite_removed():
    """刀5 哨兵的函数体与调用点都不再存在 (注释里提到名字不算)。"""
    src = open(rc.__file__, encoding="utf-8").read()
    assert "def _force_write_if_explore_stalled" not in src
    assert "def _has_explore_no_progress" not in src
    assert "_force_write_if_explore_stalled(ctx)" not in src, "LLM 调用前注入点必须删掉"


def test_replay_instructions_carry_post_compaction_rules():
    """_set_replay_instructions 必须带压缩后行为规范 (OpenCode 同款引导)。

    2026-11-16 迁移: 文案从 context_budget.py 内联抽到 system/compaction.txt
    (分类提示词模块)。守卫改为断言模板产物 — 语义不变, 且不再把文本钉死在 .py。
    """
    from core.multi_agent_v2.prompts import get_builder
    txt = get_builder().load("system/compaction")
    assert "上下文已压缩" in txt
    for rule in ("不要从头重做", "正常", "无需向用户提及"):
        assert rule in txt, f"压缩后行为规范缺 {rule!r}"
    # 注入点确实引用该模块 (防模板存在但没用)
    import inspect
    from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
    src = inspect.getsource(ContextBudgetManager._set_replay_instructions)
    assert '"system/compaction"' in src, "注入点未引用 compaction 模块"


def test_post_compaction_instructions_guide_not_force_close():
    """真实压缩成功后: 指令是引导, 不是旧刀5强制收尾措辞。"""
    import asyncio

    from core.multi_agent_v2.agents.context_budget import ContextBudgetManager
    from core.multi_agent_v2.agents.middleware import RunContext

    ctx = RunContext(task_description="生成报告")
    # 20 条各 500 字符 tool_results → 模板摘要必能压出条目
    ctx.tool_results = [
        {"tool_call": {"name": "execute_shell", "arguments": {"command": f"ls {i}"}},
         "success": True, "result": "x" * 500}
        for i in range(20)
    ]
    ctx._conversation_history = []

    mgr = ContextBudgetManager(use_llm_compaction=False)
    # hermetic: 触发线强制命中 (不走 85% token 估算, 不依赖 env/模型配置)
    mgr._over_compact_trigger = lambda _ctx: True

    assert asyncio.run(mgr.async_check_and_compact(ctx)) is True, "压缩必须真的发生"
    fi = ctx.forced_instructions or ""
    assert "上下文已压缩" in fi
    assert "不要从头重做" in fi, "压缩后指令必须引导基于摘要续做"
    assert "重查重读素材是正常" in fi, "必须告诉模型压缩后重查重读合法"
    assert "别再探查" not in fi, "旧刀5强制收尾措辞不许回来"
    assert "立即调用 write_file" not in fi


def test_knife6_mechanism_untouched():
    """刀6 (轮末有界注入) 是独立机制, 删刀5不得连刀6一起删。"""
    assert hasattr(rc, "_EXPLORE_FORCE_THRESHOLD"), "刀6 常量必须保留"
    assert hasattr(rc, "_EXPLORE_FORCE_MAX_INJECTIONS")
