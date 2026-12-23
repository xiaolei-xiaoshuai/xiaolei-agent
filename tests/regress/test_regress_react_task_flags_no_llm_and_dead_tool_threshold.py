"""回归: ReAct 每轮冗余开销简化 (P0-A + OpenCode 死工具清理)。

来源: 2026-10-05 refactor-agent-simplification (OpenCode 执行机制对标)

根因与守卫目标:

  P0-A 任务分类原本每次会话花一次 llm_router.simple_chat 让模型吐 8 个 0/1 flag,
       异常时静默降级全 False (既烧 token 又有随机性)。改为纯关键词启发式后,
       "分类不烧 LLM" 这条承诺必须被锁住 —— 防止后人又把router 塞回这条路径。
       同时锁住 8 个 flag 的键集合与下游三条消费路径所依赖的字段。

  OpenCode 死工具清理 (2026-12-10, 取代原 P0-C): 旧 _compute_dead_tools
       (threshold=4) 把连续失败达阈值的工具从 tool_defs 物理摘掉, Ego 这种
       "语法难摸清"的探查工具 agent 连试 3-4 次还没摸清 → 第 4 次刚好触发
       dead → 工具消失 → agent 物理上无法再试 → "工具一直出错就不执行了"
       (1a210f28 VTR 任务卡壳根因)。
       对齐 OpenCode (packages/ai/src/tool-runtime.ts + runner/max-steps.ts):
       工具失败结果直接喂回 LLM 自纠, 不物理夺走工具; 唯一刹车是总步数
       (MAX_STEPS / idle_round_limit)。
       本文件 P0-C 段迁移: _compute_dead_tools 已删, 改为断言"摘除机制不存在"。

  P0-A 决策已抽成模块级纯函数 _derive_task_flags, 可 hermetic 直接断言,
  不需要 LLM / 工具注册表 / 网络。
"""
import ast
import inspect
import textwrap

import core.multi_agent_v2.agents.react_core as react_core
from core.multi_agent_v2.agents.react_core import (
    _derive_task_flags,
)

_FLAGS = (
    "code", "game", "report", "project_analysis",
    "desktop_save", "search", "file_operation", "edit",
    # 2026-11-30 T3: 谜题/网格补全类 (ARC train/test 对) → 注入 5 步 playbook。
    "puzzle",
)


# ── P0-A: 分类必须是纯关键词, 不许有 LLM 依赖 ─────────────────────────


def test_flags_expose_every_consumed_key():
    # 下游 modules 拼装 / desktop_save 隐藏 execute_python / max_iterations 提升
    # 都按固定键名读这份 dict, 少一个键就是 AttributeError 级回归。
    assert set(_derive_task_flags("任意任务")) == set(_FLAGS)


def test_classification_source_has_no_llm_call():
    # 核心承诺: 分类路径不再调 LLM。扫 AST 而非源码文本 —— docstring 里复述
    # "原实现是 llm_router.simple_chat" 属正常说明, 文本匹配会误伤;
    # 而真正的 await / simple_chat 调用必然落在 Await / Call 节点上。
    tree = ast.parse(textwrap.dedent(inspect.getsource(_derive_task_flags)))
    fn = tree.body[0]
    assert isinstance(fn, ast.FunctionDef)
    assert not [n for n in ast.walk(fn) if isinstance(n, ast.Await)], \
        "分类路径不得含 await —— P0-A 承诺是零 LLM 调用"
    calls = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Call):
            calls.add(getattr(n.func, "attr", None) or getattr(n.func, "id", None))
    assert "simple_chat" not in calls, f"分类路径不得调 simple_chat, 实际调用集: {calls}"


def test_code_task_flags_code():
    assert _derive_task_flags("帮我写一个 python 脚本处理这个 csv")["code"] is True


def test_game_task_flags_game():
    assert _derive_task_flags("做一个贪吃蛇小游戏")["game"] is True


def test_report_task_flags_report():
    assert _derive_task_flags("爬取微博热搜生成一份报告")["report"] is True


def test_project_analysis_flags_project_analysis():
    assert _derive_task_flags("分析这个项目的代码结构")["project_analysis"] is True


def test_desktop_save_flags_desktop_save():
    # desktop_save=True 会隐藏 execute_python, 漏判会让 LLM 绕过写文件门
    assert _derive_task_flags("把结果保存到桌面")["desktop_save"] is True


def test_search_task_flags_search():
    assert _derive_task_flags("搜索一下最新的行业新闻")["search"] is True


def test_edit_task_flags_edit():
    assert _derive_task_flags("把这段代码修改成异步版本")["edit"] is True


def test_neutral_task_flags_all_false():
    flags = _derive_task_flags("你好")
    assert not any(flags.values()), f"中性任务不该命中任何 flag: {flags}"


def test_empty_task_is_all_false_not_crash():
    # on_llm_invoke 会把 task_description 兜底成 "", 这里锁住空值不炸
    for empty in ("", None):
        flags = _derive_task_flags(empty)
        assert set(flags) == set(_FLAGS) and not any(flags.values())


def test_classification_is_case_insensitive():
    assert _derive_task_flags("Write a REPORT")["report"] is True


# ── OpenCode 死工具清理: _compute_dead_tools 已删, 摘除机制不存在 (2026-12-10) ─
# 旧 P0-C 段 (2 次不摘 / 3 次才摘 / 阈值=3 / 成功清零 / 累计不罚) 已随函数删除而
# 迁移: 现在的守卫是"这套机制本身不该存在"—— 工具连续失败不该被物理摘除,
# 失败结果喂回 LLM 自纠 (OpenCode tool-runtime.ts), 唯一刹车是总步数
# (idle_round_limit, 对齐 OpenCode MAX_STEPS_PROMPT)。
# 详细正向/负向用例见 test_regress_no_dead_tool_hiding.py (4 例)。


def test_compute_dead_tools_no_longer_exported():
    """_compute_dead_tools 已从 react_core 删除 — 摘除机制不存在。"""
    assert not hasattr(react_core, "_compute_dead_tools"), (
        "OpenCode 风格: 工具连续失败不再物理摘除工具, 失败结果喂回 LLM 自纠"
    )


def test_tool_defs_not_mutated_by_consecutive_failures():
    """源码里不再有按连续失败集合过滤 tool_defs 的摘除块。"""
    src = inspect.getsource(react_core)
    assert "工具连续失败，已隐藏" not in src, "摘除块日志文案应已删"
    assert "not in _dead_tools" not in src, "按 dead 集合过滤 tool_defs 的推导应已删"
    assert "_compute_dead_tools(" not in src, "对已删函数的调用应已删"