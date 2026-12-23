"""回归: 任务分类（产出型/分析型）不许被 SharedBus 上游摘要带偏

## 现场（2026-11-03，`/orchestrate 2` 实跑 run 1793680085 同批）

`core/multi_agent_v2/agents/base/work_agent.py` 会把**其他 agent 的成果摘要**追加进
`task.description`：

    📋 其他 Agent 已有成果:
      └─ 任务完成。已创建 `…/notes_md_notes.md`，…交付物已通过系统验证。

第 8 项已经让契约/自测门剥掉这块（`strip_agent_scaffold`），但
`react_core._classification_task` 仍直接读 `task_description` —— 摘要里的
「创建 / 文件 / 交付物 / 落盘」命中 `_PRODUCTION_KEYWORDS`，一个**纯对话**任务
（「只回答一句：今天适合出门吗」）会被判成产出型 → 完成门逼它写文件 →
写不出来就判零交付/无进展，用户拿不到答案（与 2026-10-27 会话 ed172991、
2026-10-28 `/task "只回答一个字：好"` 同类根因）。

修法：`_classification_task` 末尾同样过 `strip_agent_scaffold`（四源合一：
回放块 / 续接元数据 / `<workflow_context>` / SharedBus 成果块）。
"""
import core.multi_agent_v2.agents.react_core as react_core
from core.multi_agent_v2.agents.middleware import RunContext

_BUS_BLOCK = (
    "\n\n📋 其他 Agent 已有成果:\n"
    "  └─ 任务完成。已创建 `…/notes_md_notes.md`，交付物已通过系统验证，"
    "文件行数满足要求，建议落盘到桌面并生成对应报告。"
)

# 纯对话任务：不含任何 _PRODUCTION_KEYWORDS
_CHAT_TASK = "只回答一句：今天适合出门吗。"

_PRODUCTION_TASK = "请在 ~/Desktop/probe6/summary.md 写入三节总结，并创建对应脚本。"


def _ctx(task: str) -> RunContext:
    ctx = RunContext(task_description=task)
    ctx.tool_results = []
    return ctx


def test_classification_task_strips_shared_bus_block():
    ctx = _ctx(_CHAT_TASK + _BUS_BLOCK)
    text = react_core._classification_task(ctx)
    assert "其他 Agent 已有成果" not in text
    assert "notes_md_notes.md" not in text
    assert _CHAT_TASK.strip() in text


def test_chat_task_not_flipped_to_production_by_upstream_summary():
    """上游摘要里的「创建/文件/交付物/落盘」不许把对话任务判成产出型。"""
    ctx = _ctx(_CHAT_TASK + _BUS_BLOCK)
    assert react_core._is_production_task_sync(ctx) is False


def test_chat_task_without_bus_block_stays_chat():
    """反面对照：没有注入块时口径不变。"""
    ctx = _ctx(_CHAT_TASK)
    assert react_core._is_production_task_sync(ctx) is False


def test_production_task_still_production_with_bus_block():
    """正面对照：本节点自己要求写文件 → 仍是产出型。"""
    ctx = _ctx(_PRODUCTION_TASK + _BUS_BLOCK)
    assert react_core._is_production_task_sync(ctx) is True


def test_workflow_context_block_also_stripped_from_classification():
    """`<workflow_context>` 里的全局任务同样不许冒充本节点要求。"""
    task = (
        "<workflow_context>\n## 全局任务\n把结果写入 ~/Desktop/global/report.md\n"
        "</workflow_context>\n\n" + _CHAT_TASK
    )
    text = react_core._classification_task(_ctx(task))
    assert "workflow_context" not in text
    assert "report.md" not in text
    assert react_core._is_production_task_sync(_ctx(task)) is False
