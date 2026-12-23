"""回归守卫: 验证证据门 3 次催改用尽后挂「继续修/收手」弹窗 (2026-11-11)。

## 现场

用户实测反馈: 验证证据门（`answer_card` 的"没做"区）识别得准——能比对出
"最后改完文件之后验证器到底有没有通过"，但两次催改（MAX_NUDGES=2）用完即
`interrupted=True` 硬停，任务被判死，用户无法"继续执行"。

## 修法（本文件钉住的行为）

1. `verify_claim.MAX_NUDGES` 2 → 3。
2. 预算用尽时主代理侧**不再静默判死**：挂弹窗数据到 ctx
   （`clarification_options` = 继续修 / 收手，`clarification_question`，
   `_verification_blocked=True`），`interrupted` 保持 False，
   `exit_reason` 先挂着（收手才正式生效）；数据经 `result.metadata` 透传 CLI。
3. CLI（`chat_handler`）专用分支消费：选「继续」→ 带修复指令
   （`_verification_followup`）续跑 1 次（`_verification_blocked_retries`
   门侧计数把关，防死循环）；选「收手」/取消 → 原样失败显示。
4. 护栏: 子代理（后台跑无交互上下文）不挂弹窗，预算用尽仍直接判死；
   软类（stale_failure）只轻推一次，不挂弹窗。

修复位置:
  - core/multi_agent_v2/agents/verify_claim.py:57 (MAX_NUDGES=3)
  - core/multi_agent_v2/agents/react_core.py::_verification_evidence_gate 耗尽分支
  - core/multi_agent_v2/agents/react_core.py::_completion_contract_gate (3 次 + 弹窗)
  - cli/handlers/chat_handler.py::_verification_followup + 弹窗消费分支
  - core/multi_agent_v2/agents/base/work_agent.py (metadata 透传)
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.middleware import RunContext  # noqa: E402
from core.multi_agent_v2.agents.react_core import (  # noqa: E402
    _completion_contract_gate,
    _postcondition_gate,
)
from core.multi_agent_v2.agents.verify_claim import (  # noqa: E402
    MAX_NUDGES,
    MAX_STALE_NUDGES,
    consume_verification_nudge,
    verification_issue,
)


# ── 构造工具账本 (与 test_regress_verifier_failed_blocks_complete 同模式) ──

def _shell(cmd, text, success=True):
    return {
        "tool_call": {"name": "execute_shell", "arguments": {"command": cmd}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }


def _write(path, content, success=True):
    return {
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "success": success,
        "result": {"content": [{"text": "ok"}]},
    }


_VERIFY_FAIL = _shell(
    "bash verify/verify.sh",
    "[本地] 返回码 1\n=== 9/10 checks passed ===\n  cluster_format: FAIL",
)


def _ctx(**kw):
    c = RunContext(task_description="修复数据管道")
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _declare(ctx, answer="全部修复完成，验证通过"):
    ctx.final_answer = answer
    ctx._agent_declared_complete = True
    return ctx


# ── ① 预算 3 次 ───────────────────────────────────────────────────────

def test_max_nudges_is_three():
    """次数 2→3: 硬类纠正预算单一来源。"""
    assert MAX_NUDGES == 3
    # 软类（改完没重跑 / 声称只在交付物正文）仍只催 1 次, 不动
    assert MAX_STALE_NUDGES == 1


def test_hard_budget_consumes_three_times():
    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    _declare(ctx)
    for i in range(3):
        blocked, reason = _postcondition_gate(ctx)
        assert blocked, f"第 {i + 1} 次是纠正, 不是判死"
        assert reason == "verification_failed", reason
        assert getattr(ctx, "interrupted", False) is False, "纠正期间不许判死"
        _declare(ctx)  # 模型下一轮重新声明完成 (清空 final_answer 后要重新挂上)


# ── ② 三次催改后挂弹窗数据 ────────────────────────────────────────────

def test_exhaustion_attaches_popup_data_main_agent():
    """主代理 + 续接通道未用过: 挂「继续修/收手」两项, 不立即 interrupted。"""
    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    for _ in range(3):
        _declare(ctx)
        _postcondition_gate(ctx)
    _declare(ctx)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked
    assert reason == "verification_failed", reason
    assert getattr(ctx, "interrupted", False) is False, "弹窗态不该立即判死"
    assert getattr(ctx, "_verification_blocked", False) is True
    opts = getattr(ctx, "clarification_options", None)
    assert opts and len(opts) == 2, f"必须挂「继续/收手」两项: {opts!r}"
    assert "继续" in opts[0]["label"]
    assert "收手" in opts[1]["label"]
    assert opts[0]["action"] == "accepted" and opts[1]["action"] == "rejected"
    assert "验证" in getattr(ctx, "clarification_question", "")
    # exit_reason 先挂着: 收手时正式生效
    assert ctx.exit_reason == "verification_failed"


def test_stale_failure_never_gets_popup():
    """软类（stale_failure）只轻推一次, 不挂弹窗、不判死 (误伤: 改完重跑本就会发生)。"""
    ctx = _ctx(tool_results=[_VERIFY_FAIL, _write("/tmp/pipeline.py", "fixed")])
    _declare(ctx)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked
    assert reason == "verification_stale", reason
    _declare(ctx)
    blocked, _reason = _postcondition_gate(ctx)
    assert not blocked, "stale 只催一次, 第二次放行"
    assert getattr(ctx, "interrupted", False) is False
    assert getattr(ctx, "clarification_options", None) is None
    assert getattr(ctx, "_verification_blocked", False) is False


def test_subagent_budget_exhausted_hard_fails_no_popup():
    """护栏: 子代理后台跑、无用户交互上下文 → 不挂弹窗, 直接判死。"""
    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx._is_subagent = True
    for _ in range(3):
        _declare(ctx)
        _postcondition_gate(ctx)
    _declare(ctx)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked
    assert ctx.interrupted is True, "子代理侧必须直接判死"
    assert ctx.exit_reason == "verification_failed"
    assert getattr(ctx, "clarification_options", None) is None, "子代理侧不挂弹窗"
    assert getattr(ctx, "_verification_blocked", False) is True  # 标记照打, 只是不弹


# ── ④ 弹窗选「继续」的修复指令 (纯函数) ──────────────────────────────

def test_verification_followup_text():
    """选「继续」→ 修复指令措辞: 只补缺的 + 修完重跑验证器 + 贴通过输出。

    2026-11-21 P0-B 迁移 (语义换防, 用例未删): 「修完重跑验证器」改为条件句 —
    仅当会话有验证器族运行记录 (has_verifier_family=True, 本例归因「最后一次
    验证失败」即验证器真跑过, 数据自洽) 才出; 无记录时改「补齐证据」(新守卫
    test_regress_verification_followup_wording 管两态)。断言原样保留。
    """
    from cli.handlers import chat_handler

    class _Sel:
        label = "继续修复验证"
        description = "验证未通过: ⛔ 最后一次验证失败 (can't open file)"
        action = "accepted"

    followup = chat_handler._verification_followup(_Sel(), has_verifier_family=True)
    assert "只补缺的" in followup
    assert "不要从头重做" in followup
    assert "重跑验证器" in followup
    assert "贴出通过输出" in followup
    # 失败原因要带进去 (P0-B 后: 门归因槽, 剥掉「验证未通过:」弹窗前缀)
    assert "can't open file" in followup
    # P0-B: 选内置选项无用户文本 → 不许出现「用户补充指示」槽
    assert "用户补充指示" not in followup


def test_picked_option_is_a_valid_selection():
    """真 PickedOption (select_option 返回值) 也能当弹窗选择消费。

    2026-11-21 P0-B 迁移 (语义换防, 用例未删): 9/10 归因 = 验证器真跑过 →
    显式传 has_verifier_family=True 保持「重跑验证器」语义; 缺省 False 时
    结尾改「补齐证据」(措辞条件化, 见 test_regress_verification_followup_wording)。
    """
    from core.multi_agent_v2.agents.clarification_options import PickedOption
    from cli.handlers import chat_handler

    sel = PickedOption(label="继续修复验证", description="验证未通过: 9/10",
                       action="accepted")
    followup = chat_handler._verification_followup(sel, has_verifier_family=True)
    assert "继续修复" in followup or "9/10" in followup
    # 收手 (rejected) 由调用方判掉, 不是本函数的事 — 但 action 语义在
    assert sel.action == "accepted" and sel.is_accepted


# ── ⑤ 续接通道只给 1 次 (防死循环) ───────────────────────────────────

def test_second_exhaustion_no_popup_retry_gate():
    """_verification_blocked_retries >= 1 → 不再挂弹窗, 走原失败路径 (retries
    由 CLI 续跑链路推进; 门侧同会话重入时读 ctx 计数)。"""
    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx._verification_blocked_retries = 1   # 用户已经选过一次「继续」
    for _ in range(3):
        _declare(ctx)
        _postcondition_gate(ctx)
    _declare(ctx)
    blocked, reason = _postcondition_gate(ctx)
    assert blocked
    assert ctx.interrupted is True, "续接通道已用过 → 第二次判死, 不许再弹"
    assert ctx.exit_reason == "verification_failed"
    assert getattr(ctx, "clarification_options", None) is None


# ── ⑥ 完成契约门 3 次 + 同款弹窗 ─────────────────────────────────────

def _contract_ctx():
    """契约判定: 任务明说必需文件, 但从未 write_file → 未满足。"""
    c = RunContext(
        task_description="在 /tmp/contract_x/ 生成 a.txt 和 b.txt 两个文件")
    c.tool_results = []
    return c


def test_contract_gate_nudges_three_times_then_popup():
    ctx = _contract_ctx()
    ctx._agent_declared_complete = True
    ctx.final_answer = "写完了"
    for i in range(3):
        cont, _reason = _completion_contract_gate(ctx)
        assert cont, f"契约门第 {i + 1} 次是纠正, 不是判死"
    cont, _reason = _completion_contract_gate(ctx)
    assert not cont, "3 次用尽后不再纠正"
    assert getattr(ctx, "_verification_blocked", False) is True
    opts = getattr(ctx, "clarification_options", None)
    assert opts and len(opts) == 2, f"契约门同款弹窗: {opts!r}"
    assert "继续" in opts[0]["label"] and "收手" in opts[1]["label"]
    assert "契约" in getattr(ctx, "clarification_question", "")
    assert getattr(ctx, "interrupted", False) is False, "弹窗态不立即判死"
    assert ctx.exit_reason == "completion_contract_unmet"


def test_contract_gate_retry_gate_no_second_popup():
    ctx = _contract_ctx()
    ctx._agent_declared_complete = True
    ctx.final_answer = "写完了"
    ctx._verification_blocked_retries = 1   # 已用过 1 次续接通道
    for _ in range(3):
        _completion_contract_gate(ctx)
    cont, _reason = _completion_contract_gate(ctx)
    assert not cont
    assert ctx.interrupted is True, "retries>=1 → 走原失败路径"
    assert getattr(ctx, "clarification_options", None) is None


# ── ⑥b 收尾兜底（定稿后才发现预算用尽）同款弹窗 ─────────────────────

def test_finalize_verification_issue_attaches_popup():
    """循环被 stall guard 提前收掉（走不到门内耗尽分支）时, 收尾兜底也必须
    挂弹窗 + 不改写归因 —— 这是 `test_regress_verification_gate_text_exit_ordering`
    三个红例的根因（软收尾提升先把它洗成 completed_with_answer）。"""
    from core.multi_agent_v2.agents.react_core import _finalize_verification_issue

    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx.final_answer = "全部修复完成，验证通过"
    ctx.exit_reason = "idle_round_limit"
    for _ in range(MAX_NUDGES):          # 预算在循环里已烧完
        consume_verification_nudge(
            ctx, {"kind": "failed", "counter": "_verify_fail_nudges", "message": "x"})
    _finalize_verification_issue(ctx)
    assert ctx.exit_reason == "verification_failed", ctx.exit_reason
    assert getattr(ctx, "_verification_blocked", False) is True
    assert getattr(ctx, "interrupted", False) is False, "主代理挂弹窗态不判死"
    assert len(getattr(ctx, "clarification_options", None) or []) == 2
    # P1-C (2026-11-21) 语义换防: 收尾注从通用「验证证据不足」改成按 kind 出文案
    # (verification_failed 的专属归因句), 测试未删。
    assert "验证器最后一次运行是红的" in (ctx.final_answer or "")


def test_popup_strips_stale_middleware_kill_hint():
    """真机实测 (2026-11-11, session xl-scn-a): 循环被 plan_check 强杀 → 收尾先追加
    「中途强制终止」提示, 收尾兜底才把归因压回 verification_failed 并挂弹窗。
    用户此刻被问「继续修 / 收手」, 正文再写"已被强制终止, 用 -c 续接"是自相矛盾的
    错误指路（弹窗本身就提供续跑）——弹窗态必须剔掉这条提示, 正文其余部分保留。"""
    from core.multi_agent_v2.agents.react_core import (
        _MIDDLEWARE_KILL_HINT,
        _finalize_verification_issue,
    )

    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx.final_answer = "hello.txt 已创建（12 字节）。" + _MIDDLEWARE_KILL_HINT
    ctx.exit_reason = "middleware_kill_plan"
    for _ in range(MAX_NUDGES):
        consume_verification_nudge(
            ctx, {"kind": "failed", "counter": "_verify_fail_nudges", "message": "x"})
    _finalize_verification_issue(ctx)
    _ans = ctx.final_answer or ""
    assert getattr(ctx, "clarification_options", None), "应挂弹窗"
    assert "中途强制终止" not in _ans, _ans
    assert "xiaolei -c" not in _ans, _ans
    assert "hello.txt 已创建（12 字节）。" in _ans, _ans
    # P1-C (2026-11-21) 语义换防: 收尾注按 kind 出文案 (verification_failed 专属归因句),
    # 原通用「验证证据不足」断言迁移, 测试未删。
    assert "验证器最后一次运行是红的" in _ans, _ans


def test_subagent_keeps_middleware_kill_hint():
    """非弹窗路径（子代理 / 续接已用过）不动原语义: -c 续接提示照旧保留。"""
    from core.multi_agent_v2.agents.react_core import (
        _MIDDLEWARE_KILL_HINT,
        _finalize_verification_issue,
    )

    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx._is_subagent = True
    ctx.final_answer = "hello.txt 已创建。" + _MIDDLEWARE_KILL_HINT
    ctx.exit_reason = "middleware_kill_plan"
    for _ in range(MAX_NUDGES):
        consume_verification_nudge(
            ctx, {"kind": "failed", "counter": "_verify_fail_nudges", "message": "x"})
    _finalize_verification_issue(ctx)
    assert ctx.interrupted is True
    assert getattr(ctx, "clarification_options", None) is None
    assert "中途强制终止" in (ctx.final_answer or "")


def test_finalize_verification_issue_subagent_no_popup():
    from core.multi_agent_v2.agents.react_core import _finalize_verification_issue

    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx._is_subagent = True
    ctx.final_answer = "验证通过"
    for _ in range(MAX_NUDGES):
        consume_verification_nudge(
            ctx, {"kind": "failed", "counter": "_verify_fail_nudges", "message": "x"})
    _finalize_verification_issue(ctx)
    assert ctx.exit_reason == "verification_failed"
    assert ctx.interrupted is True, "子代理侧收尾兜底也直接判死"
    assert getattr(ctx, "clarification_options", None) is None


def test_finalize_verification_issue_noop_when_budget_left():
    """预算没烧完 → 收尾兜底不越权改归因（留给主循环继续催改）。"""
    from core.multi_agent_v2.agents.react_core import _finalize_verification_issue

    ctx = _ctx(tool_results=[_VERIFY_FAIL])
    ctx.final_answer = "验证通过"
    ctx.exit_reason = "completed_with_answer"
    _finalize_verification_issue(ctx)
    assert ctx.exit_reason == "completed_with_answer"
    assert getattr(ctx, "_verification_blocked", False) is False
    assert getattr(ctx, "clarification_options", None) is None


# ── ⑥c 续接计数跨 run 传递（ContextVar, 防二次弹窗）─────────────────

def test_followup_retries_contextvar_roundtrip():
    from core.multi_agent_v2.agents.verify_claim import (
        verification_followup,
        verification_followup_retries,
    )

    assert verification_followup_retries() == 0
    with verification_followup(1):
        assert verification_followup_retries() == 1
    assert verification_followup_retries() == 0, "退出上下文必须还原"
    with verification_followup(0):   # 下限钳到 1: 「继续」只用一次
        assert verification_followup_retries() == 1


def test_run_react_seeds_retries_from_contextvar():
    """run_react 建 ctx 时读 ContextVar → 续跑那次门侧不再二次弹窗。"""
    src = (REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text()
    assert "ctx._verification_blocked_retries = verification_followup_retries()" in src
    cli_src = (REPO_ROOT / "cli" / "handlers" / "chat_handler.py").read_text()
    assert cli_src.count("with verification_followup(_vb_retry):") >= 2, \
        "两个 handler 的「继续」分支都要带上续接计数"


# ── ⑦ 结果 dict 透传键 (run_react return dict 层) ───────────────────

def test_run_react_result_carries_verification_blocked_key():
    """run_react 收尾 return dict 带 verification_blocked 键 → metadata 透传 CLI。

    不跑全量 LLM — 按源码扫描 return dict 字面量 (与本仓其它透传守卫同口径)。
    """
    src = (REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text()
    anchor = src.index('"clarification_options": getattr(ctx, "clarification_options"')
    block = src[anchor:anchor + 900]
    # 2026-11-27 C8 black 重排: 这两键可能被拆成多行 (getattr( 换行), 用空白容错
    # 正则替代精确单行字面量 (语义不变: 两键都在 return dict 锚点之后的 900 字内)。
    assert re.search(
        r'"verification_blocked"\s*:\s*getattr\(\s*ctx\s*,\s*"_verification_blocked"\s*,\s*False\s*\)',
        block,
    ), "verification_blocked 键漏透传 (return dict 层)"
    assert re.search(
        r'"verification_blocked_retries"\s*:\s*getattr\(\s*ctx\s*,\s*"_verification_blocked_retries"\s*,\s*0\s*\)',
        block,
    ), "verification_blocked_retries 键漏透传 (return dict 层)"


def test_work_agent_metadata_carries_verification_blocked_key():
    """WorkAgent.metadata 透传 verification_blocked (CLI 消费面)。"""
    src = (REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "base" / "work_agent.py").read_text()
    assert '"verification_blocked": result.get("verification_blocked", False)' in src


def test_cli_has_verification_popup_branch():
    """chat_handler 两个 handler 都有验证弹窗专用分支 (选继续→修复指令续跑)。"""
    src = (REPO_ROOT / "cli" / "handlers" / "chat_handler.py").read_text()
    assert src.count('meta.get("verification_blocked") and meta.get("clarification_options")') >= 2, \
        "handle_smart_request 与 handle_smart_request_with_history 各一处"
    assert "_verification_followup" in src


def test_soft_issues_never_attach_popup():
    """所有 soft 类 issue (severity=soft / stale) 不挂弹窗 — 遍历 verification_issue
    返回的软类, 确认门路径放行且无弹窗数据。"""
    # stale_failure: 验证器失败后又改文件
    ctx = _ctx(tool_results=[_VERIFY_FAIL, _write("/tmp/pipeline.py", "x")])
    issue = verification_issue(ctx, "")
    assert issue and issue["kind"] == "stale_failure", issue
    _declare(ctx)
    assert _postcondition_gate(ctx)[0]
    _declare(ctx)
    blocked, _r = _postcondition_gate(ctx)
    assert not blocked
    assert getattr(ctx, "clarification_options", None) is None


# ── ⑧ 契约门收尾兜底 (P1-A, 2026-11-12) ───────────────────────────────

def test_finalize_contract_issue_attaches_popup():
    """契约未满足且走别的出口 (轮次耗尽/早退出) → 收尾兜底挂「继续补齐契约/收手」弹窗,
    归因压回 completion_contract_unmet 不被洗白, 不立即判死。"""
    from core.multi_agent_v2.agents.react_core import _finalize_contract_issue

    ctx = _contract_ctx()
    ctx.final_answer = "写完了"
    ctx._agent_declared_complete = True
    ctx.exit_reason = "idle_round_limit"
    _finalize_contract_issue(ctx, "缺少必需文件: /tmp/contract_x/a.txt")
    assert ctx.exit_reason == "completion_contract_unmet", ctx.exit_reason
    assert getattr(ctx, "_verification_blocked", False) is True
    assert getattr(ctx, "interrupted", False) is False, "主代理挂弹窗态不判死"
    opts = getattr(ctx, "clarification_options", None)
    assert opts and len(opts) == 2, f"必须挂「继续/收手」两项: {opts!r}"
    assert "继续" in opts[0]["label"]
    assert "收手" in opts[1]["label"]
    assert "契约" in getattr(ctx, "clarification_question", "")


def test_finalize_contract_issue_noop_when_retry_used():
    """续接已用过 (retries>=1) → 不挂弹窗、不越权改归因 (防死循环不变)。"""
    from core.multi_agent_v2.agents.react_core import _finalize_contract_issue

    ctx = _contract_ctx()
    ctx.final_answer = "写完了"
    ctx._agent_declared_complete = True
    ctx._verification_blocked_retries = 1
    ctx.exit_reason = "idle_round_limit"
    _finalize_contract_issue(ctx, "缺少必需文件: /tmp/contract_x/a.txt")
    assert getattr(ctx, "clarification_options", None) is None, "retries>=1 不挂弹窗"
    assert getattr(ctx, "_verification_blocked", False) is False
    assert ctx.exit_reason == "idle_round_limit", "不越权改归因, 交还调用方如实标注"


def test_finalize_contract_issue_noop_when_no_final_answer():
    """无正文 → 不越权 (契约兜底只处理「准备收尾」场景)。"""
    from core.multi_agent_v2.agents.react_core import _finalize_contract_issue

    ctx = _contract_ctx()
    ctx.final_answer = ""
    ctx._agent_declared_complete = True
    ctx.exit_reason = "idle_round_limit"
    _finalize_contract_issue(ctx, "缺少必需文件: /tmp/contract_x/a.txt")
    assert getattr(ctx, "clarification_options", None) is None
    assert getattr(ctx, "_verification_blocked", False) is False


def test_finalize_contract_issue_subagent_no_popup():
    """子代理侧收尾兜底不挂弹窗 (后台跑无交互上下文), 归因交还调用方。"""
    from core.multi_agent_v2.agents.react_core import _finalize_contract_issue

    ctx = _contract_ctx()
    ctx._is_subagent = True
    ctx.final_answer = "写完了"
    ctx._agent_declared_complete = True
    _finalize_contract_issue(ctx, "缺少必需文件: /tmp/contract_x/a.txt")
    assert getattr(ctx, "clarification_options", None) is None, "子代理侧不挂弹窗"
    assert getattr(ctx, "_verification_blocked", False) is False


def test_finalize_contract_issue_verification_already_blocked_no_double_popup():
    """验证门已挂弹窗 (_verification_blocked=True) → 契约兜底不重复挂, 归因不覆盖。"""
    from core.multi_agent_v2.agents.react_core import _finalize_contract_issue

    ctx = _contract_ctx()
    ctx.final_answer = "写完了"
    ctx._agent_declared_complete = True
    ctx._verification_blocked = True  # 模拟验证门先挂过弹窗
    _finalize_contract_issue(ctx, "缺少必需文件: /tmp/contract_x/a.txt")
    # 验证门弹窗数据保留, 不被契约弹窗覆盖 (归因不洗白)
    assert getattr(ctx, "_verification_blocked", False) is True


# ── ⑨ 非交互场景自动「继续」(P1-B, 2026-11-12) ────────────────────────

def test_is_interactive_tty_non_tty_returns_false(monkeypatch):
    """非交互判定: 无 TUI 会话 + stdin/stdout 非 TTY → False。"""
    import sys
    from cli.handlers import chat_handler

    # monkeypatch tui_bridge.active_session → None (无 TUI 会话)
    monkeypatch.setattr(
        "cli.tui_bridge.active_session", lambda: None, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False, raising=False)
    assert chat_handler._is_interactive_tty() is False


def test_is_interactive_tty_tty_returns_true(monkeypatch):
    """交互判定: stdin/stdout 是 TTY (无 TUI) → True。"""
    import sys
    from cli.handlers import chat_handler

    monkeypatch.setattr(
        "cli.tui_bridge.active_session", lambda: None, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    assert chat_handler._is_interactive_tty() is True


def test_is_interactive_tty_tui_returns_true(monkeypatch):
    """交互判定: TUI 会话活着 → True (即使非 TTY, TUI 用 pick_blocking)。"""
    import sys
    from cli.handlers import chat_handler

    monkeypatch.setattr(
        "cli.tui_bridge.active_session", lambda: object(), raising=False)
    assert chat_handler._is_interactive_tty() is True


def test_non_interactive_branch_wired_in_both_handlers():
    """源码接线: 非交互自动「继续」判定接入两个 handler 的验证弹窗分支 (防回潮静默收手)。

    2026-11-12: 内联判定抽成模块级 `_non_interactive_auto_continue` (WARNING 单一来源,
    可单测/E2E 直接驱动), 两个 handler 各调一次。本断言语义迁移 (非交互自动继续接线 +
    续接通道不变), 测试未删。
    """
    src = (REPO_ROOT / "cli" / "handlers" / "chat_handler.py").read_text()
    assert "def _is_interactive_tty" in src, "非交互判定工具函数存在"
    assert "def _non_interactive_auto_continue" in src, "非交互自动继续判定函数 (WARNING 单一来源) 存在"
    # 两个 handler 的验证弹窗分支各调一次 (非交互 → 自动「继续」/ 交互 → select_option)
    assert src.count("_non_interactive_auto_continue(meta, _vb_opts)") >= 2, \
        "handle_smart_request 与 handle_smart_request_with_history 各一处"
    # 自动继续必须走同一份续接计数通道 (ContextVar, 防死循环不变)
    assert src.count("with verification_followup(_vb_retry):") >= 2
    # WARNING 日志只在 _non_interactive_auto_continue 里打 (单一来源, 两处 handler 不各写一套):
    # 数 f-string 调用行 (结尾是 "f\" (续接 {_retry0 + 1}/1)\")"); docstring 里的说明行
    # 是 「（续接 N/1）」 占位符形态, 不含 _retry0, 不会被数进来。
    assert src.count('f" (续接 {_retry0 + 1}/1)"') == 1, "WARNING 文案必须单一来源 (1 处日志调用)"


def test_finalize_contract_issue_wired_before_promote():
    """契约收尾兜底接线: 收尾咽喉调用 `_finalize_contract_issue` 且先于
    `_promote_soft_stop` (归因不被洗白), 调用点只有一处 (防重复挂弹窗)。

    2026-12-20 语义迁移 (用例未删): 调用点改传 verdict 作第三参
    (`_finalize_contract_issue(ctx, _cv_detail, _cv)`) —— 收尾兜底弹窗挂「任务
    进度核对」数据块 (core 零 UI, CLI 渲染 ✅/❌/▶), 守卫同步钉新签名。
    """
    src = (REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text()
    _cv_call = "_finalize_contract_issue(ctx, _cv_detail, _cv)"
    _cv_pos = src.index(_cv_call)
    # 提升调用点 = `_new_exit = _promote_soft_stop(` (定义是 `def _promote_soft_stop`,
    # 在文件更早处, 不能拿它当锚点)
    _promote_pos = src.index("_new_exit = _promote_soft_stop")
    assert _cv_pos < _promote_pos, "契约兜底必须在软收尾提升之前调用"
    assert src.count(_cv_call) == 1, "调用点单一"
    # 旧双参调用形不许回来 (弹窗挂进度块依赖 verdict 第三参):
    assert "_finalize_contract_issue(ctx, _cv_detail)" not in src.replace(_cv_call, ""), \
        "双参旧调用形必须迁移到三参 (verdict 挂进度块)"


def test_non_interactive_branch_semantics():
    """分支语义单测: _is_interactive_tty 三态 (TUI 活 / TTY / 非交互) 各归其位。"""
    import sys
    from unittest import mock
    from cli.handlers import chat_handler

    with mock.patch("cli.tui_bridge.active_session", return_value=object()):
        assert chat_handler._is_interactive_tty() is True, "TUI 会话活着 → 可弹"
    with mock.patch("cli.tui_bridge.active_session", return_value=None), \
         mock.patch.object(sys.stdin, "isatty", return_value=True), \
         mock.patch.object(sys.stdout, "isatty", return_value=True):
        assert chat_handler._is_interactive_tty() is True, "双 TTY → 可弹"
    with mock.patch("cli.tui_bridge.active_session", return_value=None), \
         mock.patch.object(sys.stdin, "isatty", return_value=False), \
         mock.patch.object(sys.stdout, "isatty", return_value=False):
        assert chat_handler._is_interactive_tty() is False, "无 TUI 且非 TTY → 非交互"


def test_non_interactive_auto_continue_behavior():
    """_non_interactive_auto_continue: 非交互 retries<1 → 自动「继续」(PickedOption);
    retries>=1 → 收手 None; 交互 → 不自动 (False, None, 交 select_option)。"""
    import sys
    from unittest import mock
    from cli.handlers import chat_handler

    _opts = [
        {"label": "继续修复验证", "description": "9/10", "action": "accepted"},
        {"label": "就此收手", "description": "保留", "action": "rejected"},
    ]
    _meta0 = {"verification_blocked": True, "verification_blocked_retries": 0,
              "clarification_options": _opts}
    _meta1 = {"verification_blocked": True, "verification_blocked_retries": 1,
              "clarification_options": _opts}
    # 非交互 + retries=0 → 自动「继续」
    with mock.patch("cli.tui_bridge.active_session", return_value=None), \
         mock.patch.object(sys.stdin, "isatty", return_value=False), \
         mock.patch.object(sys.stdout, "isatty", return_value=False):
        auto, sel = chat_handler._non_interactive_auto_continue(_meta0, _opts)
        assert auto is True, "非交互 + retries=0 → 自动继续"
        assert sel is not None and sel.action in ("accepted", "edited")
        assert "继续" in str(sel.label)
        # 非交互 + retries=1 → 收手
        auto1, sel1 = chat_handler._non_interactive_auto_continue(_meta1, _opts)
        assert auto1 is False and sel1 is None, "retries>=1 → 收手 (防死循环)"
    # 交互 (TUI 活) → 不自动, 交 select_option
    with mock.patch("cli.tui_bridge.active_session", return_value=object()):
        auto2, sel2 = chat_handler._non_interactive_auto_continue(_meta0, _opts)
        assert auto2 is False and sel2 is None, "交互场景不自动继续 (走 select_option)"


def test_non_interactive_auto_continue_logs_warning():
    """可观测性闭环 (E2E 遗留 2): 非交互自动「继续」必须打 WARNING「自动选择继续修复」,
    且该日志在 _non_interactive_auto_continue 里单一来源打 (两处 handler 不各写一套)。"""
    import sys
    import logging
    from unittest import mock
    from cli.handlers import chat_handler

    _opts = [
        {"label": "继续修复验证", "description": "9/10", "action": "accepted"},
        {"label": "就此收手", "description": "保留", "action": "rejected"},
    ]
    _meta0 = {"verification_blocked": True, "verification_blocked_retries": 0,
              "clarification_options": _opts}

    recs: list[str] = []

    class _Cap(logging.Handler):
        def emit(self, record):
            if record.levelname == "WARNING":
                recs.append(record.getMessage())

    lg = logging.getLogger("cli.handlers.chat_handler")
    cap = _Cap()
    lg.addHandler(cap)
    lg.setLevel(logging.WARNING)
    try:
        with mock.patch("cli.tui_bridge.active_session", return_value=None), \
             mock.patch.object(sys.stdin, "isatty", return_value=False), \
             mock.patch.object(sys.stdout, "isatty", return_value=False):
            auto, sel = chat_handler._non_interactive_auto_continue(_meta0, _opts)
        assert auto is True
        assert any("非交互场景" in m and "自动选择继续修复" in m for m in recs), \
            f"必须打 WARNING「非交互场景…自动选择继续修复」, 实际日志: {recs!r}"
    finally:
        lg.removeHandler(cap)



# ── ⑩ 验证器 verdict: 退出码事实压过绿色短语 (P1-C, 2026-11-12) ─────────
#
# 非交互 E2E Phase A 暴露: 红验证器脚本 `echo "OK: 1/1 checks passed"` + `exit 1`
# 被 _CHECKS_SUMMARY_RE 命中绿色短语 → verdict=pass → 假完成 completed_with_answer。
# 修法: 退出码事实 (本地 executor 回显「返回码 N」/ 结构化回执 exit_code) 先取,
# 非 0 时绿色短语一律不作数。

def _verdict_result(text: str, metadata=None, success=True):
    r = {
        "tool_call": {"name": "execute_shell", "arguments": {"command": "bash /tmp/verify.sh"}},
        "success": success,
        "result": {"content": [{"text": text}]},
    }
    if metadata is not None:
        r["metadata"] = metadata
    return r


def test_verdict_exit_code_1_beats_echoed_green_phrase():
    """本地 executor 回显「返回码 1」+ 脚本 echo 绿色短语 → 必须判 fail。"""
    from core.multi_agent_v2.agents.verify_claim import verification_verdict

    v, _ev = verification_verdict(_verdict_result(
        "◆ execute_shell · command=bash /tmp/verify.sh\n"
        "[本地] 返回码 1\n"
        "[verify] OK: 1/1 checks passed\n"))
    assert v == "fail", f"exit 1 + 回显绿色短语必须判 fail, 实际 {v}"


def test_verdict_exit_code_0_keeps_green_phrase():
    """负向对照: 「返回码 0」+ 绿色短语 → 照旧判 pass (不误杀真绿验证器)。"""
    from core.multi_agent_v2.agents.verify_claim import verification_verdict

    v, _ev = verification_verdict(_verdict_result(
        "◆ execute_shell · command=bash /tmp/verify.sh\n"
        "[本地] 返回码 0\n"
        "[verify] OK: 1/1 checks passed\n"))
    assert v == "pass", f"exit 0 + 绿色短语应判 pass, 实际 {v}"


def test_verdict_fact_receipt_exit_1_beats_green():
    """结构化事实回执 _fact.exit=1 + 绿色短语 → 判 fail (优先级高于文本)。"""
    from core.multi_agent_v2.agents.verify_claim import verification_verdict

    r = {
        "tool_call": {"name": "execute_shell", "arguments": {"command": "bash /tmp/verify.sh"}},
        "success": True,
        "result": {"content": [{"text": "[verify] OK: 1/1 checks passed\n"}],
                   "_fact": {"exit": 1}},
    }
    v, _ev = verification_verdict(r)
    assert v == "fail", f"fact_receipt exit=1 必须压过绿色短语, 实际 {v}"


def test_verdict_0_of_1_checks_passed_is_fail():
    """0/1 checks passed (n≠m) → 判 fail (旧实现 passed==total 口径不变)。"""
    from core.multi_agent_v2.agents.verify_claim import verification_verdict

    v, _ev = verification_verdict(_verdict_result(
        "[本地] 返回码 1\n[verify] 0/1 checks passed\n"))
    assert v == "fail"


def test_verdict_sandbox_echoed_green_no_exit_code_is_pass():
    """沙盒 executor 无退出码回显 (✅ 执行成功) + 绿色短语 → 判 pass (不误杀)。"""
    from core.multi_agent_v2.agents.verify_claim import verification_verdict

    v, _ev = verification_verdict(_verdict_result(
        "◆ execute_shell · command=bash /tmp/verify.sh\n"
        "[沙盒] ✅ 执行成功(退出码 0)\n"
        "[verify] OK: 1/1 checks passed\n"))
    assert v == "pass", f"沙盒成功 + 绿色短语应判 pass, 实际 {v}"

