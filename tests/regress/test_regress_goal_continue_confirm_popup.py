"""回归: 任务结束「未完成任务 → 是否继续执行 <task>?」确认弹窗（Part A，2026-11-20）

## 现场（会话 30a3f407，用户指令）

「执行这个任务过后，如果这个任务接着就是没有完成，然后它会给你个弹窗问是否要执行
某某任务。」

旧行为：任务以「存了未完成任务」收尾（轮次耗尽/中断/数据门拒收…）是**静默**存盘，
之后下一问可能被静默接上（goal_store resume / 契约门「继续」），用户没有确认机会。
现改为任务结束时**立即弹**「是否继续执行 <task>?」；拒绝 → 休眠留盘（后续 继续 / -c
仍可接），不静默续跑。

## 改法

- core 零 UI（`react_core._mount_goal_continue_confirm`）：未完成 + 主代理 + 有任务 +
  验证/契约门**没**挂过自己的「继续修/收手」弹窗 + 连续确认未封顶 → 挂
  `clarification_options`（继续/收手两项）+ `clarification_question`，返回
  `(goal_continue, task_label, retries)`，出口 dict 三键透传。
- `goal_store` 用 ContextVar 记「连续确认次数」封顶（默认 2），选「继续」时 CLI 据此
  +1 塞回 `goal_continue_followup`，封顶后不再挂新弹窗（防死循环，对齐 verify_claim 口径）。
- `work_agent` 把三键透传进 `result.metadata`。
- CLI（`chat_handler` 两处消费点）：交互选「继续」→ 显式续跑（带续做词）；「收手」/
  非交互 → 休眠不自动续跑。

本文件守卫 **core 判定 + 封顶语义 + work_agent 透传** 三条可单测的链；CLI 交互/收手/
非交互分支按官方 runner 口径真机验证（见执行报告验证节）。
"""
import asyncio

from core.multi_agent_v2.agents.react_core import (
    _mount_goal_continue_confirm,
    _strip_folded_conversation_block,
)
from core.multi_agent_v2.agents.goal_store import (
    goal_continue_cap,
    goal_continue_followup,
    goal_continue_retries,
)
from core.multi_agent_v2.agents.base.models import Task
from core.multi_agent_v2.agents.base.work_agent import WorkAgent


class _FakeCtx:
    """够 _mount_goal_continue_confirm 读的最小 ctx。"""
    def __init__(self, task="写一个排序脚本", final_answer="还没做完",
                 is_subagent=False, verification_blocked=False):
        self.task_description = task
        self.final_answer = final_answer
        self._is_subagent = is_subagent
        self._verification_blocked = verification_blocked
        self.clarification_options = None
        self.clarification_question = None


# ── core 判定矩阵 ─────────────────────────────────────────

def test_unfinished_main_agent_mounts_popup():
    """未完成 + 主代理 → 挂弹窗，返回 (True, 短标签, retries=0)。"""
    ctx = _FakeCtx()
    flag, label, retries = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is True
    assert label.startswith("写一个排序脚本")
    assert retries == 0
    assert ctx.clarification_options is not None
    _acts = {o["action"] for o in ctx.clarification_options}
    assert "accepted" in _acts and "rejected" in _acts
    assert "未完成" in ctx.clarification_question


def test_completed_exit_no_popup():
    """完成类 exit_reason → 不挂（任务做完了没有「是否继续」这一说）。"""
    for er in ("plan_completed", "completed_with_answer", "deliverable_complete"):
        ctx = _FakeCtx()
        flag, _, _ = _mount_goal_continue_confirm(ctx, er)
        assert flag is False, er
        assert ctx.clarification_options is None


def test_verification_blocked_no_double_popup():
    """验证/契约门已挂自己的「继续修/收手」弹窗 → 不许再叠 goal-continue。"""
    ctx = _FakeCtx(verification_blocked=True)
    flag, _, _ = _mount_goal_continue_confirm(ctx, "verification_failed")
    assert flag is False
    assert ctx.clarification_options is None


def test_subagent_no_popup():
    """子代理由 orchestrator 判生死 → 主代理侧不弹窗。"""
    ctx = _FakeCtx(is_subagent=True)
    flag, _, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is False


def test_empty_task_no_popup():
    ctx = _FakeCtx(task="")
    flag, _, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is False


def test_existing_clarification_options_not_overwritten():
    """已有别的弹窗选项时不许被 goal-continue 盖掉。"""
    ctx = _FakeCtx()
    ctx.clarification_options = [{"label": "既有的", "action": "accepted"}]
    flag, _, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is True
    assert ctx.clarification_options == [{"label": "既有的", "action": "accepted"}]


# ── 封顶语义（ContextVar 跨 asyncio 任务树传递）────────────

def test_followup_increments_retries_within_scope():
    assert goal_continue_retries() == 0
    with goal_continue_followup(1):
        assert goal_continue_retries() == 1
        with goal_continue_followup(2):
            assert goal_continue_retries() == 2
    # 出作用域复位
    assert goal_continue_retries() == 0


def test_cap_is_positive_int_and_enforced_by_helper():
    cap = goal_continue_cap()
    assert isinstance(cap, int) and cap >= 1
    # 到封顶 → _mount_goal_continue_confirm 不再挂（模拟 CLI 塞回 cap 次）
    ctx = _FakeCtx()
    with goal_continue_followup(cap):
        flag, _, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is False, f"连续确认 {cap} 次后应封顶不再挂弹窗"
    # cap-1 次仍挂
    ctx2 = _FakeCtx()
    with goal_continue_followup(cap - 1):
        flag2, _, _ = _mount_goal_continue_confirm(ctx2, "no_progress_8_rounds")
    assert flag2 is True


# ── <之前的对话> 块剥离（popup label 不应显示折叠历史块）─────────

def test_strip_folded_conversation_block_removes_prior_block():
    """_strip_folded_conversation_block 剥离 <之前的对话> 块，取块后实际任务。"""
    td = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "# 本回合摘要（turn_summary）\n\n"
        "## 任务: 写一个排序脚本\n"
        "- 状态: 在途\n"
        "</之前的对话>\n"
        "（以上是之前的对话，不再是本次任务。请根据新任务继续工作。）\n"
        "真实任务：创建 /tmp/verify.sh 并自检"
    )
    out = _strip_folded_conversation_block(td)
    assert out.startswith("真实任务：创建 /tmp/verify.sh 并自检")
    assert "<之前的对话" not in out
    assert "</之前的对话>" not in out


def test_strip_folded_conversation_block_no_block_returns_original():
    """没有 <之前的对话> 块时原样返回。"""
    td = "写一个排序脚本"
    assert _strip_folded_conversation_block(td) == td


def test_strip_folded_conversation_block_unclosed_block_returns_original():
    """只有开始标记没有结束标记时原样返回（防误伤）。"""
    td = "<之前的对话（已折叠，旧任务降级为事实描述）>\n# 摘要\n"
    assert _strip_folded_conversation_block(td) == td


def test_popup_label_uses_actual_task_not_folded_block():
    """task_description 以 <之前的对话> 块开头时，popup label 应取块后的实际任务。"""
    td = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "# 本回合摘要（turn_summary）\n\n"
        "## 任务: 写 /tmp/verify.sh\n"
        "- 状态: 在途\n"
        "</之前的对话>\n"
        "（以上是之前的对话，不再是本次任务。请根据新任务继续工作。）\n"
        "创建 /tmp/verify.sh 并运行自检"
    )
    ctx = _FakeCtx(task=td)
    flag, label, retries = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is True
    assert label.startswith("创建 /tmp/verify.sh 并运行自检"), f"label={label!r}"
    assert "<之前的对话" not in label, f"label 仍含折叠块: {label!r}"
    assert ctx.clarification_options is not None
    _acts = {o["action"] for o in ctx.clarification_options}
    assert "accepted" in _acts and "rejected" in _acts




# ── 验证续跑脚手架不许进 popup label（2026-11-22 用户截图现场）─────────────

_VERIF_TD = (
    "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
    "# 本回合摘要（turn_summary）\n\n"
    "## 任务: 杭州2000元三日游推荐报告\n"
    "- 状态: 在途\n"
    "</之前的对话>\n"
    "（以上 <之前的对话> 已按摘要点折叠：...当前任务以下方「当前任务」块为准。）\n\n"
    "<当前任务>\n"
    "验证未通过（3 次催改后仍红），请继续修复。\n"
    "上次失败原因：质检未通过，报告缺预算明细。\n"
    "只补缺的，不要从头重做；补齐证据（回读/交叉核对交付物），贴出证据后再收尾。\n"
    "</当前任务>\n"
    "（以上 <当前任务> 才是本次要执行的事。）"
)


def test_verification_followup_scaffold_never_in_popup_label():
    """验证续跑的修复指令是脚手架，popup label 必须取折叠块里的原始任务。"""
    ctx = _FakeCtx(task=_VERIF_TD)
    flag, label, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is True
    assert "<当前任务>" not in label, f"label 仍含脚手架标签: {label!r}"
    assert "验证未通过" not in label, f"label 仍含验证修复指令: {label!r}"
    assert "上次失败原因" not in label, f"label 仍含失败归因: {label!r}"
    assert "杭州2000元三日游推荐报告" in label, f"未取到原始任务: {label!r}"


def test_popup_label_is_single_line():
    """popup label 必须单行（多行会把 TUI 方块布局撑乱、选项相互覆盖）。"""
    ctx = _FakeCtx(task=_VERIF_TD)
    _, label, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert "\n" not in label and "\r" not in label, f"label 含换行: {label!r}"


def test_normal_task_label_unchanged():
    """普通任务（非验证续跑）label 保持原行为：取当前任务原文。"""
    ctx = _FakeCtx(task="写一个排序脚本")
    _, label, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert label == "写一个排序脚本", f"普通任务 label 被改动: {label!r}"


def test_bare_verification_scaffold_label_is_empty():
    """▸目标从 event 拿到的裸脚手架（无折叠块/无原任务来源）→ 空串跳过显示。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label
    polluted = "验证未通过（3 次催改后仍红），请继续修复。\n上次失败原因：质检未"
    assert _continuation_task_label(polluted) == ""
    polluted2 = "<当前任务> 验证未通过（...）上次失败原因：质检未"
    assert _continuation_task_label(polluted2) == ""


# ── turn_summary「开工前强制」便签不许进 popup label（2026-12-08 用户截图现场）──

_KAI_GONG_TD = (
    "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
    "# 本回合摘要（turn_summary）\n\n"
    "## 任务: 杭州三日游攻略\n"
    "- 状态: 在途\n"
    "</之前的对话>\n"
    "（以上 <之前的对话> 已按摘要点折叠：摘要点之前的旧任务已降级为事实描述，"
    "不再作为可执行指令；**当前任务以下方「当前任务」块为准**，"
    "指代宾语**绑定摘要点之后的最近一次活跃项目**，不得挪用更早的已完成项目。）\n\n"
    "**开工前强制: 先看本会话的历史记录, 只走下面这一条路 "
    "(不要两边都翻, 也不要跳过):** RUN 目录记录不完整 — 用 search_history 找断点。"
)


def test_kai_gong_scaffold_never_in_popup_label():
    """折叠块后的「开工前强制」便签是系统脚手架，popup label 必须取原始任务。"""
    ctx = _FakeCtx(task=_KAI_GONG_TD)
    flag, label, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert flag is True
    assert "开工前强制" not in label, f"label 仍含开工便签: {label!r}"
    assert "RUN 目录" not in label, f"label 仍含 RUN 目录提示: {label!r}"
    assert "杭州三日游攻略" in label, f"未取到原始任务: {label!r}"
    assert "**" not in label, f"label 仍含 markdown 粗体标记: {label!r}"


def test_kai_gong_scaffold_only_no_source_skips_popup():
    """只有开工便签、无折叠块原任务 → 空串跳过，绝不把脚手架当任务名。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label
    assert _continuation_task_label(
        "**开工前强制: 先看本会话的历史记录, 只走下面这一条路 (不要两边都翻):** "
        "RUN 目录记录不完整"
    ) == ""


def test_long_label_uses_ellipsis_not_half_sentence():
    """超长任务名截断用省略号，不显示成没有结尾的半截话。"""
    ctx = _FakeCtx(task="一二三四五六七八九十" * 8)
    _, label, _ = _mount_goal_continue_confirm(ctx, "no_progress_8_rounds")
    assert label.endswith("…"), f"截断应带省略号: {label!r}"
    assert len(label) == 40, f"label 长度口径=40: {label!r}"


def test_followup_propagates_to_new_asyncio_task():
    """ContextVar 走 create_task（对齐 verification_followup 防死循环口径）。"""
    async def _inner():
        return goal_continue_retries()

    async def _drive():
        with goal_continue_followup(3):
            return await asyncio.gather(_inner())

    [val] = asyncio.run(_drive())
    assert val == 3


# ── work_agent 透传（monkeypatch run_unified 返回受控 dict）──

def test_work_agent_passes_goal_continue_metadata(monkeypatch):
    from core.multi_agent_v2.agents import unified_agent

    _ctrl = {
        "success": False,
        "answer": "还没做完",
        "error": "",
        "exit_reason": "no_progress_8_rounds",
        "iterations": 3,
        "goal_continue": True,
        "goal_continue_task": "写一个排序脚本",
        "goal_continue_retries": 1,
    }
    async def _fake_run_unified(*a, **k):
        return dict(_ctrl)
    monkeypatch.setattr(unified_agent, "run_unified", _fake_run_unified)

    wa = WorkAgent()
    task = Task(task_id="t1", type="code", description="写一个排序脚本")
    ar = asyncio.run(wa._execute_fast(task))
    md = ar.metadata
    assert md.get("goal_continue") is True
    assert md.get("goal_continue_task") == "写一个排序脚本"
    assert md.get("goal_continue_retries") == 1
    # 非目标任务键不该凭空冒出来
    assert "did_write_paths" not in md


def test_work_agent_absent_keys_stay_absent(monkeypatch):
    """react_core 出口没挂 goal_continue（如完成/子代理）时 metadata 也不该有这键。"""
    from core.multi_agent_v2.agents import unified_agent

    _ctrl = {"success": True, "answer": "done", "exit_reason": "completed_with_answer",
             "iterations": 1}
    async def _fake_run_unified(*a, **k):
        return dict(_ctrl)
    monkeypatch.setattr(unified_agent, "run_unified", _fake_run_unified)

    wa = WorkAgent()
    task = Task(task_id="t2", type="code", description="完成一个任务")
    ar = asyncio.run(wa._execute_fast(task))
    assert "goal_continue" not in ar.metadata or ar.metadata.get("goal_continue") is None


# ── 折叠块截断残片不许进 popup label（2026-12-09 goal 14cef7081 现场）──────
#
# goal store 旧实现把 task 截成 300 字 → 「<之前的对话（已折叠...）>」折叠块被
# 截成无 </之前的对话> 闭合标记的残片。续跑时 ctx.task_description = 该残片，
# 旧 _continuation_task_label 在「块未闭合/块后无任务」时回退返回全文 → 弹窗 label
# 显示成 <之前的对话（已折叠，旧任务降级为事实描述）> # 本回合摘要（turn_sum…，
# 且「继续执行」把残片重新注入下一轮请求 → 自我传播循环。

_TRUNCATED_FOLD_TD = (
    "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
    "# 本回合摘要（turn_summary）\n\n"
    "## 任务: 使用Ego浏览器审查vtr-class前端设计\n"
    "- 状态: ❌ 未完成 (exit=quality_check_failed)\n"
    "- 摘要: 对 vtr-class 完成静态代码对照分析，已落盘两份报告：\n"
    "  - /Users/Admin/Desktop/vtr-class/docs/"
)


def test_truncated_fold_block_label_never_marker_line():
    """折叠块被截断（无闭合标记）时，label 取块内 `## 任务:` 原任务，永不显示标记行。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label

    label = _continuation_task_label(_TRUNCATED_FOLD_TD)
    assert not label.startswith("<之前的对话"), f"label 显示成标记行垃圾: {label!r}"
    assert "turn_sum" not in label, f"label 含摘要标记残片: {label!r}"
    assert label == "使用Ego浏览器审查vtr-class前端设计", f"未取到原任务: {label!r}"


def test_complete_fold_block_no_after_uses_orig_task():
    """完整折叠块、块后没有任何实际任务 → label 取块内原任务短标签。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label

    td = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "# 本回合摘要（turn_summary）\n\n"
        "## 任务: 杭州三日游攻略\n"
        "- 状态: 在途\n"
        "</之前的对话>\n"
    )
    assert _continuation_task_label(td) == "杭州三日游攻略"


def test_truncated_fold_mount_end_to_end_clean_label():
    """端到端: 截断折叠块 task + 非完成 exit → 挂弹窗、label 干净、问句含「未完成」。"""
    ctx = _FakeCtx(task=_TRUNCATED_FOLD_TD)
    flag, label, _ = _mount_goal_continue_confirm(ctx, "quality_check_failed")
    assert flag is True
    assert label == "使用Ego浏览器审查vtr-class前端设计", f"label={label!r}"
    assert ctx.clarification_question and "未完成" in ctx.clarification_question
    for opt in ctx.clarification_options or []:
        assert "<之前的对话" not in opt["label"], f"选项含折叠标记: {opt['label']!r}"


# ── 2026-12-14: 反问句自我传播污染 ─────────────────────────
# 现场 goal 312e0e99 / 7107729e: agent 自己的反问「那你打算怎么办？接下来。」
# 被伪装成 user 消息写进 <当前任务>/## 任务:/你: 三处，再经「继续执行」拼
# （用户确认继续…）重新注入 → label 自我传播成垃圾。真实原任务是 oil-pipe。

_REFLEXIVE_REAL_TASK = "/Users/Admin/Desktop/oil-pipe 你看看怎么打开这个…"


def _reflexive_td(with_suffix=False, into_h2=True, into_you=False):
    """复刻现场 task_description 形态：折叠块里两条真实任务 + <当前任务> 反问。"""
    tail = "那你打算怎么办？接下来。"
    if with_suffix:
        tail += "（用户确认继续，把上次没做完的补齐）"
    td = (
        "<之前的对话（已折叠，旧任务降级为事实描述）>\n"
        "# 本回合摘要（turn_summary）\n\n"
        "## 任务: /Users/Admin/Desktop/uni-lab-src 你来看看这个…\n"
        "- 状态: ✅ 已完成\n"
        "## 任务: /Users/Admin/Desktop/oil-pipe 你看看怎么打开这个…\n"
        "- 状态: ❌ 未完成 (exit=subagent_verification_missing)\n"
        "</之前的对话>\n\n"
    )
    if into_h2:
        td += f"## 任务: {tail}\n"
    if into_you:
        td += f"你: {tail}\n"
    td += (
        "<摘要点之后的新消息>\n"
        f"你: {tail}\n"
        "</摘要点之后的新消息>\n\n"
        "<当前任务>\n" + tail + "\n</当前任务>\n"
    )
    return td


def test_reflexive_current_task_never_becomes_label():
    """反问句在 <当前任务> 块内 → label 回退到折叠块真实任务，不显示反问。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label

    label = _continuation_task_label(_reflexive_td())
    assert "那你打算" not in label, f"label 显示反问残片: {label!r}"
    assert "怎么办" not in label, f"label 显示反问残片: {label!r}"
    assert label == _REFLEXIVE_REAL_TASK, f"未回退到真实任务: {label!r}"


def test_reflexive_with_continue_suffix_still_rejected():
    """反问句带（用户确认继续…）后缀 → 后缀被剥、反问仍被拒，回退真实任务。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label

    label = _continuation_task_label(_reflexive_td(with_suffix=True, into_h2=True, into_you=True))
    assert "那你打算" not in label, f"label 显示反问残片: {label!r}"
    assert "用户确认继续" not in label, f"label 含续接后缀: {label!r}"
    assert label == _REFLEXIVE_REAL_TASK, f"未回退到真实任务: {label!r}"


def test_bare_reflexive_no_real_task_skips_popup():
    """纯反问、无折叠块真实任务 → label 空，不挂垃圾弹窗（宁可不弹）。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label

    for s in ("那你打算怎么办？接下来。", "不是，你怎么又死了",
              "那你打算怎么办？接下来。（用户确认继续，把上次没做完的补齐）"):
        assert _continuation_task_label(s) == "", f"纯反问不该出 label: {s!r}"


def test_reflexive_mount_end_to_end_clean_label():
    """端到端: 现场形态 task + 非完成 exit → 挂弹窗、label 是真实任务、选项无反问。"""
    ctx = _FakeCtx(task=_reflexive_td(with_suffix=True, into_h2=True, into_you=True))
    flag, label, _ = _mount_goal_continue_confirm(ctx, "subagent_verification_missing")
    assert flag is True
    assert label == _REFLEXIVE_REAL_TASK, f"label={label!r}"
    assert ctx.clarification_question and "那你打算" not in ctx.clarification_question
    for opt in ctx.clarification_options or []:
        assert "那你打算" not in opt["label"], f"选项含反问残片: {opt['label']!r}"
        assert "用户确认继续" not in opt["label"], f"选项含续接后缀: {opt['label']!r}"


def test_reflexive_false_positive_real_tasks_unchanged():
    """防误伤: 真实任务（含「你来看看」「你打算怎么」开头的正常指令）label 不变。"""
    from core.multi_agent_v2.agents.react_core import _continuation_task_label

    cases = {
        "帮我分析一下 TCP 和 UDP 的区别": "帮我分析一下 TCP 和 UDP 的区别",
        "/Users/Admin/Desktop/uni-lab-src 你来看看这个项目是怎么用的":
            "/Users/Admin/Desktop/uni-lab-src 你来看看这个…",
    }
    for raw, expected in cases.items():
        assert _continuation_task_label(raw) == expected, f"误伤真实任务: {raw!r} -> {_continuation_task_label(raw)!r}"
