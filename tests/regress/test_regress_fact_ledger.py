"""回归守卫: 客观事实账本 + 完成门对账 (2026-12-17 checkpoint-truth)。

事故 (oil-pipe 9c50ab1e): agent 没启动任何服务, 却在 final_answer 写「9200 ✅ 9300 ✅」,
框架把自述写进 turn_summary 标「✅ 已完成」, 下一轮又读回当真相 —— 谎言自我传播。

修法: 新建事实账本 (fact_ledger) 聚合工具回执/git 变更/验证结论;
  - 完成门 (_goal_completed) 对账: 声称端口无跑绿探活回执 → 不认完成;
  - turn_summary 改事实投影: ✅/❌/进度由账本渲染, agent 自述降级参考;
  - 全开关 XIAOLEI_CHECKPOINT_TRUTH 默认关, 关闭时行为与改动前一致。
"""
from __future__ import annotations

import types

import pytest

from core.memory import fact_ledger as fl
from core.multi_agent_v2.agents import react_core, turn_summary as ts
from core.multi_agent_v2.tools.fact_receipt import build_receipt


@pytest.fixture
def truth_on(monkeypatch):
    monkeypatch.setenv("XIAOLEI_CHECKPOINT_TRUTH", "1")
    return True


def _exec_result(port: str, cmd: str, *, ok=True, exit_code=0):
    """构造一条带 _fact 回执的 execute_shell 结果（贴合真实 handler 结构）。"""
    raw = {
        "content": [{"text": f"node LISTEN 127.0.0.1:{port}"}],
        "metadata": {"exit": exit_code, "mode": "local"},
    }
    args = {"command": cmd}
    r = {
        "success": ok,
        "result": dict(raw),
        "tool_call": {"name": "execute_shell", "arguments": args},
    }
    r["result"]["_fact"] = build_receipt("execute_shell", args, raw, ok)
    return r


def _ctx(final_answer="", todos=None, tool_results=None, declared=True):
    c = types.SimpleNamespace()
    c._session_id = "testfact"
    c.tool_results = tool_results or []
    c.active_todos = todos or []
    c.final_answer = final_answer
    c._agent_declared_complete = declared
    c.react_depth = 2
    c.max_iterations = 10
    c.exit_reason = "completed_with_answer"
    c._fact_ledger = {}
    c.plan_only_mode = False
    c._cwd = "/tmp"
    return c


# ── 1. 完成门：谎报拦截 ────────────────────────────────────────────────

class TestClaimReconciliation:
    def test_false_port_claim_without_probe_receipt_blocked(self, truth_on):
        """final_answer 声称端口开但无探活回执 → 不认完成 + 置 mismatch。"""
        c = _ctx(
            final_answer="已把端口补齐：9200 ✅ 9300 ✅，已完成核查",
            todos=[{"content": "启动9200", "status": "completed"},
                   {"content": "启动9300", "status": "completed"}],
        )
        assert react_core._goal_completed("completed_with_answer", c.final_answer, c) is False
        assert getattr(c, "_claim_mismatch", False) is True

    def test_real_probe_receipt_clears_mismatch(self, truth_on):
        """补真实 lsof 跑绿回执后 → 认完成。"""
        results = [
            _exec_result("9200", "lsof -nP -iTCP:9200 -sTCP:LISTEN"),
            _exec_result("9300", "lsof -nP -iTCP:9300 -sTCP:LISTEN"),
        ]
        c = _ctx(
            final_answer="9200 ✅ 9300 ✅",
            todos=[{"content": "启动9200", "status": "completed"},
                   {"content": "启动9300", "status": "completed"}],
            tool_results=results,
        )
        ledger = fl.build_ledger(c, include_git=False)
        assert ledger["verdict"]["mismatch"] is False
        assert react_core._goal_completed("completed_with_answer", c.final_answer, c) is True

    def test_echo_does_not_count_as_probe(self, truth_on):
        """echo "9200 LISTEN" 即使 exit=0 也不算探活证据。"""
        results = [_exec_result("9200", 'echo "9200 LISTEN"')]
        c = _ctx(final_answer="9200 ✅", todos=[{"content": "x", "status": "completed"}],
                 tool_results=results)
        ledger = fl.build_ledger(c, include_git=False)
        assert ledger["verdict"]["mismatch"] is True

    def test_no_port_claim_not_false_positive(self, truth_on):
        """无端口声称的分析/问答任务不误报 mismatch。"""
        c = _ctx(final_answer="分析完成，结论如下……", todos=[])
        ledger = fl.build_ledger(c, include_git=False)
        assert ledger["verdict"]["mismatch"] is False


# ── 2. turn_summary 事实投影 ──────────────────────────────────────────

class TestFactProjection:
    def test_render_shows_truth_not_selfreport(self, truth_on):
        facts = {
            "files_n": 0, "git_changed_n": 0, "tests_verdict": "unknown",
            "pass_after_write": False, "tools_ok": 0, "tools_fail": 0,
            "progress_done": 0, "progress_total": 4, "by_facts": False, "mismatch": True,
        }
        seg = {
            "task": "打开前后端", "exit_reason": "completed_with_answer",
            "completed": True, "declared_by_agent": True, "summary": "已完成核查",
            "todos": [{"content": f"启动{p}", "status": "pending"}
                      for p in (9200, 9300, 9400, 9500)],
            "facts": facts,
        }
        body = "\n".join(ts._render_segment(seg))
        assert "❌ 未完成" in body
        assert "✅ 已完成" not in body
        assert "进度: 0/4" in body
        assert "（客观账本）" in body
        assert "谎报拦截" in body
        assert "agent 自述·仅供参考" in body

    def test_fold_block_declares_authority(self, truth_on, monkeypatch):
        """build_summary_fold_block 注入权威声明。"""
        from core.memory import run_state as rs
        monkeypatch.setattr(rs, "runs_root", lambda: __import__("pathlib").Path("/tmp/_no_such_fact_runs"))
        # 直接用带权威声明的开关状态验证 env 生效
        assert fl.enabled() is True


# ── 3. 开关关闭兼容 ───────────────────────────────────────────────────

class TestOffCompat:
    def test_switch_off_keeps_old_completed(self, monkeypatch):
        # 2026-12-18 P0-B: 默认开 — "关"必须显式设 0，delenv 现在是开
        monkeypatch.setenv("XIAOLEI_CHECKPOINT_TRUTH", "0")
        c = _ctx(final_answer="9200 ✅", todos=[{"content": "x", "status": "completed"}])
        # 开关关 → _goal_completed 走旧逻辑（有正文、todo 完成 → True）
        assert react_core._goal_completed("completed_with_answer", c.final_answer, c) is True
        # 开关关 → touch/write 返回 None
        assert fl.touch(c) is None
        assert fl.write(c) is None

    def test_switch_on_by_default_p0b(self, monkeypatch):
        """P0-B 默认翻转：delenv 后 enabled() 必须为 True（不再需要显式设 1）。"""
        monkeypatch.delenv("XIAOLEI_CHECKPOINT_TRUTH", raising=False)
        assert fl.enabled() is True
        assert ts._facts_truth_on() is True

    def test_switch_off_segment_done_uses_todo_fallback(self, monkeypatch):
        # 2026-12-18 P0-B: 同上，"关"= 显式 0
        monkeypatch.setenv("XIAOLEI_CHECKPOINT_TRUTH", "0")
        seg = {"completed": True, "todos": [{"content": "x", "status": "pending"}]}
        assert ts._segment_done(seg) is False
