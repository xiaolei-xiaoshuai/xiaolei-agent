# tests/regress/test_regress_dag_monitor_gate_forced_at_run.py
"""回归守卫：ClaudeCodeWorkflow.run() 是监控数据通道的**单一强开门**。

现场根因（2026-11-29 用户「为什么还是不行呢？/ 每次都是末尾成功了才显示」）：
`XIAOLEI_DAG_STATE_MACHINE` 默认关，而 Phase 1 只在
`cli/handlers/chat_handler.handle_orchestrate`（CLI /orchestrate 命令这一个入口）
强置 "1"。桌面 App / API（session_adapter 的编排路由）/ 其它直跑
run_claude_workflow 的入口全都不置位 → 门控关 → `build_and_arm` 返 None →
orchestrator 各落盘点「_sm is None」跳过 → **dag_sm.json 一份不写（连 run
目录都不建，2026-11-29 三个 run 1795911064/…66/…71 的 404 洪流即此）** →
监控页 REST 全 404 + WS 磁盘桥无盘可推 → 执行中「节点: 0 / 未连接」。

修法 = 把强开挪到所有 JS 编排必过的咽喉 `ClaudeCodeWorkflow.run()`：
存原值 → 强置 "1" → finally 精确恢复（嵌套 self.run 语义不破）。

本文件钉死：
① run 期间 gate 被强置 "1"（原值 缺省 / "0" / "true" 三种）；
② run 结束后原值精确恢复（缺省→弹出，"0"→"0"，"true"→"true"）；
③ 嵌套 run 内外都看到 "1"，最外层结束后弹出；
④ 真 node e2e：gate 原本关的入口跑最小 workflow（零 agent 调用、零 LLM），
   run() 咽喉强开后早期建机点仍把 PENDING 快照落盘 —— 监控通道数据
   不依赖任何入口自觉设 env。
"""
import asyncio
import json
import os
import shutil
import types

import pytest

from core.multi_agent_v2.workflow import js_workflow
from core.multi_agent_v2.workflow.js_workflow import ClaudeCodeWorkflow, WorkflowConfig
from core.multi_agent_v2.workflow.models import WorkflowResult

_ENV = "XIAOLEI_DAG_STATE_MACHINE"


def _make_spy(seen):
    """间谍 _run_impl：记录 run 期间的 gate 值，返回成功 stub（不启 node）。"""
    async def fake(self, script, meta_overrides=None, args=None):
        seen.append(os.environ.get(_ENV, ""))
        return WorkflowResult(success=True)
    return fake


def test_run_forces_gate_on_when_unset(monkeypatch):
    monkeypatch.delenv(_ENV, raising=False)
    seen = []
    monkeypatch.setattr(js_workflow.ClaudeCodeWorkflow, "_run_impl", _make_spy(seen))
    rt = ClaudeCodeWorkflow()
    asyncio.run(rt.run("export default async function(){}"))
    assert seen == ["1"], "run 期间 gate 必须被强置 '1'（无论入口设没设）"
    assert _ENV not in os.environ, "原值缺省 → run 结束后必须精确弹出（恢复非编排行为）"


def test_run_restores_preset_zero(monkeypatch):
    monkeypatch.setenv(_ENV, "0")
    seen = []
    monkeypatch.setattr(js_workflow.ClaudeCodeWorkflow, "_run_impl", _make_spy(seen))
    rt = ClaudeCodeWorkflow()
    asyncio.run(rt.run("export default async function(){}"))
    assert seen == ["1"], "preset '0' 也强开（编排 run 内监控通道必须活着, 与 chat_handler 口径一致）"
    assert os.environ.get(_ENV) == "0", "原值 '0' → run 结束后必须原样恢复"


def test_run_restores_preset_true(monkeypatch):
    monkeypatch.setenv(_ENV, "true")
    seen = []
    monkeypatch.setattr(js_workflow.ClaudeCodeWorkflow, "_run_impl", _make_spy(seen))
    rt = ClaudeCodeWorkflow()
    asyncio.run(rt.run("export default async function(){}"))
    assert seen == ["1"]
    assert os.environ.get(_ENV) == "true", "原值 'true' → run 结束后必须原样恢复（不丢非缺省原值）"


def test_nested_run_both_levels_see_forced_gate(monkeypatch):
    monkeypatch.delenv(_ENV, raising=False)
    seen = []

    async def outer_fake(self, script, meta_overrides=None, args=None):
        # 外层 run 内嵌套再 run 一次（JS workflow() 嵌套语义, 同一咽喉第二次 save/restore）
        seen.append(("outer", os.environ.get(_ENV, "")))
        inner = ClaudeCodeWorkflow()

        async def inner_spy(self2, script2, meta_overrides=None, args=None):
            seen.append(("inner", os.environ.get(_ENV, ""), True))
            return WorkflowResult(success=True)

        inner._run_impl = types.MethodType(inner_spy, inner)  # 实例属性不自动绑 self, 显式 MethodType
        inner_wr = await inner.run(script)  # 内层 run(): was="1"(外层已强置) → 恢复回 "1"
        seen.append(("after_inner", os.environ.get(_ENV, ""), inner_wr.success))
        return WorkflowResult(success=True)

    monkeypatch.setattr(js_workflow.ClaudeCodeWorkflow, "_run_impl", outer_fake)
    rt = ClaudeCodeWorkflow()
    asyncio.run(rt.run("export default async function(){}"))
    assert seen[0] == ("outer", "1"), "外层 run 期间 gate 必为 '1'"
    assert seen[1][0] == "inner" and seen[1][1] == "1", "嵌套 run 内外都看到强置的 '1'"
    assert seen[2] == ("after_inner", "1", True), "内层 run 结束后恢复回外层强置的 '1'（非弹出）"
    assert _ENV not in os.environ, "最外层结束后 finally 必须把 gate 弹回缺省"


@pytest.mark.skipif(shutil.which("node") is None, reason="e2e 需 node 运行时")
def test_e2e_gate_off_entry_still_writes_pending_snapshot(monkeypatch, tmp_path):
    """gate 原本关 + 快照目录指 tmp 的入口 → run() 咽喉强开后早期 PENDING 快照仍落盘。

    静态提取可见的 label 放在**永不被调用**的函数里 → 建机点能预声明节点,
    但 node 运行时零 IPC、零 LLM, 脚本秒完成。
    """
    from core.multi_agent_v2.orchestration import exec_context

    monkeypatch.setenv("XIAOLEI_DAG_SNAPSHOTS_DIR", str(tmp_path))
    monkeypatch.delenv(_ENV, raising=False)
    # 双保险: B7 auto-open 路径（本脚本无 agent() IPC 不会走到）不许碰 8001 服务
    monkeypatch.setattr(
        exec_context, "ensure_dag_monitor_service",
        lambda *a, **k: True, raising=False,
    )

    script = (
        'export const meta = { name: "gate-e2e", description: "gate forced-on e2e" };\n'
        "export default async function run() {\n"
        "  function never_called() {\n"
        '    return agent("will never run", { label: "节点甲" });\n'
        "  }\n"
        "  return { ok: true };\n"
        "}\n"
    )
    rt = ClaudeCodeWorkflow(WorkflowConfig(timeout=120, resume_cache=False))
    wr = asyncio.run(rt.run(script))
    assert wr.success, f"最小 node e2e 应成功（无 agent 调用, 零 LLM）: {wr.error}"
    assert _ENV not in os.environ, "run 结束后 gate 必须精确恢复（原值缺省→弹出）"

    snaps = list(tmp_path.glob("*/dag_sm.json"))
    assert len(snaps) == 1, (
        f"gate 原本关的入口也必须写出早期 PENDING 快照（监控数据通道的咽喉保证）, 实得: {snaps}"
    )
    data = json.loads(snaps[0].read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert "节点甲" in data["states"], "静态提取的 label 必须预声明进 PENDING 快照 states"
    assert data["transition_count"] == 0, "早期建机点尚无节点事件, tc 必为 0"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
