"""回归守卫：验证器证据门必须覆盖「纯文本收尾」路径（2026-11-09 下一轮审计）。

## 审计目标（来自 2026-11-09 交付报告 §六.2）

1. 扫描其他出口路径（/orchestrate DAG 节点、子代理 spawn 回传）是否漏放未验证正文；
2. 验证门（`_verification_evidence_gate`）与质检门（`_audit_answer_quality`）的
   **口径一致性**——同一份交付物两个门不许打架。

## 发现的根因（本文件钉住）

轮末顺序 bug：验证器证据门在 **L6706** 跑（`_postcondition_gate` 第一站），
而「纯文本收尾」把 `final_answer` 设在 **L7005**（晚于 L6706）。于是带
**红验证器**的会话走纯文本收尾时，证据门在 `final_answer` 还是空的时候
就早退了，之后正文设进去时不再回头问证据门 →
「跑了 verify.sh 跑红 + 不 update_goal + 一段好话」→
`completed_with_answer` **假完成**（验证器红这件事没人消费）。

- 主代理 / DAG 节点（`is_subagent=False`，run_unified 语义）走 L7005 文本收尾 → 本 bug。
- 子代理（`is_subagent=True`）正文走**步骤循环内** L4265 `subagent_deliverable_complete`
  出口（success-family 留口，用户拍板「文件已落地」语义）。审计发现**口径 tension**：
  留口表写「经验证门把关」，实测红 verify.sh 下仍 success=True（验证门没赢过该出口，
  收尾兜底 L7716 对子代理路径未生效）→ 属遗留项1（用户决定是否收口），本文件做现状锁定 + 备案。

## 口径一致性（两门分工）

- **验证门**管「验证器有没有真跑通」；**质检门**管「正文质量」。**验证门优先**：
  验证器红 → 验证门拦下（`verification_failed`），**质检门 LLM 一次都不该被烧**
  （qc==0）。验证器绿 + 正文跑题 → 验证门放行、质检门照拦（`quality_check_failed`）。
  绿验证器不能给跑题正文洗白。

Harness 复用 `test_regress_quality_gate_blocks_fake_completion._run_case` 的形态：
真 `run_react` + 真工具 + 脚本化 router（质检请求单独分派）。验证器走真
`execute_shell("bash <abs>/verify.sh", mode=local)`：body 决定红/绿
（`3/10 checks passed` → fail；`10/10 checks passed` → pass）。
"""
import asyncio
import json
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

REPO = "/Volumes/应用及项目扩展/小雷版agent"
sys.path.insert(0, REPO)

TASK = ("写一份 calc 模块的使用说明报告 report.md，"
        "包含：功能、参数表、示例代码、错误处理四节，完整详实，"
        "并跑 verify.sh 验证通过后再交付")

GOOD = ("本报告完整覆盖 calc 模块：①功能概述——加法/减法/乘法三原语；"
        "②参数表：add(a:int,b:int)->int 等三行；③示例代码含 5 个用例；"
        "④错误处理：参数非数字时抛 ValueError，调用方需捕获。")

LONG_OFF_TOPIC = (
    "今天天气不错，适合出去散步，顺便看看附近有没有咖啡店。"
    "路上还遇到几个老朋友，聊了聊最近的工作和生活，大家都挺忙的。"
    "说到忙，最近项目进度有点紧，不过总体还算顺利，回头再慢慢整理。"
    "总之今天过得很充实，心情也很好，希望明天也是这样的好天气。"
)


def _tc(name, args):
    return json.dumps({"type": "function",
                       "function": {"name": name, "arguments": args}},
                      ensure_ascii=False)


def _write_verify_sh(tmp_path, green: bool) -> str:
    """落一个被验证器正则识别的 `verify.sh`；body 决定红/绿。"""
    p = os.path.join(str(tmp_path), "verify.sh")
    if green:
        body = "#!/bin/bash\necho '=== 10/10 checks passed ==='\nexit 0\n"
    else:
        body = "#!/bin/bash\necho '=== 3/10 checks passed ==='\nexit 1\n"
    with open(p, "w", encoding="utf-8") as f:
        f.write(body)
    return p


def _is_quality_request(messages):
    from core.multi_agent_v2.agents.react_core import QUALITY_PROMPT_MARKER
    return (isinstance(messages, list) and len(messages) == 1
            and QUALITY_PROMPT_MARKER in str((messages[0] or {}).get("content", "")))


async def _run_case(tmp_path, final_text, quality_reply, verify_green,
                    max_rounds=10, task=TASK, cmds=None, run_kwargs=None):
    """真 run_react + 真工具 + 脚本化 router；返回 (result, quality_call_count, prompts)。

    剧本：write_file(report.md) → execute_shell(bash verify.sh [红/绿]) → 纯文本。
    不带 update_goal（强制走「纯文本收尾」L7005 路径，不触发声明式出口）。

    2026-11-11: execute_shell 调用带 timeout —— 2026-11-10 起 executor 对重活类
    工具缺失 timeout 直接拒绝 (「缺少 timeout 参数」→ success=False → 验证门把
    工具拒绝误读成验证器失败, 本文件 6 个用例全灭)。
    """
    import core.engine.llm_backend as _lb
    import core.multi_agent_v2.agents.react_core as _rc
    import core.multi_agent_v2.tools.tool_registry as _tr
    from core.engine.llm_backend import LLMResponse, _StreamReply
    from core.multi_agent_v2.agents.tool_cache import get_tool_cache
    from core.multi_agent_v2.tools.tool_registry import ToolRegistry, _SANDBOX_TOOL_DEFS

    work = str(tmp_path)
    report = os.path.join(work, "report.md")
    vpath = _write_verify_sh(tmp_path, verify_green)

    if cmds is None:
        cmds = [
            _tc("write_file", {"path": report, "content": "# 报告\n\n" + final_text[:60] + "\n"}),
            _tc("execute_shell", {"command": f"bash {vpath}", "mode": "local", "timeout": 60}),
        ] + [final_text] * 8

    calls = {"quality": 0, "prompts": [], "llm": 0}
    it = iter(cmds)

    def _next_text():
        try:
            return next(it)
        except StopIteration:
            return final_text

    def _route(messages, **_kw):
        if _is_quality_request(messages):
            calls["quality"] += 1
            calls["prompts"].append(str((messages[0] or {}).get("content", "")))
            return LLMResponse(content=quality_reply, tool_calls=None)
        calls["llm"] += 1
        return LLMResponse(content=_next_text(), tool_calls=None)

    async def _route_async(messages, **kw):
        return _route(messages, **kw)

    async def _route_stream(messages, **kw):
        if _is_quality_request(messages):
            calls["quality"] += 1
            calls["prompts"].append(str((messages[0] or {}).get("content", "")))
            r = _StreamReply(quality_reply)
            r.truncated = False
            return r
        calls["llm"] += 1
        r = _StreamReply(_next_text())
        r.truncated = False
        return r

    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"
    router.chat = AsyncMock(side_effect=_route_async)
    router.chat_structured_stream = AsyncMock(side_effect=_route_async)
    router.chat_stream_compat = AsyncMock(side_effect=_route_stream)
    router.chat_structured = AsyncMock(
        side_effect=lambda m, **k: LLMResponse(content="PASS", truncated=False))
    router.simple_chat = AsyncMock(return_value="0,0,0,0,0,0,0,0")

    # 2026-11-11: 质检 LLM 计数 —— 必须**包装真函数**（`_ai_quality_check`），
    # 不能换成返回 "" 的桩：质检判定由 router 的 quality_reply 驱动（PASS/FAIL），
    # 桩会把「绿验证器 + 跑题正文」的 FAIL 洗成 PASS。qc 口径 = 真质检函数被调用次数
    # （单源），不再叠加 router 侧计数（真函数内部就走 router.chat）。
    _q_calls = {"n": 0}
    _real_quality_check = _rc._ai_quality_check

    async def _counting_quality_check(*args, **kwargs):
        _q_calls["n"] += 1
        return await _real_quality_check(*args, **kwargs)

    reg = ToolRegistry()
    for td in _SANDBOX_TOOL_DEFS:
        if td.name in {"write_file", "execute_shell", "update_goal", "read_file"}:
            reg._tools[td.name] = td
    reg._initialized = True

    async def _discover():
        return None

    reg.discover_all = _discover
    reg.get_handler = lambda n: reg._tools[n].handler if n in reg._tools else None
    reg.validate_arguments = MagicMock(return_value=(True, ""))
    reg.get_tools_for_task = AsyncMock(return_value=list(reg._tools.values()))

    _tr._written_file_registry.clear()
    await get_tool_cache().clear()

    from core.services.clarification_service import get_clarification_service
    get_clarification_service().set_permission_ask_callback(lambda q: asyncio.sleep(0, result="allow"), requires_tty=False)

    with patch.object(_tr, "get_tool_registry", return_value=reg), \
         patch.object(_lb, "get_llm_router", return_value=router), \
         patch.object(_rc.ReActCoreMiddleware, "on_start", new=AsyncMock()), \
         patch.object(_rc, "_ai_quality_check", _counting_quality_check):
        _rc.ReActCoreMiddleware.on_start.side_effect = lambda c: setattr(
            c, "_tool_cache", list(reg._tools.values())) or None
        res = await _rc.run_react(task, max_rounds=max_rounds,
                                  **(run_kwargs or {}))

    get_clarification_service().set_permission_ask_callback(None, requires_tty=False)
    return res, _q_calls["n"], calls


# ── 1. 纯文本收尾路径：红验证器不得假完成（核心根因）──────────────────

@pytest.mark.asyncio
async def test_text_exit_red_verifier_not_fake_success(tmp_path, monkeypatch):
    """跑了 verify.sh 红 + 不声明 + 一段好话 → 验证门必须拦下，不许 completed_with_answer。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, qc, _ = await _run_case(tmp_path, GOOD, "PASS", verify_green=False)
    assert res["success"] is False, \
        f"红验证器的纯文本收尾被当成功: exit={res['exit_reason']}"
    assert res["exit_reason"].startswith("verification_"), res["exit_reason"]
    # 验证门优先 → 质检 LLM 一次都不该被烧（口径一致性）
    assert qc == 0, f"红验证器场景却烧了 {qc} 次质检 LLM（应 0）"


@pytest.mark.asyncio
async def test_text_exit_green_verifier_completes_normally(tmp_path, monkeypatch):
    """负向对照：验证器绿 + 正文过验收 → 正常完成，验证门不误杀，质检只烧 1 次。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, qc, _ = await _run_case(tmp_path, GOOD, "PASS", verify_green=True)
    assert res["success"] is True, f"绿验证器好正文被误杀: exit={res['exit_reason']}"
    assert res["exit_reason"] in ("completed_with_answer", "deliverable_complete",
                                  "plan_completed"), res["exit_reason"]
    assert qc == 1, f"通过场景质检应只审 1 次，实际 {qc} 次"


# ── 2. 口径一致性：验证门 vs 质检门在同一交付物上不打架 ─────────────────

@pytest.mark.asyncio
async def test_red_verifier_verification_wins_not_quality(tmp_path, monkeypatch):
    """红验证器 + 跑题正文 + 质检也 FAIL → 归因必须是验证门（verification_*），不是质检门。

    若两门打架（先烧质检再判 verification_failed，或判成 quality_check_failed），
    就是口径不一致 —— 本例钉住：验证门抢先，质检 LLM 零调用。
    """
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, qc, _ = await _run_case(tmp_path, LONG_OFF_TOPIC,
                                  "FAIL 答非所问，与 calc 模块无关", verify_green=False)
    assert res["success"] is False
    assert res["exit_reason"].startswith("verification_"), \
        f"红验证器应归因验证门, 却判成 {res['exit_reason']}"
    assert qc == 0, f"红验证器场景却烧了 {qc} 次质检 LLM（验证门应抢先，qc==0）"


@pytest.mark.asyncio
async def test_green_verifier_still_blocks_offtopic_text(tmp_path, monkeypatch):
    """绿验证器 + 跑题正文 → 验证门放行，质检门照拦（绿验证器不给跑题正文洗白）。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    res, qc, _ = await _run_case(tmp_path, LONG_OFF_TOPIC,
                                  "FAIL 答非所问，与 calc 模块无关", verify_green=True)
    assert res["success"] is False
    assert res["exit_reason"] == "quality_check_failed", \
        f"绿验证器 + 跑题正文应归因质检门, 却判成 {res['exit_reason']}"
    assert qc >= 1, "质检门没被调用 —— 绿验证器放行后正文质量仍必须验收"


# ── 3. 子代理回传路径（is_subagent=True）：口径对齐收口（2026-11-09 用户拍板）──
#
# 原设计：`subagent_deliverable_complete` 是「文件已落地」语义的**有意留口** ——
# 子代理写文件后宣告即收尾，*质检门*（正文质量）不审它（分工，非漏放）。
#
# 审计发现的口径 tension：留口表写「经验证门把关」，实测子代理跑**红** verify.sh
# 后该出口仍 success=True（验证门没赢过这条 success-family 出口——L4277 在轮内
# 置 interrupted=True，收尾兜底 L7716 对子代理路径未生效）。
#
# 收口（用户 2026-11-09 拍板「收口，对齐主代理」）：react_core 子代理出口（L4265）
# 在正文设进 final_answer 的当下先问验证器证据门（与主代理 L7005 修法同源），
# 红验证器 → verification_* + success=False（子代理把「验证器没绿」报回主代理，
# 由主代理重派/续接；子代理侧不做 nudge 自修复循环——attempt 循环 LLM 调用不复用
# gate 的 forced_instructions，nudge 会落空）。绿验证器 → 原 success 出口不变。
# 下方两条测试钉住：红→verification_*/False（收口），绿→success=True（对照）。

@pytest.mark.asyncio
async def test_subagent_deliverable_exit_red_verifier_now_gated(tmp_path, monkeypatch):
    """收口（2026-11-09 用户拍板）：子代理写文件后跑**红** verify.sh → 不许 success。

    与主代理 L7005 修法对齐——子代理短生命周期出口在正文设进 final_answer 的当下
    先问验证器证据门；红验证器抢先 → verification_* + success=False。
    （原「文件已落地=成功」留口已收口，本测试由现状锁定翻转为收口断言。）
    """
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    cmds = [
        _tc("write_file", {"path": os.path.join(str(tmp_path), "report.md"),
                           "content": "# 报告\n\n" + GOOD[:60] + "\n"}),
        _tc("execute_shell", {"command": f"bash {_write_verify_sh(tmp_path, False)}", "mode": "local",
                              "timeout": 60}),
    ] + [GOOD] * 8
    res, qc, _ = await _run_case(tmp_path, GOOD, "PASS", verify_green=False,
                                 cmds=cmds, run_kwargs={"is_subagent": True})
    # 收口：红验证器不许 success，归因验证门（不再 subagent_deliverable_complete）
    assert res["success"] is False, \
        f"红验证器的子代理收尾被当成功: exit={res['exit_reason']}"
    assert res["exit_reason"].startswith("verification_"), res["exit_reason"]


@pytest.mark.asyncio
async def test_subagent_text_exit_green_verifier_completes(tmp_path, monkeypatch):
    """负向对照：子代理验证器绿 + 正文过验收 → 正常收尾。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    cmds = [
        _tc("write_file", {"path": os.path.join(str(tmp_path), "report.md"),
                           "content": "# 报告\n\n" + GOOD[:60] + "\n"}),
        _tc("execute_shell", {"command": f"bash {_write_verify_sh(tmp_path, True)}", "mode": "local",
                              "timeout": 60}),
    ] + [GOOD] * 8
    res, qc, _ = await _run_case(tmp_path, GOOD, "PASS", verify_green=True,
                                 cmds=cmds, run_kwargs={"is_subagent": True})
    assert res["success"] is True, f"子代理绿验证器好正文被误杀: exit={res['exit_reason']}"


# ── 3. 3 次催改用尽 → 弹窗数据端到端透传（2026-11-11）──────────────────
#
# 现场：前两轮（MAX_NUDGES=2）用完即 `interrupted=True` 判死，用户无法"继续执行"。
# 现在：3 次催改用尽 → 主代理挂「继续修/收手」弹窗数据，不立即判死。
# 本用例在**每轮之间插一次 read_file** 让 stall guard 不提前收尾（否则走的是
# 收尾兜底那条路，门内耗尽分支永远到不了），钉住门内分支的端到端行为。

@pytest.mark.asyncio
async def test_text_exit_budget_exhausted_attaches_popup(tmp_path, monkeypatch):
    """红验证器 + 3 次催改用尽 → success=False + 弹窗数据 + interrupted 不置 + qc==0。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    report = os.path.join(str(tmp_path), "report.md")
    vpath = _write_verify_sh(tmp_path, False)
    _read = _tc("read_file", {"path": report})
    cmds = [
        _tc("write_file", {"path": report, "content": "# 报告\n\n" + GOOD[:60] + "\n"}),
        _tc("execute_shell", {"command": f"bash {vpath}", "mode": "local", "timeout": 60}),
        GOOD,        # 催改 1/3
        _read,
        GOOD,        # 催改 2/3
        _read,
        GOOD,        # 催改 3/3
        _read,
        GOOD,        # 预算用尽 → 弹窗
        _read,
    ] + [GOOD] * 6
    res, qc, calls = await _run_case(tmp_path, GOOD, "PASS", verify_green=False, cmds=cmds)
    assert res["success"] is False, f"预算用尽仍判成功: exit={res['exit_reason']}"
    assert res["exit_reason"].startswith("verification_"), res["exit_reason"]
    # CLI 消费面: 弹窗数据经 metadata 透传
    assert res.get("verification_blocked") is True, "缺 verification_blocked 透传键"
    opts = res.get("clarification_options")
    assert opts and len(opts) == 2, f"必须挂「继续/收手」两项: {opts!r}"
    assert "继续" in opts[0]["label"] and "收手" in opts[1]["label"]
    assert "验证" in str(res.get("clarification_question") or "")
    # 红验证器是归因 → 质检 LLM 零调用
    assert qc == 0, f"红验证器场景却烧了 {qc} 次质检 LLM（应 0）"
    # 弹窗挂上后必须**停循环**（老实现只 break 步骤循环, 外层 while 还会跑满
    # max_iterations 轮, 每轮重复挂一次弹窗 → 白烧 LLM）。剧本 9 轮 + 1 次总结兜底。
    assert calls["llm"] <= 10, f"弹窗态没停循环: 白烧 {calls['llm']} 次 LLM"


# ── 4. 契约门 3 次催改用尽 → 弹窗端到端 (门内耗尽分支; 验证门同模式) ──────
#
# 契约门 nudge 时清空 final_answer（与验证门不同）, 每轮"重新声明完成"由
# update_goal(complete) 提供 → 门内耗尽分支必到（stall guard 早退风险消失,
# 不需要 read_file 间隔）。任务契约只要求 write_file(a.txt)：剧本里写了但
# 没跑任何验证器 → 验证门无 issue 放行, 契约门独立拦 3 次后挂弹窗。

_CONTRACT_TASK = "在 /tmp/contract_e2e/ 创建 a.txt，内容随便，创建完就收尾"

_CONTRACT_DECLARE = ("a.txt 已创建完成（12 字节），"
                     "任务契约要求的文件已全部落地，可以收尾了。")

_CONTRACT_WRITE = (
    '{"type": "function", "function": {"name": "write_file", '
    '"arguments": {"path": "/tmp/contract_e2e/a.txt", "content": "hi\\n"}}}'
)

_CONTRACT_COMPLETE = _tc("update_goal", {"action": "complete"})


@pytest.mark.asyncio
async def test_contract_gate_budget_exhausted_attaches_popup(tmp_path, monkeypatch):
    """契约未满足（必需文件没写）+ 3 次催改用尽 → 门内挂「继续补齐契约/收手」弹窗,
    success=False + verification_blocked 透传 + 循环停掉不白烧 LLM。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    # 任务要求创建的文件在工具账本里**从未** write_file → 契约永远不满足
    cmds = [
        _CONTRACT_COMPLETE,   # 声明完成 → 契约门 1/3 nudge
        _CONTRACT_COMPLETE,   # 2/3
        _CONTRACT_COMPLETE,   # 3/3
        _CONTRACT_COMPLETE,   # 预算用尽 → 挂弹窗
    ] + [_CONTRACT_DECLARE] * 6
    res, qc, calls = await _run_case(
        tmp_path, _CONTRACT_DECLARE, "PASS", verify_green=True,
        task=_CONTRACT_TASK, cmds=cmds)
    assert res["success"] is False, f"契约未满足仍判成功: exit={res['exit_reason']}"
    assert res["exit_reason"] == "completion_contract_unmet", res["exit_reason"]
    # CLI 消费面: 弹窗数据经 metadata 透传（与验证门同款键）
    assert res.get("verification_blocked") is True, "缺 verification_blocked 透传键"
    opts = res.get("clarification_options")
    assert opts and len(opts) == 2, f"契约门必须挂「继续/收手」两项: {opts!r}"
    assert "继续" in opts[0]["label"] and "收手" in opts[1]["label"]
    assert "契约" in str(res.get("clarification_question") or "")
    # 归因是契约门 → 质检 LLM 零调用（同红验证器口径: 验证门/契约门优先, 不烧 qc）
    assert qc == 0, f"契约未满足场景却烧了 {qc} 次质检 LLM（应 0）"
    # 弹窗挂上后循环必须停（主循环条件 not _verification_blocked, 2026-11-11）
    assert calls["llm"] <= 10, f"弹窗态没停循环: 白烧 {calls['llm']} 次 LLM"


# ── 5. P1-A: 契约门耗尽走早退出出口 → 收尾兜底补挂弹窗 (2026-11-12) ──────
#
# 门内耗尽分支的弹窗挂接点只在"准备收尾"轮触发；若循环因别的出口
# （轮次耗尽 / 早退出）先收掉, 收尾咽喉的契约检查独立再算一次 →
# `_finalize_contract_issue` 必须补挂同款弹窗（归因 completion_contract_unmet
# 不被 `_promote_soft_stop` 洗白）。

@pytest.mark.asyncio
async def test_contract_finalize_popup_on_early_exit(tmp_path, monkeypatch):
    """循环没走到门内耗尽（max_rounds 提前收掉, 契约仍未满足）→ 收尾兜底挂弹窗。"""
    monkeypatch.setenv("XIAOLEI_QUALITY_GATE", "1")
    # 契约要求 a.txt 但剧本从未 write → 全程契约不满足; max_rounds=4 让循环
    # 跑完 3 次 nudge 后提前收掉（走 idle_round_limit / round_limit 类早退出,
    # 不走到第 4 次的门内耗尽分支）→ 弹窗由收尾兜底挂。
    cmds = [
        _CONTRACT_COMPLETE,   # nudge 1/3
        _CONTRACT_COMPLETE,   # 2/3
        _CONTRACT_COMPLETE,   # 3/3
        _CONTRACT_COMPLETE,   # 预算用尽 —— 但本轮可能先被早退出收掉
    ] + [_CONTRACT_DECLARE] * 4
    res, qc, calls = await _run_case(
        tmp_path, _CONTRACT_DECLARE, "PASS", verify_green=True,
        task=_CONTRACT_TASK, cmds=cmds, max_rounds=4)
    assert res["success"] is False, f"契约未满足仍判成功: exit={res['exit_reason']}"
    assert res["exit_reason"] == "completion_contract_unmet", res["exit_reason"]
    # 兜底必须把弹窗数据补挂上（门内没挂也挂）
    assert res.get("verification_blocked") is True, "收尾兜底没挂弹窗"
    opts = res.get("clarification_options")
    assert opts and len(opts) == 2, f"收尾兜底必须挂「继续/收手」两项: {opts!r}"
    assert "契约" in str(res.get("clarification_question") or "")
    # 归因不许被洗白成完成类
    assert not res["exit_reason"].startswith("completed"), res["exit_reason"]
    assert qc == 0, f"契约未满足场景却烧了 {qc} 次质检 LLM（应 0）"

