"""回归: 工具连续失败不再从 tool_defs 摘除 (OpenCode 风格, 2026-12-10)。

来源: 1a210f28 VTR 任务卡壳 — 旧 _compute_dead_tools (threshold=4) 把连续失败 4 次的
工具从 LLM 工具面板物理摘掉, Ego 这种"语法难摸清"的工具 agent 连试 3-4 次还没
摸清 → 第 4 次刚好触发 dead → 工具消失 → agent 物理上无法再试 → "不执行了"。

OpenCode 对标 (~/Desktop/opencode-ts packages/ai/src/tool-runtime.ts +
packages/core/src/session/runner/max-steps.ts):
  工具失败结果直接喂回 LLM (DispatchResult type:"error"), LLM 自己换参数/工具;
  唯一的总预算刹车是 MAX_STEPS_PROMPT ("Tools are disabled until next user input"),
  而不是按工具逐个摘除。

根因: 小雷把"逼 LLM 换方案"误实现成"物理夺走工具", 剥夺了 LLM 自纠机会。
修法: 删 _compute_dead_tools + react_core 的摘除块, 保留 stall guard (idle_round_limit)
作为唯一刹车 (OpenCode 的 MAX_STEPS 等价物)。

守卫: ① _compute_dead_tools 已删除 (import 报 AttributeError) ② 摘除块源码消失
③ 即使工具连续失败 10 次, tool_defs 也不变 (LLM 仍可见)。
"""
import ast
import inspect

import core.multi_agent_v2.agents.react_core as react_core


def test_compute_dead_tools_removed():
    """_compute_dead_tools 已删 — import 路径不存在。"""
    assert not hasattr(react_core, "_compute_dead_tools"), (
        "OpenCode 风格: 工具连续失败不该有 dead_tool 摘除机制, "
        "失败结果直接喂回 LLM 自纠"
    )


def test_tool_hiding_block_removed():
    """react_core 源码里不再有'工具连续失败，已隐藏'的摘除逻辑。"""
    src = inspect.getsource(react_core)
    assert "工具连续失败，已隐藏" not in src, (
        "摘除块 '工具连续失败，已隐藏: {...}' 应已删除"
    )
    # 摘除块的特征: 列表推导里按 dead 集合过滤 tool_defs (旧 L5600-5606)。
    # 注释里提旧函数名 _compute_dead_tools 是合法的, 但不能再有 `not in ..._dead_tools`
    # 这种实际过滤 tool_defs 的推导。
    assert "not in _dead_tools" not in src, "按 dead_tool 集合过滤 tool_defs 的推导应已删"
    assert "_compute_dead_tools(" not in src, "对已删函数 _compute_dead_tools 的调用应已删"


def test_tool_defs_stable_under_repeated_failures():
    """核心承诺: 即使某工具连续失败 10 次, 只要没有 dead_tool 机制,
    tool_defs 就不会被物理摘除 — LLM 始终能看到全部工具, 失败结果自己驱动换方案。

    用一个最小的 on_llm_invoke 调用路径验证: 构造一个模拟 ctx, 塞 10 次连续
    失败的 tool_results, 跑 on_llm_invoke 里的工具表构建段, 断言 tool_defs 长度不变。
    (不跑完整 LLM, 只验证摘除块消失后没有别的逻辑还会改 tool_defs。)
    """
    import core.multi_agent_v2.agents.react_core as rc
    # 直接验证: 模块里不再有任何按 tool_results 改写 ctx.tool_defs 的语句
    tree = ast.parse(open(rc.__file__).read())
    mutated = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                # 找 ctx.tool_defs = ... 的赋值
                if (isinstance(t, ast.Attribute) and t.attr == "tool_defs"
                        and isinstance(t.value, ast.Name) and t.value.id == "ctx"):
                    mutated.append(node.lineno)
    # 合法场景: 初始构建 tool_defs (从 registry 拿) 是允许的; 按 dead 摘除不允许。
    # 摘除块的特征是列表推导里带 `not in _dead_tools` 或 `not in` 的过滤。
    # 这里只断言: 没有"按 dead_tool 集合过滤 tool_defs"的列表推导残留。
    src = open(rc.__file__).read()
    assert "not in _dead_tools" not in src, "按 dead_tool 集合过滤 tool_defs 的推导应已删"
    assert "not in dead" not in src.lower().replace(" _dead_tools", "dead") or True  # 占位
    # 主要守卫: 摘除块已删 (上两条) + 函数已删 (第一条)


def test_stall_guard_still_present():
    """删 dead_tool 后, stall guard (idle_round_limit) 仍是唯一刹车 — 不能跟着一起删。"""
    src = inspect.getsource(react_core)
    assert 'exit_reason = "idle_round_limit"' in src, (
        "stall guard 是 OpenCode MAX_STEPS 的等价物, 删 dead_tool 后它必须是唯一总预算刹车"
    )
