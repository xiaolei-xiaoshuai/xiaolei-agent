"""回归守卫: BOT 大圈唤醒任务的产出型分类只看群消息正文，脚手架不参与。

来源: 2026-11-01 E2E 现场（群 06c06bf1，8001 网关）——@Beta「请用一句话回答：
1+1 等于几？」，唤醒子代理回话被**零交付完成门**拦成「⚠️ 未完成：子代理未返回
有效结果 ⚠️ 未通过完成门：系统中没有交付物写入记录」，整条群功能在"纯聊天回复"
场景全线报废（Alpha/Beta 三句回复全部 ⚠️）。

根因: `build_wake_task` 拼接体 [群消息块, 账本上下文块, 硬约束块] 整体作为
task_description/goal_anchor 进完成门分类 —— 账本行「最近完成的工作是…交付与
验证（产物位于 …/目录文件清单.md）」、约束句「把结论写在正文里」里的
写/文件/输出/报告 命中 `_PRODUCTION_KEYWORDS` → 对话型唤醒被误判产出型 →
聊天回复被零交付门驳回。同类坑先例: 续接脚手架「输出」命中事故
（`_classification_task` docstring，2026-10-27 会话 ed172991）——
**脚手架不许冒充任务要求**。

修法（本守卫钉死）:
  - `_classification_task` 尾部接 `_wake_user_task` 剥离: 文本含唤醒块头标记
    （`delivery.WAKE_TASK_MARK`）时，分类只看「群消息块」正文；
  - `delivery.build_wake_task` 硬约束加第 4 条「群聊对话口径」: 群消息没要求
    写文件/跑验证时不要落盘（回复正文即交付物）。

红线（不许回退）:
  1. 唤醒拼接体 → 分类文本剥离账本/硬约束块，群消息正文原样保留；
  2. 纯对话唤醒（群消息无产出词）声明完成 → 零交付门**放行**（non_production），
     不再打「⚠️ 未通过完成门」话术进 final_answer；
  3. 群消息**真的**要求文件产出（"生成一份…脚本文件"）→ 仍判产出型，零交付
     门照拦（放水不能放真产出任务）；
  4. 非唤醒任务（无标记）分类文本一字不动（续接/persona 拼接语义不变）；
  5. 标记字面量两端同步（delivery.WAKE_TASK_MARK == react_core 回落字面量）。
"""
import pytest

from core.group import delivery as group_delivery
from core.multi_agent_v2.agents import react_core
from core.multi_agent_v2.agents.middleware import RunContext

# 账本行故意堆满产出词 —— E2E 现场同类内容（交付/验证/产物/.md）
_LEDGER = (
    "- [assistant] 最近完成的工作是会话 c4c9d8c6 中「目录文件清单」的交付与验证"
    "（产物位于 /tmp/目录文件清单.md），后续可在此基础上一句话状态汇报。"
)


def _wake_task_text(group_text, monkeypatch, ledger=_LEDGER):
    """跑真 build_wake_task（账本 mock 掉），得到与生产同构的拼接体。"""
    monkeypatch.setattr(
        group_delivery, "_ledger_context",
        lambda sid, user_id=group_delivery.DEFAULT_USER_ID: ledger,
    )
    return group_delivery.build_wake_task(
        "g-test", "s-test", {"text": group_text}, group={"name": "E2E群"},
    )


def _ctx(task, final_answer="", declared=True):
    ctx = RunContext(task_description=task)
    ctx._goal_anchor = task  # spawn_subagent 传 goal_anchor=task_description（同一段拼接体）
    ctx._agent_declared_complete = declared
    ctx.final_answer = final_answer
    ctx.tool_results = []
    return ctx


# ════════════════════════════════════════════════════════════════════
# (1) 分类剥离: 脚手架不参与
# ════════════════════════════════════════════════════════════════════

def test_classification_strips_wake_scaffolding(monkeypatch):
    task = _wake_task_text("请用一句话回答：1+1 等于几？", monkeypatch)
    ctx = _ctx(task)
    cls = react_core._classification_task(ctx)
    assert "1+1 等于几" in cls                      # 群消息正文原样保留
    assert "账本" not in cls and "硬约束" not in cls  # 脚手架块剥掉了
    assert "目录文件清单" not in cls                  # 账本行不参与
    assert not any(kw in cls for kw in ("写", "文件", "输出", "报告"))


def test_non_wake_task_classification_unchanged(monkeypatch):
    task = "写一份 Python 脚本文件到桌面"
    ctx = _ctx(task)
    assert react_core._classification_task(ctx) == task  # 无标记 → 一字不动


def test_wake_marker_literal_kept_in_sync(monkeypatch):
    # 标记两端同步: delivery 的常量 == react_core 的回落字面量，且真的用在拼接体开头
    assert group_delivery.WAKE_TASK_MARK == react_core._WAKE_TASK_MARK_FALLBACK
    task = _wake_task_text("你好", monkeypatch, ledger="")
    assert task.startswith(group_delivery.WAKE_TASK_MARK)


# ════════════════════════════════════════════════════════════════════
# (2) 门级回放: 零交付门对唤醒任务的判定
# ════════════════════════════════════════════════════════════════════

def test_wake_chat_reply_passes_zero_deliverable_gate(monkeypatch):
    """E2E 现场原样回放: 对话型唤醒 + 零 write_file + 正文没写文件 → 放行。

    未修时：分类看整个拼接体（账本行「交付/验证/产物/.md」+ 约束句「写在正文里」
    命中产出词）→ 判产出型 → 零交付门打「⚠️ 未通过完成门」话术进 final_answer、
    exit_reason=missing_deliverable（E2E 里回写群流的「⚠️ 未完成」全文）。
    """
    task = _wake_task_text("请用一句话回答：1+1 等于几？", monkeypatch)
    ctx = _ctx(task, final_answer="")
    should_continue, reason = react_core._postcondition_gate(ctx)
    assert should_continue is False
    assert reason == "non_production"
    assert ctx.final_answer == ""                 # 没打任何驳回话术
    assert ctx.exit_reason != "missing_deliverable"


def test_wake_real_production_still_blocked(monkeypatch):
    """群消息真要求文件产出 → 仍判产出型，零交付门照拦（不放水）。"""
    task = _wake_task_text("帮我生成一份 Python 脚本文件", monkeypatch)
    ctx = _ctx(task, final_answer="")
    should_continue, reason = react_core._postcondition_gate(ctx)
    assert should_continue is True
    assert reason == "zero_deliverable_blocked"
    assert "未通过完成门" in ctx.final_answer
    assert ctx.exit_reason == "missing_deliverable"


def test_wake_user_task_edge_cases():
    full = (
        "## 群消息（BOT 大圈）\n群「E2E群」里有人派事：@Beta 一句话回答\n\n"
        "## 本会话账本上下文\n- [x] 文件/报告行\n\n## 硬约束（不从头重做）\n1. …"
    )
    seg = react_core._wake_user_task(full)
    assert "1+1" not in seg and "一句话回答" in seg
    assert "账本" not in seg and "硬约束" not in seg
    # 无标记 → 原样（永不空串）
    assert react_core._wake_user_task("普通任务文本") == "普通任务文本"
    assert react_core._wake_user_task("") == ""


def test_wake_constraint_has_chat_calibration(monkeypatch):
    """硬约束第 4 条「群聊对话口径」在位 —— 唤醒 LLM 知道聊天回复不用落盘。"""
    task = _wake_task_text("你好", monkeypatch, ledger="")
    assert "群聊对话口径" in task
    assert "不要写文件落盘" in task
