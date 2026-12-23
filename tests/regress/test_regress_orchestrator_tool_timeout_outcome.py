"""P2 (2026-11-15): 编排结局分级消费 `timed_out`（工具预算到点）。

背景链路:
  ① P0 让 `execute_shell` / `execute_python` 超时返回**部分输出** + exit 124 +
     `metadata.timed_out=True`（不再是「❌ 执行超时 → 判任务失败」）;
  ② 但编排层只看 `exit_reason`, 看不到这个事实 → 节点落成泛泛的 error/no_progress,
     重派指令是「把交付物写完」, 模型于是换写法重做, 撞同一堵墙;
  ③ P2 补上结局分级: 节点被 timeout 砍过 → `exit_reason="tool_timeout"`
     （∈ 契约白名单）→ 定向重派一次, 指令是「加大 timeout 重发同一条命令」。

守卫点:
  ① `timeout_policy.is_timeout_result` 判据（metadata 位 / 文本兜底 / 负向对照）;
  ② react_core 记账 + 出口证据 (`tool_timeouts`);
  ③ orchestrator `_tool_timeout_gate`（翻判 / 不误翻 success / 不覆盖更精确死因 / 可回滚）;
  ④ 重派指令与三分诊断真的带上「加大 timeout」而不是「写完交付物」。
"""

import pytest

from core.multi_agent_v2.tools.timeout_policy import is_timeout_result, timeout_mark
from core.multi_agent_v2.orchestration import orchestrator as orch
from core.multi_agent_v2.orchestration.orchestrator import AgentResult
from core.multi_agent_v2.agents.subagent import spawn as orch_spawn_mod


# ── ① 判据 ──────────────────────────────────────────────────────────────


class TestIsTimeoutResult:
    def test_metadata_mark_detected(self):
        assert is_timeout_result({
            "result": {"content": [{"text": "anything"}]},
            "metadata": {"exit": 124, "timed_out": True},
        })

    def test_nested_metadata_detected(self):
        assert is_timeout_result({"result": {"metadata": {"timed_out": True}}})

    def test_text_fallback_detected(self):
        """老路径/被裁剪过的文本仍带「预算到点」字样 — 也要认。"""
        assert is_timeout_result(
            {"result": {"content": [{"text": "[本地] ⏱️ 执行超时（3s 预算到点，进程树已终止）"}]}}
        )

    def test_normal_result_not_detected(self):
        assert not is_timeout_result({
            "result": {"content": [{"text": "hello world"}]},
            "metadata": {"exit": 0},
        })

    def test_write_file_summary_with_budget_phrase_not_detected(self):
        """真机误判（2026-11-15）: write_file 返回里带「写入内容摘要」，
        文件正文正好写了「预算到点」→ 旧文本兜底把 write_file 也记成超时。"""
        _res = {
            "result": {"content": [{
                "text": "✅ 已写入文件: /tmp/a.md (500 字符)\n"
                        "开头摘要：……工具返回 [本地] ⏱️ 执行超时（1s 预算到点……"
            }]},
        }
        assert not is_timeout_result(_res, tool="write_file")
        # 同一段文本在 execute_shell 上仍必须判出（开头标记）
        assert is_timeout_result(_res, tool="execute_shell")

    def test_text_fallback_only_at_leading_part(self):
        _res = {"result": {"content": [{
            "text": "x" * 400 + "预算到点"
        }]}}
        assert not is_timeout_result(_res, tool="execute_shell")

    def test_garbage_never_raises(self):
        for bad in (None, 3, object(), {"result": None}, {"metadata": "x"}):
            assert is_timeout_result(bad) in (True, False)

    def test_timeout_mark_shape(self):
        m = timeout_mark(3, "sleep 30")
        assert m == {"timed_out": True, "exit": 124, "timeout_s": 3,
                     "command": "sleep 30"}


# ── ② react_core 记账 + 出口证据 ────────────────────────────────────────


class TestReactCoreAccounting:
    def test_collect_output_evidence_exposes_tool_timeouts(self):
        import core.multi_agent_v2.agents.react_core as rc

        class _Ctx:
            tool_results = []
            _tool_timeouts = [
                {"tool": "execute_shell", "command": "sleep 30", "timeout_s": 3},
            ]

        ev = rc._collect_output_evidence(_Ctx())
        assert ev["tool_timeouts"] == [
            {"tool": "execute_shell", "command": "sleep 30", "timeout_s": 3},
        ]

    def test_no_timeouts_key_when_clean(self):
        import core.multi_agent_v2.agents.react_core as rc

        class _Ctx:
            tool_results = []
            _tool_timeouts = None

        ev = rc._collect_output_evidence(_Ctx())
        assert "tool_timeouts" not in ev

    def test_collect_output_evidence_preserves_bg_facts(self):
        """2026-12-20 P0: 转后台事实位（auto_backgrounded/background_task/spill）
        必须原样透传出口 —— 编排/子代理靠它判「该 wait_shell 拉、别重发」。"""
        import core.multi_agent_v2.agents.react_core as rc

        class _Ctx:
            tool_results = []
            _tool_timeouts = [
                {"tool": "execute_shell", "command": "npx skills find", "timeout_s": 1,
                 "auto_backgrounded": True, "background_task": "shbg_1_0001",
                 "spill": "/tmp/x.log"},
            ]

        ev = rc._collect_output_evidence(_Ctx())
        assert ev["tool_timeouts"][0]["auto_backgrounded"] is True
        assert ev["tool_timeouts"][0]["background_task"] == "shbg_1_0001"
        assert ev["tool_timeouts"][0]["spill"] == "/tmp/x.log"


# ── ③ 结局分级门 ────────────────────────────────────────────────────────


def _ar(**kw):
    base = dict(success=False, output="", error="", diagnostic="",
                exit_reason="", execution_time=1.0, label="node_x",
                agent_id="a1", metadata={})
    base.update(kw)
    return AgentResult(**base)


_TOUTS = [{"tool": "execute_shell", "command": "sleep 30", "timeout_s": 3}]

# 2026-12-20 P0: 已自动转后台的超时（进程没死、还在跑、输出写 spill）→ 重派该 wait_shell 拉, 别重发。
_TOUTS_BG = [
    {"tool": "execute_shell", "command": "npx skills find", "timeout_s": 1,
     "auto_backgrounded": True, "background_task": "shbg_1_0001",
     "spill": "/tmp/x/shbg_1_0001.log"},
]


class TestToolTimeoutGate:
    def test_flips_generic_failure_to_tool_timeout(self):
        ar = orch._tool_timeout_gate(
            _ar(exit_reason="no_progress", metadata={"tool_timeouts": _TOUTS})
        )
        assert ar.exit_reason == "tool_timeout"
        assert "预算到点" in ar.diagnostic
        assert "sleep 30" in ar.diagnostic

    def test_does_not_touch_success(self):
        ar = orch._tool_timeout_gate(
            _ar(success=True, exit_reason="completed_with_answer",
                metadata={"tool_timeouts": _TOUTS})
        )
        assert ar.exit_reason == "completed_with_answer"
        assert ar.success is True

    def test_does_not_override_precise_reason(self):
        """验证类死因有更精确的重派指令, 不能被降级成 tool_timeout。"""
        ar = orch._tool_timeout_gate(
            _ar(exit_reason="verification_failed", metadata={"tool_timeouts": _TOUTS})
        )
        assert ar.exit_reason == "verification_failed"

    def test_no_evidence_noop(self):
        ar = orch._tool_timeout_gate(_ar(exit_reason="no_progress", metadata={}))
        assert ar.exit_reason == "no_progress"

    def test_env_rollback(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_AGENT_TOOL_TIMEOUT_GATE", "0")
        ar = orch._tool_timeout_gate(
            _ar(exit_reason="no_progress", metadata={"tool_timeouts": _TOUTS})
        )
        assert ar.exit_reason == "no_progress"

    def test_never_raises_on_garbage(self):
        for bad in (None, _ar(), _ar(metadata="x"), _ar(metadata={"tool_timeouts": 1})):
            orch._tool_timeout_gate(bad)  # 不抛即通过

    def test_reason_is_in_contract_whitelist(self):
        assert "tool_timeout" in orch._CONTRACT_FAILOVER_REASONS

    def test_bg_timeout_flagged_in_diagnostic(self):
        """2026-12-20 P0: 已自动转后台的超时 → diagnostic 明说（重派改 wait_shell 拉）。"""
        ar = orch._tool_timeout_gate(
            _ar(exit_reason="no_progress", metadata={"tool_timeouts": _TOUTS_BG}))
        assert ar.exit_reason == "tool_timeout"
        assert "已自动转后台" in ar.diagnostic
        assert "wait_shell" in ar.diagnostic

    def test_plain_timeout_diagnostic_no_bg_note(self):
        """普通超时（进程已被杀）→ 不许谎报「自动转后台」。"""
        ar = orch._tool_timeout_gate(
            _ar(exit_reason="no_progress", metadata={"tool_timeouts": _TOUTS}))
        assert ar.exit_reason == "tool_timeout"
        assert "自动转后台" not in ar.diagnostic


# ── ④ 重派指令 / 三分诊断 ──────────────────────────────────────────────


class TestRetryDirectiveAndDiagnosis:
    def test_directive_says_increase_timeout_not_rewrite(self):
        ar = _ar(exit_reason="tool_timeout", metadata={"tool_timeouts": _TOUTS})
        prompt = orch._with_retry_directive("原始任务", ar)
        assert "timeout" in prompt
        assert "加大" in prompt
        assert "不要换个写法" in prompt or "不要换写法" in prompt

    def test_bg_directive_says_wait_shell_not_resend(self):
        """2026-12-20 P0: 转后台的命令 → 重派指令附 task_id, 明令 wait_shell 拉、别重发。"""
        ar = _ar(exit_reason="tool_timeout", metadata={"tool_timeouts": _TOUTS_BG})
        prompt = orch._with_retry_directive("原始任务", ar)
        assert "已自动转后台的命令" in prompt
        assert "wait_shell" in prompt
        assert "shbg_1_0001" in prompt
        assert ("别重发" in prompt) or ("不要重发" in prompt)

    def test_plain_directive_has_no_bg_block(self):
        """普通超时（无 bg）→ 重派指令不带「已自动转后台」块，只给加大 timeout。"""
        ar = _ar(exit_reason="tool_timeout", metadata={"tool_timeouts": _TOUTS})
        prompt = orch._with_retry_directive("原始任务", ar)
        assert "已自动转后台的命令" not in prompt
        assert "加大" in prompt

    def test_three_way_diagnosis_calls_out_tool_timeout(self):
        ar = _ar(exit_reason="tool_timeout", diagnostic="tool_timeout: 1 次工具预算到点")
        text = orch._three_way_diagnosis(ar)
        assert "静默" in text
        assert "timeout" in text

    def test_partial_render_exposes_tool_timeouts(self):
        """主代理只看 XML 也能知道「该加大 timeout」—— 渲染层不许丢这个钥匙。"""
        import inspect
        src = inspect.getsource(orch_spawn_mod)
        assert "tool_timeouts={len(_touts)}次预算到点" in src
        assert "重发时加大 timeout" in src

    def test_partial_render_is_bg_aware(self):
        """2026-12-20 P0: <partial> 对已转后台的 tool_timeouts 要说「别重发、用 wait_shell 拉」。"""
        import inspect
        src = inspect.getsource(orch_spawn_mod)
        assert "已自动转后台, 进程还在跑, 别重发、用 wait_shell 拉" in src
