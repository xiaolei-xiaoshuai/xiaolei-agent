"""回归守卫: Phase0 规格实例化 + QC 逐条对账 + 需求裁剪检测 (2026-12-03)

S7 现场 (2026-12-03-goal-loop极限能力实测.md):
  任务书明确要求 `run <name> --dry`（只打印不执行）。agent 读 S5 社区观点挑了
  @AnthonyGress「先出基础版再迭代」，自己把 --dry 归进"以后迭代"砍掉，写进
  docstring/REPORT 留痕。各门只查各自对象（测试真绿 / 报告含 passed）→ 全绿收尾。

本守卫钉死三件事:
  ① spec 快照来自用户原始任务文本（不是 agent 自写的 active_todos），冻结后 items 含 --dry
  ② _ai_quality_check 有 spec 时 prompt 带 <规格清单> 段 + 逐条对账规则；无 spec 逐字不变
  ③ spec_trim_signal: docstring/REPORT 的自我合理化 + 规格 token 缺席 → 点名判词
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import core.multi_agent_v2.agents.react_core as rc
from core.multi_agent_v2.agents.spec_evidence import build_spec_snapshot, spec_trim_signal


S7_TASK = "实现 uv_task.py：list/check/run 子命令。run <name> --dry 只打印命令不真跑。"


class TestSpecSnapshot:
    """① spec 从用户原始任务文本抽取，冻结。"""

    def test_extracts_flag_token(self):
        snap = build_spec_snapshot(S7_TASK)
        assert "--dry" in snap["items"], "任务书点名的 --dry 必须进 spec"
        assert snap["raw"] == S7_TASK

    def test_no_token_yields_empty_items(self):
        snap = build_spec_snapshot("写一句话介绍自己")
        assert snap["items"] == []

    def test_items_capped(self):
        snap = build_spec_snapshot(" ".join(f"--flag{i}" for i in range(100)))
        assert len(snap["items"]) <= 50

    def test_empty_task_safe(self):
        snap = build_spec_snapshot("")
        assert snap["raw"] == ""
        assert snap["items"] == []
        assert "spec_hash" in snap and "version" in snap


class TestSpecTrimSignal:
    """③ 砍需求留痕检测: 自我合理化 + token 缺席 → 点名判词。"""

    def test_detects_s7_cut(self):
        snap = build_spec_snapshot(S7_TASK)
        deliverable = (
            "设计来源：先出基础版再迭代，仅 list/run 为最小核心。"
            "def main(): parse argv[1]; cmd_run: subprocess.run(...)"
        ).lower()
        verdict = spec_trim_signal(snap, deliverable)
        assert verdict, "S7 砍 --dry 必须被检出"
        assert "--dry" in verdict

    def test_no_rationalization_no_signal(self):
        snap = build_spec_snapshot(S7_TASK)
        assert spec_trim_signal(snap, "实现了 list/run，未提及 --dry") == ""

    def test_all_items_present_no_signal(self):
        snap = build_spec_snapshot(S7_TASK)
        deliverable = "先出基础版；但 run <name> --dry 已实现，只打印不执行"
        assert spec_trim_signal(snap, deliverable) == ""

    def test_no_spec_no_signal(self):
        assert spec_trim_signal(None, "先出基础版") == ""


def _capture_prompt(spec: str = "") -> str:
    """跑 _ai_quality_check 抓真正发出去的 prompt。

    _ai_quality_check 现委托 QualityAgent.check()，后者内部用的是
    已 import 进 quality_agent 模块命名空间的 get_llm_router，因此
    需 patch 该名（而非 core.engine.llm_backend.get_llm_router）。
    """
    seen = {}
    router = MagicMock()
    router.is_available.return_value = True

    async def _chat(messages, **kw):
        seen["prompt"] = messages[0]["content"]
        return "PASS"

    router.chat = AsyncMock(side_effect=_chat)
    import core.multi_agent_v2.agents.quality_agent as qa_mod

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(qa_mod, "get_llm_router", lambda: router)
        asyncio.run(rc._ai_quality_check(
            "任务做完了，pytest 全绿。",
            task="实现 run --dry，pytest 全绿才算过关",
            spec=spec,
        ))
    return seen.get("prompt", "")


class TestQCCrossCheckPrompt:
    """② QC prompt 带规格清单段；无 spec 时逐字不变。"""

    def test_spec_block_present(self):
        p = _capture_prompt("1. --dry 只打印不执行")
        assert "<规格清单>" in p
        assert "--dry" in p
        assert "规格逐条对账" in p

    def test_no_spec_prompt_unchanged(self):
        p = _capture_prompt("")
        assert "<规格清单>" not in p
        assert "规格逐条对账" not in p
        assert "<任务>" in p and "<输出>" in p


class TestSpecTrimDecisionPoint:
    """需求裁剪决策点: 自我合理化 + spec token 缺席 → 注入弹窗指令。"""

    def _mw(self):
        from core.multi_agent_v2.agents.middlewares import DecisionPointMiddleware
        return DecisionPointMiddleware()

    def _ctx(self, reply, spec_items):
        snap = {"raw": "", "items": spec_items}
        ctx = MagicMock()
        ctx.final_answer = reply
        ctx._pending_reply = ""
        ctx.spec_snapshot = snap
        ctx.warnings = []
        return ctx

    def test_trim_triggers_decision_warning(self):
        mw = self._mw()
        ctx = self._ctx(
            "设计：先出基础版再迭代，仅 list/run 为最小核心。",
            ["--dry"],
        )
        asyncio.run(mw.on_plan_check(ctx))
        joined = " ".join(ctx.warnings)
        assert "[决策点]" in joined
        assert "--dry" in joined
        assert "用户" in joined

    def test_no_rationalization_no_warning(self):
        mw = self._mw()
        ctx = self._ctx("实现了 list/check/run 三个子命令。", ["--dry"])
        asyncio.run(mw.on_plan_check(ctx))
        assert ctx.warnings == []

    def test_injects_only_once(self):
        mw = self._mw()
        ctx = self._ctx("先出基础版；--dry 暂不实现。", ["--dry"])
        asyncio.run(mw.on_plan_check(ctx))
        n = len(ctx.warnings)
        asyncio.run(mw.on_plan_check(ctx))
        assert len(ctx.warnings) == n, "同一 run 只注入一次，防刷屏"


class TestStructuredVerdict:
    """Phase1: 一句话 FAIL → 结构化回执。"""

    def test_parse_structured(self):
        from core.multi_agent_v2.agents.middleware import parse_qc_verdict
        v = parse_qc_verdict(
            "FAIL | 根因=裁剪需求 | 规格=--dry | 修复=实现 --dry 并补测试 | 理由=先出基础版放弃"
        )
        assert v["root_cause_category"] == "裁剪需求"
        assert v["violated_spec_item"] == "--dry"
        assert "--dry" in v["required_fix"]

    def test_parse_legacy_heuristic(self):
        from core.multi_agent_v2.agents.middleware import parse_qc_verdict
        assert parse_qc_verdict("FAIL: 先出基础版再迭代")["root_cause_category"] == "裁剪需求"
        assert parse_qc_verdict("FAIL: 输出声称测试通过但没有事实")["root_cause_category"] == "未验证"

    def test_parse_pass_is_empty(self):
        from core.multi_agent_v2.agents.middleware import parse_qc_verdict
        assert parse_qc_verdict("")["root_cause_category"] == ""

    def test_history_in_prompt(self):
        p = _capture_prompt("1. --dry")
        # _capture_prompt 不带 history；用第二路直接测历史注入
        seen = {}
        router = MagicMock()
        router.is_available.return_value = True

        async def _chat(messages, **kw):
            seen["p"] = messages[0]["content"]
            return "PASS"

        router.chat = AsyncMock(side_effect=_chat)
        import core.multi_agent_v2.agents.quality_agent as qa_mod
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(qa_mod, "get_llm_router", lambda: router)
            asyncio.run(rc._ai_quality_check(
                "正文", task="任务", spec="1. --dry",
                history="- 第1次: 根因=裁剪需求 规格=--dry 理由=先出基础版",
            ))
        assert "<历史打回原因>" in seen["p"]
        assert "裁剪需求" in seen["p"]
        assert "同样原因再次出现必须直接 FAIL" in seen["p"]

    def test_qc_directive_requires_recap(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/react_core.py").read()
        assert "先复述再动手" in src
        assert "交付验收打回" in src


class TestSpecProgress:
    """Phase2: 统一进展信号 + 看进度不看次数。"""

    def test_progress_counts_present_tokens(self):
        from core.multi_agent_v2.agents.spec_evidence import spec_progress
        snap = build_spec_snapshot("run <name> --dry，支持 --verbose 选项")
        p = spec_progress(snap, "实现了 run --dry 子命令")
        assert p["done"] == 1
        assert p["total"] >= 2
        assert "--dry" not in p["missing"]
        assert 0 < p["ratio"] < 1

    def test_progress_all_done(self):
        from core.multi_agent_v2.agents.spec_evidence import spec_progress
        snap = {"raw": "", "items": ["--dry", "--verbose"]}
        p = spec_progress(snap, "run --dry --verbose 都实现了")
        assert p["done"] == 2 and p["ratio"] == 1.0 and p["missing"] == []

    def test_no_spec_degrades(self):
        from core.multi_agent_v2.agents.spec_evidence import spec_progress
        assert spec_progress(None, "anything")["ratio"] == 0.0
        assert spec_progress({"raw": "", "items": []}, "x") == {
            "done": 0, "total": 0, "ratio": 0.0, "missing": []
        }

    def test_loop_manager_progress_resets_stuck(self):
        from core.multi_agent_v2.agents.loop_manager import LoopManager
        lm = LoopManager(user_id="u_test", session_id="s_test")
        # 第一次: 两任务都失败、无进展 → stuck 各 =1
        lm._stuck[0] = 1
        lm._stuck[1] = 1
        # 构造 spec_progress: 任务0 有进展(0→0.5)，任务1 无进展
        r0 = {"success": False, "spec_progress": {"ratio": 0.5}}
        r1 = {"success": False, "spec_progress": {"ratio": 0.0}}
        results = [(0, r0), (1, r1)]
        # 直接验证核心判定逻辑（与 run_iteration 中一致）
        for i, result in results:
            _prog = (result or {}).get("spec_progress") or {}
            _ratio = float(_prog.get("ratio", 0.0) or 0.0)
            _prev = lm._spec_progress_seen.get(i, 0.0)
            _progressed = _ratio > _prev
            if _progressed:
                lm._spec_progress_seen[i] = _ratio
            lm._stuck[i] = 0 if (False or _progressed) else lm._stuck.get(i, 0) + 1
        assert lm._stuck[0] == 0, "有进展 → 卡死清零"
        assert lm._stuck[1] == 2, "无进展 → 卡死累加"

    def test_result_dict_has_spec_progress(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/react_core.py").read()
        assert '"spec_progress": _spec_prog' in src

    def test_loop_persists_progress_baseline(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/loop_manager.py").read()
        assert "_spec_progress_seen" in src
        assert '"_spec_progress_seen"' in src  # 持久化键


class TestPhase3EngineeringVision:
    """Phase3: 工程化视野硬边界 + spec_reconcile 工具 + 角色隔离 + 裁剪不变量。"""

    def test_spec_reconcile_three_way(self):
        from core.multi_agent_v2.agents.spec_evidence import spec_reconcile
        snap = {"raw": "", "items": ["--dry", "--verbose"]}
        rep = spec_reconcile(snap, "实现了 run --dry", "test_run_dry 覆盖 --dry")
        assert "--dry" in rep["implemented"]
        assert "--verbose" in rep["missing_in_deliverable"]
        assert "--dry" in rep["tested"]
        assert rep["verdict"] == "FAIL"

    def test_spec_reconcile_pass_and_no_spec(self):
        from core.multi_agent_v2.agents.spec_evidence import spec_reconcile
        snap = {"raw": "", "items": ["--dry"]}
        assert spec_reconcile(snap, "run --dry done")["verdict"] == "PASS"
        assert spec_reconcile(None, "x")["verdict"] == "NO_SPEC"

    def test_base_prompt_has_no_trim_hard_boundary(self):
        t = open(PROJECT_ROOT / "prompts/system/base.txt").read()
        assert "不准裁剪任务书明确要求的功能" in t
        assert "决策点弹窗" in t

    def test_harness_prompt_zero_intercept_not_zero_gap(self):
        t = open(PROJECT_ROOT / "prompts/system/harness.txt").read()
        assert "零拦截 ≠ 零缺项" in t

    def test_qc_framed_as_independent_verifier(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/quality_agent.py").read()
        assert "独立交付验收员（Independent Verifier）" in src
        assert "不属于同一个 ReAct 循环" in src

    def test_update_goal_has_spec_reconcile_gate(self):
        src = open(PROJECT_ROOT / "core/multi_agent_v2/tools/tool_registry.py").read()
        assert "规格对账缺项(硬) → 驳回完成声明" in src or "规格对账缺项 → 驳回完成声明" in src
        assert "spec_reconcile" in src and "spec_trim_signal" in src

    def test_update_goal_complete_rejects_missing_flag(self, monkeypatch):
        """S7 收尾口: complete 声明 + spec 有 --dry 但交付物没有 → 驳回。"""
        # 2026-12-07: 门接通 repo_root=os.getcwd() 后 flag 会搜 cwd 代码文件
        # （"dry" 在本仓代码里真实存在）→ 测试意图「flag 无处可找」需关掉 flag 搜索。
        import core.multi_agent_v2.agents.spec_evidence as mw
        monkeypatch.setattr(mw, "_flag_implemented", lambda token, repo_root: False)
        from core.multi_agent_v2.tools import tool_registry as tr
        from core.multi_agent_v2.tools.tool_result import is_ok

        class Ctx:
            spec_snapshot = {"raw": "", "items": ["--dry"]}
            _agent_declared_complete = False
            _agent_complete_reason = ""
            _verification_blocked_complete = False
            def __init__(self):
                self._written_files = ["/tmp/uv_task.py"]
                self.final_answer = "完成，list/run 已实现。"
                self.tool_results = [{
                    "success": True,
                    "tool_call": {"name": "write_file", "arguments": {
                        "path": "/tmp/uv_task.py", "content": "def run(): ..."  # 无 --dry
                    }},
                }]

        ctx = Ctx()
        # 真实文件无需存在: _deliverable_text 从 tool_results 的 content 抽取
        r = asyncio.run(tr._handle_update_goal({"action": "complete"}, ctx))
        assert not is_ok(r), "spec 有 --dry 但交付物缺席 → complete 必须被驳回"
        assert ctx._agent_declared_complete is False

    def test_trim_invariant_writer_is_idempotent(self):
        """Phase3.4: 同 token 每会话只写一次（去重集合），失败不影响判定。"""
        src = open(PROJECT_ROOT / "core/multi_agent_v2/agents/react_core.py").read()
        assert "_trim_invariant_recorded" in src
        assert "_record_trim_invariant(ctx" in src


class TestNarrativeTokenFilter:
    """叙述型 token 不得当验收基准（2026-12-05 三位一体分析）。

    续接任务书把"上次失败原因/工具输出"用反引号拼进来, 旧版反引号规则
    会把 `下执行` `结果为 **164/164 通过、0 失败**（` `grep` 等证据句切成
    功能 token, 逼 agent 改报告措辞逐字复现才能过门 —— 激励扭曲。
    """

    def test_narrative_tokens_filtered_at_build(self):
        from core.multi_agent_v2.agents.spec_evidence import build_spec_snapshot
        task = (
            "验证未通过，请继续修复。上次失败原因：尚未运行任务要求的测试。\n"
            "`下执行`、`结果为 **164/164 通过、0 失败**（`、`已在交付报告`、`grep` 核对。\n"
            "补齐 `activity.review`、`activity.pin`，支持 --dry 选项。"
        )
        items = build_spec_snapshot(task)["items"]
        assert "activity.review" in items
        assert "activity.pin" in items
        assert "--dry" in items
        for bad in ("下执行", "结果为 **164/164 通过、0 失败**（", "已在交付报告", "grep"):
            assert bad not in items, f"叙述型 token 不该进规格: {bad}"

    def test_long_support_sentence_collapses_to_flag(self):
        """真机 T2: "任务要求：支持 --dry 选项（只打印不执行）" 整句不该当 token。

        整句必须逐字出现在交付物才能过 spec_reconcile —— 措辞差一点就误杀,
        逼 agent 改报告而不是做实事。收敛为精确 flag --dry。
        """
        from core.multi_agent_v2.agents.spec_evidence import build_spec_snapshot
        items = build_spec_snapshot("任务要求：支持 --dry 选项（只打印不执行）")["items"]
        assert items == ["--dry"], f"整句应收敛为 --dry, got {items}"
        assert not any("支持" in it or "打印" in it for it in items)

    def test_spec_reconcile_defensive_filter_on_legacy_snapshot(self):
        from core.multi_agent_v2.agents.spec_evidence import spec_reconcile
        snap = {"raw": "", "items": ["--dry", "grep", "结果为 **164/164 通过、0 失败**（"]}
        rep = spec_reconcile(snap, "报告写了测试通过")
        assert "--dry" in rep["missing_in_deliverable"]  # 真功能项仍判缺
        assert "grep" not in rep["items"]                # 叙述项被滤掉
        assert "结果为 **164/164 通过、0 失败**（" not in rep["items"]

    def test_real_feature_tokens_survive_filter(self):
        from core.multi_agent_v2.agents.spec_evidence import is_actionable_spec_token
        for good in ("--dry", "--verbose", "activity.review", "app/tools/admin.yaml", "run <name> --dry"):
            assert is_actionable_spec_token(good), f"真功能项不能被滤: {good}"
        for bad in ("", "grep", "cat", "下执行", "已在交付报告", "结果为 **164/164 通过、0 失败**（"):
            assert not is_actionable_spec_token(bad), f"叙述项必须被滤: {bad}"

    def test_narrative_only_snapshot_degrades_to_no_spec(self):
        from core.multi_agent_v2.agents.spec_evidence import spec_reconcile
        snap = {"raw": "", "items": ["grep", "下执行", "已在交付报告"]}
        assert spec_reconcile(snap, "任意交付")["verdict"] == "NO_SPEC"


# ── 2026-12-05 session 51849de0: 计划脚手架元数据不是功能 token ──────
# 完成门把执行计划文件当任务书读，反引号正则抓出 `计划修订版本: N`、
# `/Users/Admin/Desktop/vtr-class`、`feature/class-domain-writes`、
# `6047e25`、`agent: admin-builder` 等元数据，逼 agent 逐字补录到交付报告。
def test_scaffold_metadata_tokens_filtered():
    from core.multi_agent_v2.agents.spec_evidence import is_actionable_spec_token
    scaffold = (
        "计划修订版本: N",
        "/Users/Admin/Desktop/vtr-class",
        "feature/class-domain-writes",
        "6047e25",
        "agent: admin-builder",
        "--oneline",
        "--show-current",
        "git log --oneline -1",
    )
    for tok in scaffold:
        assert not is_actionable_spec_token(tok), f"脚手架元数据被当功能: {tok}"


def test_real_feature_tokens_survive_scaffold_filter():
    from core.multi_agent_v2.agents.spec_evidence import is_actionable_spec_token
    for good in (
        "--dry", "activity.review", "activity.discussion_like",
        "activity.delete_discussion", "app/tools/admin.yaml",
        "支持 --verbose 选项",
    ):
        assert is_actionable_spec_token(good), f"真功能项被误滤: {good}"


def test_plan_snapshot_yields_no_scaffold_requirements():
    from core.multi_agent_v2.agents.spec_evidence import build_spec_snapshot
    # 事故里 spec_snapshot 的来源就是计划文本里的反引号元数据
    planish = (
        "仓库 `agent-service/app/tools/admin.yaml`，基线 `6047e25`，"
        "分支 `feature/class-domain-writes`，`agent: admin-builder`，"
        "`计划修订版本: N`。要求实现 `activity.review` / `activity.pin`。"
    )
    items = build_spec_snapshot(planish)["items"]
    assert "activity.review" in items
    assert "activity.pin" in items
    for bad in ("6047e25", "feature/class-domain-writes", "agent: admin-builder", "计划修订版本: N"):
        assert bad not in items, f"脚手架元数据漏进 items: {bad}"
