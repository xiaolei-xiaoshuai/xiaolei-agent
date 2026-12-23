"""回归: 质检门耗尽收尾 → 挂带判词的「继续修复质检/就此收手/放行」弹窗（2026-12-10）

## 现场（用户：「之前的那个弹窗系统做的还是有问题，特别是触发质检过后」）

两个同源的缺陷，都在「触发质检过后」暴露：

**缺陷 1（崩溃）**: 门 4 `_quality_agent_gate` 耗尽时把
`ctx._quality_feedback_history` 写成**字符串**（`str(...) + "\\n- 执行中发现的错误…"`），
而会话内 `_audit_answer_quality` 按 **list-of-dict** 读（`h.get('nudge')`）→
`_hist[-8:]` 对字符串切出**字符** → `AttributeError: 'str' object has no attribute
'get'` 直接崩掉整个 run_react。

**缺陷 2（弹窗错位）**: 门 4 耗尽只置 `exit_reason=quality_check_failed` +
`interrupted=True`，**不挂弹窗、不置 `_verification_blocked`**（会话内
`_audit_answer_quality` 首次耗尽会挂质检弹窗，但门 4 先耗尽的路径漏挂）→
出口落到通用 goal-continue「任务未完成，是否继续执行?」弹窗：40 字截断的任务 label、
判词全丢；用户选「继续执行」→ 盲跑重做 → 质检再 FAIL → 弹窗死循环。

## 修法（react_core，单一 commit）

1. 新增模块级 `_norm_qc_history` / `_render_qc_history`：`_quality_feedback_history`
   统一归一成「结构化 dict 条目」list（容忍遗留字符串形态，永不抛）；门 4 写端
   改写成结构化条目（`parse_qc_verdict` + `nudge`），会话内读端全走归一。
2. 新增出口 `_mount_quality_check_confirm(ctx, _exit)`：`quality_check_failed` 收尾
   + 主代理 + 未挂过 + 续接通道未用过（`_verification_blocked_retries < 1`，与验证门
   「只给 1 次」同红线防死循环）→ 挂与 `_audit_answer_quality` 同款三选项弹窗
   （判词经「继续修复质检」项 description 带进 CLI 验证门分支 `_verification_followup`
   的「上次失败原因」槽，对齐用户拍板「万一质检发现问题，直接告诉他问题是什么，
   然后让他自己去修」），置 `_verification_blocked=True` →
   `_mount_goal_continue_confirm` 的 `not _verification_blocked` 判据自动抑制通用弹窗。
3. 弹窗明细行（2026-12-10 用户第二次现场「到底哪里没通过？它要把东西说清楚」）：
   `_qc_verdict_detail(entry)` 把结构化判词条目渲染成
   「理由=..；根因=..；违反规格=..；要求修复=..」明细（空字段跳过，≤200 字符），
   会话内挂载与出口挂载两处共用 —— 弹窗、last_error（→ CLI「上次失败原因」槽 /
   出口 diagnostic）、续跑指令全链路说清「哪里没通过」，不再只给一句 summary。

## 本文件守卫

A. 格式归一（缺陷 1）: 字符串/混合/None 形态全部归一，会话内读端对门 4 写端产物
   不再崩。
B. 出口挂载矩阵（缺陷 2）: 挂/不挂边界 + 判词透传 + goal-continue 抑制。
C. 出口接线结构守卫: `_mount_quality_check_confirm` 必须先于
   `_mount_goal_continue_confirm` 在 run_react 尾部调用。
D. 真管线 e2e: 口头任务（无文件交付物，不被交付物门短路）+ 脚本化质检 FAIL ×8
   → 出口 dict 带质检三选项 + 判词，goal-continue 不挂。
E. 明细行: 结构化字段（根因/违反规格/要求修复）必须进弹窗 description + last_error，
   两处挂载共用 `_qc_verdict_detail`（源码结构守卫），e2e 出口 diagnostic 带明细。
"""
import re
from unittest.mock import MagicMock, patch

import pytest

import core.multi_agent_v2.agents.quality_agent as _qa
from core.multi_agent_v2.agents.middleware import parse_qc_verdict
from core.multi_agent_v2.agents.react_core import (
    _mount_goal_continue_confirm,
    _mount_quality_check_confirm,
    _norm_qc_history,
    _qc_verdict_detail,
    _render_qc_history,
)
from core.engine.llm_backend import LLMResponse, _StreamReply

# 口头任务（不写文件）→ 交付物门无法短路，答非所问正文走到质检路径。
VERBAL_TASK = "用两三句话解释 TCP 和 UDP 的核心区别，不需要写文件。"
OFF_TOPIC = "今天天气不错，适合出去散步，顺便看看附近有没有咖啡店。"
QC_FAIL = "FAIL: 答非所问 | 修复=改述 TCP/UDP 区别 | 理由=输出与任务要求完全无关"


class _Ctx:
    """够挂载函数读的最小 ctx（与 test_regress_goal_continue_confirm_popup 同款）。"""
    def __init__(self, **kw):
        self.task_description = kw.get("task_description", "写一个排序脚本")
        self.final_answer = kw.get("final_answer", "还没做完")
        self._is_subagent = kw.get("is_subagent", False)
        self._verification_blocked = kw.get("verification_blocked", False)
        self._verification_blocked_retries = kw.get("vb_retries", 0)
        self._quality_agent_retries = kw.get("qc_retries", 0)
        self._quality_feedback_history = kw.get("qc_history", None)
        self.last_error = kw.get("last_error", "")
        self.clarification_options = None
        self.clarification_question = None


def _qc_router():
    """脚本化质检 router: 所有 QC LLM 调用返回 FAIL 判词。"""
    router = MagicMock()
    router.is_available.return_value = True
    router.model = "qc-mock"

    async def _chat(messages, **kw):
        return LLMResponse(content=QC_FAIL, tool_calls=None)

    async def _stream(messages, **kw):
        r = _StreamReply(QC_FAIL)
        r.truncated = False
        return r

    router.chat = _chat
    router.chat_structured_stream = _stream
    router.chat_stream_compat = _stream
    router.chat_structured = lambda m, **k: LLMResponse(content=QC_FAIL, truncated=False)
    return router


# ── A. 格式归一（缺陷 1: 门 4 字符串写端 × 会话内 list 读端 相撞崩 run）────

def test_norm_none_empty():
    ctx = _Ctx()
    assert _norm_qc_history(ctx) == []
    ctx._quality_feedback_history = ""
    assert _norm_qc_history(ctx) == []


def test_norm_legacy_string_form_never_crashes():
    """遗留字符串形态（旧门 4 写法）→ 包成单条 raw 条目，读端 h.get 永不 AttributeError。"""
    ctx = _Ctx(qc_history="第2次质检: 答非所问\n- 执行中发现的错误（质检不通过）：FAIL: …")
    items = _norm_qc_history(ctx)
    assert isinstance(items, list) and len(items) == 1
    assert isinstance(items[0], dict)
    assert "答非所问" in items[0]["summary"]
    # 会话内读端同款渲染路径
    assert "答非所问" in _render_qc_history(ctx)


def test_norm_mixed_list_and_gate4_write_shape():
    """门 4 新写端产物（parse_qc_verdict + nudge）与会话内旧条目混存 → 全 dict。"""
    entry = parse_qc_verdict(QC_FAIL)
    entry["nudge"] = 3
    ctx = _Ctx(qc_history=[{"nudge": 1, "summary": "旧条目"}, "半截字符串", entry])
    items = _norm_qc_history(ctx)
    assert all(isinstance(h, dict) for h in items)
    assert len(items) == 3
    assert items[-1]["summary"] == "输出与任务要求完全无关"
    assert items[-1]["nudge"] == 3


def test_gate4_write_then_inloop_read_no_crash():
    """缺陷 1 现场回放: 门 4 耗尽写历史（新口径结构化）→ 会话内读端切片 + h.get。"""
    ctx = _Ctx()
    # 门 4 写端同款三步
    _qc_entry = parse_qc_verdict(QC_FAIL)
    _qc_entry["nudge"] = 1
    _qc_hist = _norm_qc_history(ctx)
    _qc_hist.append(_qc_entry)
    ctx._quality_feedback_history = _qc_hist[-8:]
    # 会话内读端同款
    _hist = _norm_qc_history(ctx)
    rendered = "\n".join(
        f"- 第{h.get('nudge', '?')}次: 理由={str(h.get('summary', ''))[:80]}"
        for h in _hist[-8:]
    )
    assert "第1次" in rendered


# ── B. 出口挂载矩阵（缺陷 2: QC 耗尽收尾的弹窗错位）────────────────────

def test_qc_exit_first_exhaust_mounts_verdict_popup():
    ctx = _Ctx(qc_retries=3, qc_history=[parse_qc_verdict(QC_FAIL)], last_error="")
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is True
    assert ctx._verification_blocked is True
    opts = ctx.clarification_options
    assert len(opts) == 3
    _by_action = {o["action"]: o for o in opts}
    assert "accepted" in _by_action and "rejected" in _by_action
    assert len(_by_action) == 3  # 放行 spec 是独立 action
    assert "输出与任务要求完全无关" in _by_action["accepted"]["description"], \
        "判词没带进「继续修复」项"
    assert "质检" in ctx.clarification_question
    assert ctx.last_error.startswith("质检未通过:")


def test_qc_exit_verdict_falls_back_to_last_error():
    ctx = _Ctx(qc_history=[], last_error="质检未通过: 答非所问，正文与任务无关")
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is True
    _acc = [o for o in ctx.clarification_options if o["action"] == "accepted"]
    assert "答非所问" in _acc[0]["description"]


def test_qc_exit_no_verdict_anywhere_still_mounts():
    ctx = _Ctx(qc_history=[], last_error="")
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is True
    _acc = [o for o in ctx.clarification_options if o["action"] == "accepted"]
    assert "判词缺失" in _acc[0]["description"]


def test_qc_exit_detail_carries_structured_fields():
    """用户第二次现场「到底哪里没通过？它要把东西说清楚」：
    弹窗 description 与 last_error 必须带结构化明细（根因/违反规格/要求修复），
    不能只给一句 summary。"""
    entry = parse_qc_verdict(QC_FAIL)
    entry["violated_spec_item"] = "第2条: 说明核心区别"
    ctx = _Ctx(qc_retries=3, qc_history=[entry], last_error="")
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is True
    _acc = [o for o in ctx.clarification_options if o["action"] == "accepted"][0]
    assert "理由=输出与任务要求完全无关" in _acc["description"]
    assert "根因=答非所问" in _acc["description"]
    assert "违反规格=第2条" in _acc["description"]
    assert "要求修复=改述 TCP/UDP 区别" in _acc["description"]
    # last_error → 出口 diagnostic/error → CLI「上次失败原因」槽 / -c 续接，同样带明细
    assert "违反规格=第2条" in ctx.last_error
    assert "要求修复=改述 TCP/UDP 区别" in ctx.last_error


def test_subagent_qc_exit_no_mount():
    ctx = _Ctx(is_subagent=True, qc_retries=3)
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is False
    assert ctx.clarification_options is None


def test_already_blocked_no_double_mount():
    """验证/质检门已挂过弹窗（会话内首次耗尽）→ 出口不叠第二个、不覆盖选项。"""
    ctx = _Ctx(verification_blocked=True,
                qc_history=[parse_qc_verdict(QC_FAIL)])
    ctx.clarification_options = [{"label": "已挂的", "action": "accepted"}]
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is False
    assert ctx.clarification_options == [{"label": "已挂的", "action": "accepted"}]


def test_followup_channel_used_no_second_popup():
    """续接通道已用过 1 次（ContextVar 跨 run 继承）→ 二次质检失败照旧如实失败。"""
    ctx = _Ctx(vb_retries=1, qc_retries=3)
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is False
    assert ctx._verification_blocked is False


def test_non_qc_exit_no_mount():
    for er in ("no_progress_8_rounds", "verification_failed", "missing_deliverable"):
        ctx = _Ctx(qc_retries=3)
        assert _mount_quality_check_confirm(ctx, er) is False, er


def test_qc_mount_suppresses_generic_goal_continue():
    """挂上质检弹窗后，通用 goal-continue 弹窗必须被抑制（不叠第二个弹窗）。"""
    ctx = _Ctx(qc_retries=3, qc_history=[parse_qc_verdict(QC_FAIL)])
    assert _mount_quality_check_confirm(ctx, "quality_check_failed") is True
    flag, label, _ = _mount_goal_continue_confirm(ctx, "quality_check_failed")
    assert flag is False, "质检弹窗挂了之后通用弹窗又挂 → 叠双弹窗"
    assert label == ""


# ── C. 出口接线结构守卫 ────────────────────────────────────────────────

def test_exit_site_mounts_qc_popup_before_goal_continue():
    """run_react 尾部必须**先**挂质检弹窗再挂 goal-continue（顺序反了通用弹窗先占位）。"""
    import core.multi_agent_v2.agents.react_core as _rc
    src = _rc.__loader__.get_source(_rc.__name__)
    i_qc = src.index("_mount_quality_check_confirm(ctx, _exit)")
    i_gc = src.index("_mount_goal_continue_confirm(\n        ctx, _exit")
    assert i_qc < i_gc, "出口质检弹窗挂载必须先于 goal-continue 挂载"


# ── D. 真管线 e2e（用户「真实场景测一下」的守卫生物）──────────────────

@pytest.mark.asyncio
async def test_e2e_qc_blocked_exit_carries_verdict_popup(tmp_path, monkeypatch):
    """缺陷 1+2 全链路: 口头任务 + 脚本化质检 FAIL×8 → run 不崩，出口带质检三选项
    且判词在案，goal-continue 不挂。"""
    import tests.regress.test_regress_quality_gate_blocks_fake_completion as _T
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    cmds = [OFF_TOPIC] * 8
    with patch.object(_qa, "get_llm_router", return_value=_qc_router()):
        res, _qc_calls, _prompts = await _T._run_case(
            tmp_path, OFF_TOPIC, QC_FAIL, task=VERBAL_TASK, cmds=cmds)

    assert res.get("exit_reason") == "quality_check_failed", res.get("exit_reason")
    assert res.get("success") is False
    # 缺陷 2: 出口必须走质检弹窗分支（判词带进 CLI 验证门续跑指令），不是通用弹窗
    assert res.get("verification_blocked") is True
    assert res.get("goal_continue") is False
    assert res.get("goal_continue_task") in ("", None)
    opts = res.get("clarification_options") or []
    _acc = [o for o in opts if o.get("action") == "accepted"]
    assert _acc, f"质检三选项没挂上: {opts!r}"
    assert "输出与任务要求完全无关" in _acc[0].get("description", ""), \
        f"判词没带进弹窗: {_acc[0]!r}"
    # E. 明细行: 结构化字段（根因/要求修复）必须说清「哪里没通过」
    assert "根因=答非所问" in _acc[0].get("description", ""), \
        f"根因没带进弹窗: {_acc[0]!r}"
    assert "要求修复=改述 TCP/UDP 区别" in _acc[0].get("description", ""), \
        f"要求修复没带进弹窗: {_acc[0]!r}"
    assert "质检" in str(res.get("clarification_question"))
    # 出口 diagnostic/error ← last_error，续跑指令「上次失败原因」槽的源，同样带明细
    _diag = str(res.get("diagnostic") or res.get("error") or "")
    assert "要求修复=改述 TCP/UDP 区别" in _diag, f"出口 diagnostic 没带明细: {_diag!r}"


@pytest.mark.asyncio
async def test_e2e_qc_blocked_exit_no_crash_on_history_read(tmp_path, monkeypatch):
    """缺陷 1 全链路: 门 4 写历史 → 后续轮会话内读历史不再 AttributeError，
    run 完整走到 QC 耗尽收尾（旧实现在此崩掉整个 run_react）。"""
    import tests.regress.test_regress_quality_gate_blocks_fake_completion as _T
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    cmds = [OFF_TOPIC] * 8
    with patch.object(_qa, "get_llm_router", return_value=_qc_router()):
        res, _qc_calls, _prompts = await _T._run_case(
            tmp_path, OFF_TOPIC, QC_FAIL, task=VERBAL_TASK, cmds=cmds)
    assert res.get("exit_reason") == "quality_check_failed"


# ── E. 明细行（「到底哪里没通过」说清楚，2026-12-10 用户第二次现场）────────

def test_qc_verdict_detail_renders_fields_skips_empty():
    """明细行 = 理由→根因→违反规格→要求修复（空字段跳过）；空条目/None → 空串不崩。"""
    entry = parse_qc_verdict(QC_FAIL)
    d = _qc_verdict_detail(entry)
    assert "理由=输出与任务要求完全无关" in d
    assert "根因=答非所问" in d
    assert "要求修复=改述 TCP/UDP 区别" in d
    assert "违反规格" not in d  # 该判词没给规格字段 → 跳过，不显空键
    # 全空条目 → 空串（调用方回落兜底文案）
    assert _qc_verdict_detail({}) == ""
    assert _qc_verdict_detail(None) == ""
    assert _qc_verdict_detail("不是 dict") == ""


def test_qc_verdict_detail_caps_length():
    """明细 ≤200 字符（弹窗 dim 行宽界，不挤爆选项行）。"""
    entry = {
        "summary": "理由" * 100, "root_cause_category": "根因" * 50,
        "violated_spec_item": "规格" * 50, "required_fix": "修复" * 50,
    }
    assert len(_qc_verdict_detail(entry)) <= 200


def test_both_qc_mount_sites_share_detail_helper():
    """源码结构守卫: 会话内 `_audit_answer_quality` 首耗尽弹窗与出口
    `_mount_quality_check_confirm` 必须共用 `_qc_verdict_detail`（两处措辞不漂移，
    防「出口说清楚了、会内还是老的一句话」回潮）。"""
    import core.multi_agent_v2.agents.react_core as _rc
    src = _rc.__loader__.get_source(_rc.__name__)
    assert src.count("_qc_verdict_detail(") >= 3, (
        "定义 + 会话内挂载 + 出口挂载 三处至少各用一次 _qc_verdict_detail")
