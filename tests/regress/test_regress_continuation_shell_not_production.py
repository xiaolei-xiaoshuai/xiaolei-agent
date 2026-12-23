"""回归守卫: 续接壳不许把任务"分类"带偏（环境即记忆·第一步, 2026-10-27）。

现场 (真机, 会话 ed172991):
    `-c` 续接一个纯问答任务「搜索百度热搜，列出前三条标题」。
    模型确实答出了三条标题, 收尾却记成 `idle_round_limit`（无进展停住）,
    会话重新回到 `-c list` 里 —— 答完了还老提醒。

根因:
    续接块的硬约束里有一句"确需某条工具**输出**原文时…"。"输出"命中
    `_PRODUCTION_KEYWORDS` → `_production_gate` 判定"这是产出型任务、必须写交付物"
    → 逼模型 `write_file` → 纯问答不该写文件 → 判定无进展并暂停。

修法:
    任务**分类**（产出型/分析型）只看用户原话（`original_task()` 取 `<任务接续>` 里的
    `原任务:` 行），不看我们注入的会话 id / 工作目录 / 硬约束。
    与 completion_contract 的"元数据不许冒充交付物"是同一条原则。

对照（不许修过头）:
    - 原任务真的是产出型（写报告/HTML）→ 判定必须仍然是产出型
    - 原任务是分析型 → `_task_is_analytic` 仍为 True（该落断点仍要落）
"""
from core.memory.task_continuation import original_task
from core.multi_agent_v2.agents import react_core
from core.multi_agent_v2.agents.middleware import RunContext

# 真机里的续接壳（节选，含污染词"输出"）
_REAL_SHELL = (
    "继续上次未完成任务\n\n"
    "<任务接续> 上一次会话未完成任务（<会话即状态> 续接，不是从头重做）。"
    "权威状态在会话全量 + 已存档工具结果 + 待办清单(todo)，请先核对再补缺，"
    "不要从头重做：\n"
    "会话 id: faae4090（全文: ~/.xiaolei/sessions/faae4090.json）\n"
    "工作目录: /Users/Admin/.xiaolei/runs/faae4090（里面是原任务 / 进度笔记 / 工具流水，"
    "先用 read_file 看一眼）\n"
    "原任务: {task}\n"
    "中断原因: user_aborted (第 0/15 轮, 2026-10-27T16:00:59)\n"
    "硬约束: 先 read_file 核对上述 durable state（工作目录笔记/会话记录/spill），"
    "只补抓/补齐缺失的部分 — 缺什么补什么，不要从头重做整个任务。"
    "不要用 search_history 去翻别的会话/别的任务（会把你带到旧任务上）；"
    "确需某条工具输出原文时，用 action=recent 且只查本会话。\n"
    "</任务接续>"
)


def _ctx(task: str) -> RunContext:
    return RunContext(_REAL_SHELL.format(task=task))


class TestContinuationShellIsNotProduction:
    def test_pure_qa_shell_is_not_production(self):
        ctx = _ctx("搜索百度热搜，列出前三条标题")
        assert react_core._production_gate(ctx)[0] is False, (
            "纯问答任务被续接壳里的'工具输出原文'带成了产出型 → 会逼它写文件"
        )
        assert react_core._is_production_task_sync(ctx) is False

    def test_pure_qa_shell_is_not_analytic(self):
        ctx = _ctx("搜索百度热搜，列出前三条标题")
        assert react_core._task_is_analytic(ctx) is False

    def test_original_task_is_unwrapped(self):
        assert original_task(_REAL_SHELL.format(task="搜索百度热搜，列出前三条标题")) \
            == "搜索百度热搜，列出前三条标题"

    def test_plain_task_unaffected(self):
        ctx = RunContext("帮我写一个 html 页面")
        assert react_core._production_gate(ctx)[0] is True
        assert react_core._task_is_analytic(ctx) is False


class TestNoOverCorrection:
    """修"别误判"不等于"一律判非产出" —— 真产出型任务必须照旧拦。"""

    def test_production_task_still_production(self):
        ctx = _ctx("生成一份 Markdown 报告，写到 reports/ai.md")
        assert react_core._production_gate(ctx)[0] is True
        assert react_core._is_production_task_sync(ctx) is True

    def test_analytic_task_still_analytic(self):
        ctx = _ctx("分析 cli.py 的作用，梳理它启动时做了哪些事")
        assert react_core._task_is_analytic(ctx) is True

    def test_negated_production_still_not_production(self):
        # "不要写文件" 这类否定句仍然不算产出型
        ctx = _ctx("搜索百度热搜，整理三句话，不要写文件")
        assert react_core._production_gate(ctx)[0] is False
