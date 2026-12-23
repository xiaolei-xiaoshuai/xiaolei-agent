"""2026-11-05 prompt ↔ 工具 ↔ 权限 三方一致性: 子代理 prompt 不得无条件 MUST 调 task。

现场: general/analyze/read_write 三个 prompt 以前写"use task tool to delegate"
甚至 "you MUST use the task tool", 但 spawn.py #014 防递归逻辑让子代理默认
task/orchestrate 进 disallowed (allow_recursion=False)。子代理看到 MUST 指令 →
调 task 被拒 → 撞墙烧轮次或死循环。这是"提示词教了权限面没有的工具"错位
(与 2026-11-04 explore 子代理被教用 execute_shell 同型, 见 11-04 排查记录)。

修法: 三个 prompt 改成**条件式** — 仅当调用方显式传 allow_recursion=true 才用 task;
否则自己直接做完。本守卫钉死"不再出现无条件 MUST task 措辞", 防回归。

守卫口径 (单源): 直接读 prompt 文件文本, 断言
  ① 三个 prompt 都含"授权递归/allow_recursion"条件式措辞 (不能裸提 task 当必选);
  ② 三个 prompt 都不再含无条件的 "MUST use the task tool" / "you MUST" 强指令;
  ③ 三个 prompt 都含"默认 task 被禁/防递归"的诚实声明 (让 LLM 知道撞墙会拒)。
"""

import os

_PROMPT_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "prompts", "agents")
_TARGETS = ["general.txt", "analyze.txt", "read_write.txt"]


def _read(name: str) -> str:
    p = os.path.join(_PROMPT_DIR, name)
    assert os.path.exists(p), f"prompt 文件缺失: {p}"
    return open(p, encoding="utf-8").read()


def test_all_three_prompt_files_exist():
    """① 三个目标 prompt 文件都在 (被 builder.get_agent_prompt 消费)。"""
    for name in _TARGETS:
        assert _read(name), f"{name} 不能为空"


def test_no_unconditional_must_task():
    """② 不得再出现无条件的 "MUST use the task tool" / "you MUST" 强指令。

    旧 analyze.txt 写 "you MUST use the `task` tool to spawn parallel sub-agents" —
    子代理没 allow_recursion 时这句直接把人带进撞墙。改条件式后这句不能再回来。
    """
    for name in _TARGETS:
        txt = _read(name)
        # 逐行扫: 含 "MUST" 的行必须同时含递归授权条件词, 否则就是无条件 MUST
        _must_lines = [ln for ln in txt.splitlines() if "MUST" in ln]
        for _ln in _must_lines:
            _has_cond = any(k in _ln for k in (
                "allow_recursion", "授权递归", "已授权", "authorized",
                "if", "仅当", "when", "递归",
            ))
            # "MUST" 出现在与 task 无关的通用纪律行 (如 "MUST return summary") 是合理的,
            # 只拦 "MUST ... task tool" 这种教调 task 的
            _mentions_task = "task tool" in _ln.lower() or ("task" in _ln.lower() and "tool" in _ln.lower())
            assert not (_mentions_task and not _has_cond), (
                f"{name} 仍有无条件 MUST task 指令: {_ln!r}")


def test_all_three_declare_recursion_gating():
    """③ 三个 prompt 都声明"默认 task 被禁/防递归" (诚实告知 LLM 撞墙会拒)。

    这是 P0-1 同型修法: prompt 必须声明工具面真实边界, 别让 LLM 以为有 task。
    """
    for name in _TARGETS:
        txt = _read(name)
        assert "allow_recursion" in txt, f"{name} 应含 allow_recursion 条件声明"
        assert ("被禁" in txt or "禁" in txt), f"{name} 应声明 task 默认被禁 (防递归)"


def test_general_declares_no_task_without_authorization():
    """general.txt 必须让 LLM 知道: 没授权递归就自己做完, 别试 task。"""
    txt = _read("general.txt")
    assert "没授权递归就别试图调 task" in txt or "别试图调 task" in txt, \
        "general.txt 缺'别试 task'的诚实声明"


def test_read_write_shell_is_full_capability_note():
    """read_write.txt 的 execute_shell 标注"全能力"(与 analyze/explore 只读档区分)。

    旧错位: read_write prompt 提 execute_shell 但不说它没有只读门,
    和 analyze/explore 的"受控只读"语义不对称, 读起来像混档。
    """
    txt = _read("read_write.txt")
    assert "全能力" in txt, "read_write.txt 的 execute_shell 应标注为全能力 (非只读门)"
