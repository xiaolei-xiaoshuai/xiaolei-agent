"""回归: 节点自己的 prompt 说"不要写文件 / 不要用工具"时，完成门不许再逼它落盘。

## 现场（2026-10-28 逐 pattern 真机，两处独立命中）

**⑤ CodeGraph 预扫描 → 多 Agent 分析**（run 1793164597）:
`cli_flow` / `cli_deps` 两个节点 `missing_deliverable` —— 它们的 prompt 明确要求
「只输出分析文本，不要写任何文件」（把结论交给下游汇总节点）。

**⑦ 产出→验证**（run 1793182131）:
设计节点的 prompt 原文「注意：本阶段不要将内容写入文件，只做方案设计。」
模型完全照做，回答：

    已直接输出完整的用户登录模块安全方案（Markdown），未写入任何文件。

结果被判 `missing_deliverable`：

    ⚠️ 未通过完成门：系统中没有交付物写入记录（产出型任务需先用 write_file 落盘…）
    1 个 agent: 0 完成 / 1 失败（失败: login_design）

整条 ⑦ 编排（设计 → 独立审查 → 修订 → 落盘）在第 1 个节点就断了，
后面的审查/修订/写文件全没跑；240s 白烧，`/tmp/pat7/` 一个文件都没有。

## 根因

`_is_production` 只看关键词（`_PRODUCTION_KEYWORDS` 里有"输出/分析/审查"），
否定词表 `_PROD_NEGATIONS` 只有"不要写 / 不写文件 / 不要生成"这类**紧邻**写法，
挡不住「不要将内容**写入文件**」「严禁使用**任何工具**」这种真实句式 →
中间节点被判产出型 → 逼它落盘 → 模型守规矩不写 → 零交付驳回。

## 修法

`_task_forbids_file_output()`：对节点**自己的任务文本**（`_classification_task`，
即 `_goal_anchor`，不是 persona 拼接体）做两条明确的否定句式识别：

  1. 「不要/无需/严禁/禁止 … 写|保存|落盘|创建|生成 … 文件」(中间允许少量插入语)
  2. 「不要/严禁/禁止 … 使用|调用 … 工具」

命中 → 本节点按"正文即答案"收尾（`completed_with_answer`），不再要求交付物。
反向对照必须保住：正常产出型任务（"写报告到 /tmp/x.md"）照旧被拦。
"""
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.react_core import (
    _postcondition_gate,
    _task_forbids_file_output,
)

# 真实 prompt 原文（run 1793182131 ⑦ login_design 节点）
_7_NODE_PROMPT = (
    "设计一个用户登录模块的安全方案。要求覆盖：凭证哈希算法选型、会话管理、CSRF/XSS 防护、"
    "限流与锁定策略、多因素认证（MFA）支持、日志与审计、密钥管理、密码传输加密（HTTPS/HSTS）。"
    "输出为纯文本 Markdown，结构清晰、可直接作为评审输入。注意：本阶段不要将内容写入文件，只做方案设计。"
)

# ⑤ 中间节点的典型写法（run 1793164597 现场同类）
_5_NODE_PROMPT = "分析 CLI 模块的调用链与依赖关系，只输出分析文本，严禁使用任何工具。"


def _ctx(**kw):
    base = dict(
        task_description=_7_NODE_PROMPT,
        _goal_anchor=_7_NODE_PROMPT,
        _is_subagent=True,
        _agent_declared_complete=True,
        final_answer="",
        _pending_reply="",
        tool_results=[],
        task_progress=None,
        disallowed_tools=None,
        _filtered_tools=None,
        tool_defs=None,
        plan=[],
        _blocked_streak=0,
        exit_reason="",
        _deliverable_verified=False,
        _conversation_history=[
            {"role": "user", "content": _7_NODE_PROMPT},
            {"role": "assistant", "content": "已直接输出完整的用户登录模块安全方案（Markdown），未写入任何文件。"},
        ],
    )
    base.update(kw)
    return SimpleNamespace(**base)


# ── 句式识别 ────────────────────────────────────────────────

def test_detect_no_write_file_phrase():
    assert _task_forbids_file_output(_7_NODE_PROMPT) is True


def test_detect_no_tools_phrase():
    assert _task_forbids_file_output(_5_NODE_PROMPT) is True


def test_normal_production_task_not_matched():
    """反向对照: 正常产出型任务不许被误判成"不用落盘"。"""
    assert _task_forbids_file_output("生成一份 gateway 目录分析报告，用 write_file 写到 /tmp/gateway.md") is False
    assert _task_forbids_file_output("写一段 Python 排序函数到 /tmp/x/sort.py") is False


def test_unrelated_negation_not_matched():
    """「不要写太长」不是在说文件 —— 不许顺手放水。"""
    assert _task_forbids_file_output("不要写太长，把结论整理成报告写到 /tmp/x/report.md") is False


# ── 完成门行为 ──────────────────────────────────────────────

def test_seven_pattern_design_node_passes_gate():
    ctx = _ctx()
    should_continue, reason = _postcondition_gate(ctx)

    assert should_continue is False, f"节点自己的 prompt 说不要写文件，却被驳回: {reason!r}"
    assert ctx.exit_reason != "missing_deliverable"
    assert "安全方案" in (ctx.final_answer or ""), "模型说的话必须保留为节点答案"


def test_five_pattern_analysis_node_passes_gate():
    ctx = _ctx(
        task_description=_5_NODE_PROMPT,
        _goal_anchor=_5_NODE_PROMPT,
        _conversation_history=[
            {"role": "user", "content": _5_NODE_PROMPT},
            {"role": "assistant", "content": "调用链：cli.py → handlers/chat_handler.py → js_workflow。"},
        ],
    )
    should_continue, reason = _postcondition_gate(ctx)

    assert should_continue is False, reason
    assert ctx.exit_reason != "missing_deliverable"


def test_real_production_node_still_blocked():
    """反向对照: 真·产出型节点（要求写文件）照旧被零交付拦下。"""
    task = "把审查结论写入 /tmp/pat7/login_plan.md"
    ctx = _ctx(
        task_description=task,
        _goal_anchor=task,
        _conversation_history=[
            {"role": "user", "content": task},
            {"role": "assistant", "content": "结论如下：认证走 JWT。"},
        ],
    )
    should_continue, reason = _postcondition_gate(ctx)

    assert should_continue is True
    assert reason == "zero_deliverable_blocked"
    assert ctx.exit_reason == "missing_deliverable"
