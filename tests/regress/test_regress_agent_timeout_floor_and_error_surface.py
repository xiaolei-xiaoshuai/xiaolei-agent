"""回归守卫: P4 — workfow 脚本给的 agent timeout 必须钳到下限 + 错误原因不能被吞

背景 (2026-10-27 真机 1793103390 事故, /orchestrate 端到端):
  LLM 生成的脚本写 `agent("...", { label: "verify", isFinal: true, timeout: 30 })`,
  `_handle_ipc` 原样透传 → `_execute_agent` 30s 掐断 run_react (runs/<sid>/notes.md
  记 user_aborted) → schema 重试循环 3×30s ≈ 90s 白烧 → 节点 status=failed →
  整条编排 "无结果"。更糟的是 JS 侧错误映射取的是 `result.diagnostic`
  (超时分支只填 error, diagnostic=None) → 用户只看到 `Error: agent failed`,
  真实原因 "执行超时" 被完全吞掉, 复盘只能翻 notes.md。

守卫点:
  1. 功能守卫: 脚本给 timeout=30 → 传给 py_agent 的 opts.timeout 被钳到下限,
     且钳制打 WARNING (脚本作者可见)。
  2. 功能守卫: 正常值 (600) 不被改。
  3. env XIAOLEI_MIN_AGENT_TIMEOUT=0 → 关闭钳制 (回滚路径)。
  4. 功能守卫: agent 失败时 IPC 响应里的 error 取 result.error (优先),
     不再因 diagnostic=None 变成空 → JS 侧不会再退化成 'agent failed'。
  5. 源码守卫: 桥接脚本的 `call.error = result.error || ...` 顺序保持不变
     (error 优先), 防未来改回 diagnostic 优先。
"""
import asyncio
import json
from pathlib import Path

import pytest


class _Q:
    """最简 stdin_queue 替身。"""

    def __init__(self):
        self.items = []

    async def put(self, item):
        self.items.append(item)


class _FakeResult:
    def __init__(self, success=True, output="ok", error=None, diagnostic=None,
                 exit_reason="deliverable_complete"):
        self.success = success
        self.output = output
        self.error = error
        self.diagnostic = diagnostic
        self.exit_reason = exit_reason
        self.execution_time = 0.1
        self.agent_id = "ex_fake"
        self.metadata = {}
        self.artifacts = {}


def _run_ipc(monkeypatch, opts, result):
    """跑一次 agent IPC, 返回 (捕获的 opts, IPC 响应里的 result dict)。"""
    import core.multi_agent_v2.workflow.js_workflow as jw

    captured = {}

    async def _fake_agent(prompt, opts=None, **kw):
        captured.update(opts or {})
        return result

    monkeypatch.setattr(jw, "py_agent", _fake_agent)

    runner = jw.ClaudeCodeWorkflow()
    q = _Q()

    async def main():
        await runner._handle_ipc(
            {"id": 1, "type": "agent",
             "data": {"prompt": "do it", "opts": dict(opts)}},
            q,
        )

    asyncio.run(main())
    assert q.items, "IPC 没有回写响应"
    return captured, q.items[0]


def test_script_timeout_clamped_to_floor(monkeypatch):
    """脚本给 timeout=30 → 传给 agent 的 timeout 被钳到 300。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "300")
    captured, _ = _run_ipc(monkeypatch, {"label": "verify", "timeout": 30},
                           _FakeResult())
    assert captured["timeout"] == 300.0, (
        f"脚本 timeout=30 必须钳到下限 300, 实际 {captured['timeout']}")


def test_reasonable_timeout_untouched(monkeypatch):
    """正常 timeout (600) 不被钳制改动。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "300")
    captured, _ = _run_ipc(monkeypatch, {"label": "v", "timeout": 600},
                           _FakeResult())
    assert captured["timeout"] == 600.0


def test_clamp_disabled_via_env(monkeypatch):
    """XIAOLEI_MIN_AGENT_TIMEOUT=0 → 尊重脚本原值 (回滚路径)。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    captured, _ = _run_ipc(monkeypatch, {"label": "v", "timeout": 30},
                           _FakeResult())
    assert captured["timeout"] == 30.0


def test_ipc_error_prefers_result_error(monkeypatch):
    """超时失败 (error='执行超时', diagnostic=None) → IPC error 必须非空。"""
    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "300")
    _, resp = _run_ipc(
        monkeypatch, {"label": "verify", "timeout": 300},
        _FakeResult(success=False, output=None, error="执行超时 (300s 内未完成)",
                    diagnostic=None, exit_reason="agent_timeout"),
    )
    payload = resp.get("result") or resp
    assert payload["error"], (
        "IPC 响应 error 不能为空 (旧实现取 diagnostic=None → JS 只剩 "
        "'agent failed'), 实际 %r" % (payload.get("error"),))
    assert "超时" in payload["error"]
    assert payload["exit_reason"] == "agent_timeout"


def test_bridge_error_order_unchanged():
    """源码守卫: 桥接脚本必须 error 优先、diagnostic 兜底。"""
    src = (Path(__file__).resolve().parents[2] / "core" / "multi_agent_v2" /
           "workflow" / "js_workflow.py").read_text(encoding="utf-8")
    assert "result.error || result.diagnostic" in src, (
        "桥接脚本错误顺序被改回 diagnostic 优先 → 超时原因会被吞成 'agent failed'")


def test_parallel_overall_timeout_clamped(monkeypatch):
    """parallel() 整体墙: 脚本写 30s → 钳到下限 300 (组内单任务 600 时取 600)。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "300")
    seen = []
    real_wait_for = asyncio.wait_for

    def _spy(aw, timeout=None):
        seen.append(timeout)
        return real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(orch.asyncio, "wait_for", _spy)

    async def _fake_agent(prompt, opts=None, **kw):
        return _FakeResult(success=True)

    monkeypatch.setattr(orch, "agent", _fake_agent)

    asyncio.run(orch.parallel([{"prompt": "a", "label": "a"}], timeout=30))
    assert seen == [300.0], f"整体墙应钳到 300, 实际 {seen}"

    seen.clear()
    asyncio.run(orch.parallel(
        [{"prompt": "a", "timeout": 600}], timeout=30))
    assert seen == [600.0], f"整体墙不应小于组内单任务墙, 实际 {seen}"


def test_parallel_timeout_off_via_env(monkeypatch):
    """关闭钳制时尊重调用方原值 (回滚路径)。"""
    import core.multi_agent_v2.orchestration.orchestrator as orch

    monkeypatch.setenv("XIAOLEI_MIN_AGENT_TIMEOUT", "0")
    seen = []
    real_wait_for = asyncio.wait_for

    def _spy(aw, timeout=None):
        seen.append(timeout)
        return real_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(orch.asyncio, "wait_for", _spy)

    async def _fake_agent(prompt, opts=None, **kw):
        return _FakeResult(success=True)

    monkeypatch.setattr(orch, "agent", _fake_agent)
    asyncio.run(orch.parallel([{"prompt": "a"}], timeout=30))
    assert seen == [30], f"关闭钳制应原样透传, 实际 {seen}"
