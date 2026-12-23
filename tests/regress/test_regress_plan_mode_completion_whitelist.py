"""回归守卫: 规划模式完成门白名单 (2026-11-27 用户拍板)

用户原话: "规划模式就是写计划，然后写todo，然后其他就没了。不必要说什么必须的
这种文件……给规划模式直接开白名单，规划模式直接不触发那个契约物检查就行了。
只检查它有没有写入计划，然后有没有执行就行了。"

语义 (本文件固化):
  ① 规划模式 (ctx.plan_only_mode=True) 不触发契约物检查 (evaluate_completion_contract)、
     验证器证据门 (verify_claim.verification_issue)、数据 grounding 门
     (_data_reference_gate)、stale todos 门 —— 这些门全部对规划模式 early-return /
     委托给 plan_mode_completion_gate。
  ② plan_mode_completion_gate 只查两件事:
       ① 写入计划 = ctx.tool_results 里有成功的 write_file 且目标落在 plans 目录
          (严格模式 = final_answer 非空, 因零工具无 write_file 通道);
       ② 建 todo = 有成功的 write_todos 且 todos 非空。
  ③ 计划缺失 → 有界催改 ≤2 次 (注入 forced_instructions, 清 final_answer),
     第 3 次起放行并打 _plan_mode_incomplete 标记 (非完成类归因, 可 -c 续接)。
  ④ 计划已写但 todo 缺失 → 只软提醒 1 次, 放行打 _plan_mode_todos_missing 标记,
     不判死不改归因 (用户「非必要必须」口径)。
  ⑤ plan_not_written 进 _FAILURE_EXIT_REASONS (success=False 且非完成类, -c 可续接)。
  ⑥ 接线源码守卫: 各门 plan_only early-return + 收尾咽喉契约块 plan-only 分支。

来源: 用户 2026-11-27 指令 + C7b 提示词「必须建清单」软化 (改「建议建清单」)。
"""
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import plan_mode_gate as pmg
from core.multi_agent_v2.agents.plan_mode_gate import (
    plan_mode_completion_gate,
    plan_mode_plan_written,
    plan_mode_todos_created,
)


def _src(rel):
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _ctx(plan=True, sid="ws1", tool_results=None, **kw) -> SimpleNamespace:
    ns = SimpleNamespace(
        plan_only_mode=plan,
        session_id=sid,
        tool_results=tool_results if tool_results is not None else [],
        forced_instructions=None,
        final_answer=None,
        _agent_declared_complete=False,
    )
    for k, v in kw.items():
        setattr(ns, k, v)
    return ns


def _tr(name, path=None, todos=None, success=True):
    args = {}
    if path is not None:
        args["path"] = path
    if todos is not None:
        args["todos"] = todos
    return {"tool_call": {"name": name, "arguments": args}, "success": success}


# ──────────────────────────────────────────────────────────────────────────
# 完成门纯函数: plan_mode_plan_written / plan_mode_todos_created
# ──────────────────────────────────────────────────────────────────────────

class TestDetection:
    def test_plan_written_by_write_file_in_plan_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        base = pmg.plan_dir()
        ctx = _ctx(tool_results=[_tr("write_file", path=os.path.join(base, "ws1.md"))])
        assert plan_mode_plan_written(ctx) is True

    def test_plan_not_written_when_write_file_outside_plan_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        ctx = _ctx(tool_results=[_tr("write_file", path="/tmp/evil.py")])
        assert plan_mode_plan_written(ctx) is False

    def test_plan_not_written_when_write_failed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        base = pmg.plan_dir()
        ctx = _ctx(tool_results=[_tr("write_file", path=os.path.join(base, "x.md"), success=False)])
        assert plan_mode_plan_written(ctx) is False

    def test_plan_written_explicit_plan_file_path(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        ctx = _ctx(tool_results=[_tr("write_file", path=pmg.plan_file_path("ws1"))])
        assert plan_mode_plan_written(ctx) is True

    def test_strict_mode_plan_written_via_final_answer(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XIAOLEI_PLAN_STRICT", "1")
        ctx = _ctx(final_answer="我的计划文本")
        assert plan_mode_plan_written(ctx) is True

    def test_strict_mode_plan_not_written_when_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XIAOLEI_PLAN_STRICT", "1")
        ctx = _ctx(final_answer="")
        assert plan_mode_plan_written(ctx) is False

    def test_todos_created_by_nonempty_write_todos(self):
        ctx = _ctx(tool_results=[_tr("write_todos", todos=[{"content": "step1", "status": "pending"}])])
        assert plan_mode_todos_created(ctx) is True

    def test_todos_not_created_when_empty(self):
        ctx = _ctx(tool_results=[_tr("write_todos", todos=[])])
        assert plan_mode_todos_created(ctx) is False

    def test_todos_not_created_when_write_failed(self):
        ctx = _ctx(tool_results=[_tr("write_todos", todos=[{"content": "s"}], success=False)])
        assert plan_mode_todos_created(ctx) is False

    def test_todos_not_created_when_no_write_todos(self):
        ctx = _ctx(tool_results=[_tr("read_file", path="x.py")])
        assert plan_mode_todos_created(ctx) is False


# ──────────────────────────────────────────────────────────────────────────
# 完成门有界催改: plan_mode_completion_gate
# ──────────────────────────────────────────────────────────────────────────

class TestCompletionGate:
    def test_mid_round_no_disturb(self):
        # 无 final_answer 且未声明完成 → 中间轮放行
        ctx = _ctx(tool_results=[])
        assert plan_mode_completion_gate(ctx) == (False, "")

    def test_plan_missing_nudges_first_time(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        ctx = _ctx(final_answer="收尾了", tool_results=[])
        blocked, reason = plan_mode_completion_gate(ctx)
        assert blocked is True and reason == "plan_not_written"
        assert "write_file" in ctx.forced_instructions
        assert "write_todos" in ctx.forced_instructions
        assert ctx.final_answer == ""          # 清空, 不许收定稿
        assert ctx._agent_declared_complete is False

    def test_plan_missing_nudges_bounded_then_pass(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        ctx = _ctx(final_answer="x", tool_results=[])
        # 第 1、2 次拦 (每拦一次都清 final_answer; 模型重新声明 complete 再进门)
        for _ in range(2):
            assert ctx.final_answer or ctx._agent_declared_complete
            blocked, _ = plan_mode_completion_gate(ctx)
            assert blocked is True
            # 模型在循环里重新声明完成 (清空后重新填)
            ctx.final_answer = "重新声明完成"
        # 第 3 次放行 + 标记
        blocked, reason = plan_mode_completion_gate(ctx)
        assert blocked is False
        assert getattr(ctx, "_plan_mode_incomplete", False) is True

    def test_plan_written_but_todos_missing_soft_nudge_once(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        base = pmg.plan_dir()
        ctx = _ctx(final_answer="x",
                   tool_results=[_tr("write_file", path=os.path.join(base, "ws1.md"))])
        # 计划已写, 无 todo → 软提醒 1 次 (拦, 清 final_answer)
        blocked, reason = plan_mode_completion_gate(ctx)
        assert blocked is True and reason == "plan_todos_missing"
        assert getattr(ctx, "_plan_mode_todos_nudged", False) is True
        # 模型重新声明完成且仍无 todo → 放行 + 标记 (不判死, 口径从宽)
        ctx.final_answer = "再声明"
        blocked2, _ = plan_mode_completion_gate(ctx)
        assert blocked2 is False
        assert getattr(ctx, "_plan_mode_todos_missing", False) is True

    def test_plan_and_todos_written_passes_clean(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        base = pmg.plan_dir()
        ctx = _ctx(final_answer="x",
                   tool_results=[
                       _tr("write_file", path=os.path.join(base, "ws1.md")),
                       _tr("write_todos", todos=[{"content": "a", "status": "pending"}]),
                   ])
        assert plan_mode_completion_gate(ctx) == (False, "")
        assert not getattr(ctx, "_plan_mode_incomplete", False)
        assert not getattr(ctx, "_plan_mode_todos_missing", False)


# ──────────────────────────────────────────────────────────────────────────
# react_core 各门对 plan_only_mode 的白名单 (源码接线守卫)
# ──────────────────────────────────────────────────────────────────────────

class TestReactCoreWiring:
    def test_data_reference_gate_early_return(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        # _data_reference_gate 内对 plan_only_mode 放行
        assert 'if getattr(ctx, "plan_only_mode", False):\n' in s
        m = s.index("def _data_reference_gate")
        seg = s[m:m + 800]
        assert "plan_only_mode" in seg, "数据 grounding 门漏接规划模式白名单"

    def test_verification_gate_delegates_to_plan_gate(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        m = s.index("def _verification_evidence_gate")
        seg = s[m:m + 1200]
        assert "plan_mode_completion_gate" in seg, "验证门未委托给规划完成门"
        assert "plan_only_mode" in seg

    def test_completion_contract_gate_early_return(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        m = s.index("def _completion_contract_gate")
        seg = s[m:m + 600]
        assert 'getattr(ctx, "plan_only_mode", False)' in seg, "契约门漏接规划模式白名单"

    def test_stale_todos_gate_skipped_in_plan_mode(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        m = s.index("def _stale_todos_gate")
        seg = s[m:m + 1500]
        assert 'getattr(ctx, "plan_only_mode", False)' in seg, "stale todos 门漏接规划模式"

    def test_finalize_verification_skipped_in_plan_mode(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        m = s.index("def _finalize_verification_issue")
        seg = s[m:m + 900]
        assert 'getattr(ctx, "plan_only_mode", False)' in seg

    def test_finalize_contract_skipped_in_plan_mode(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        m = s.index("def _finalize_contract_issue")
        seg = s[m:m + 900]
        assert 'getattr(ctx, "plan_only_mode", False)' in seg

    def test_wrapping_throat_plan_only_branch(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        # 收尾咽喉是第二个 `if not ctx._is_subagent:` (第一个是循环内 production gate)。
        idx = s.index("if not ctx._is_subagent:")
        idx2 = s.index("if not ctx._is_subagent:", idx + 1)
        seg = s[idx2:idx2 + 2500]
        # 收尾咽喉: plan-only 分支走 plan_mode 判定, 且契约块被 plan-only 跳过
        assert "plan_not_written" in seg, "收尾咽喉缺规划模式 plan_not_written 归因"
        assert 'if not getattr(ctx, "plan_only_mode", False):' in seg, "契约块未被 plan-only 跳过"
        assert "plan_mode_plan_written" in seg

    def test_plan_not_written_in_failure_set(self):
        s = _src("core/multi_agent_v2/agents/react_core.py")
        assert '"plan_not_written"' in s, "plan_not_written 未进失败类归因集合"
        m = s.index("_FAILURE_EXIT_REASONS = frozenset")
        seg = s[m:m + 1500]
        assert '"plan_not_written"' in seg


# ──────────────────────────────────────────────────────────────────────────
# 提示词软化: plan_only.txt 不再「必须建清单」
# ──────────────────────────────────────────────────────────────────────────

class TestPromptSoften:
    def test_plan_only_prompt_no_must(self):
        text = _src("prompts/system/plan_only.txt")
        assert "必须建清单" not in text, "C7b 的「必须建清单」过强措辞回来了"
        assert "这不是可选步骤" not in text
        assert "建议建清单" in text, "todo 口径应从宽 (建议, 非强制)"
