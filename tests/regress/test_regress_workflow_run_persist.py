# tests/regress/test_regress_workflow_run_persist.py
"""回归守卫: JS 编排运行快照落盘（2026-10-25, cc-haha 只读画布数据源）。

根因/理由: /orchestrate 的 ad-hoc 路径跑 run_claude_workflow → Node 桥收集的
agent_graph（nodes=agent() 调用轨迹, edges=$dag 依赖边）只活在 WorkflowResult
内存里，CLI 打完 HTML 报告就丢——UI（8001）拿不到 JS 编排的执行图, 画布只能画
Python orchestrate 的账本重建, 与「智能体写的那段 JS」不是同一个东西。

修法（core/multi_agent_v2/workflow/js_workflow.py）:
- persist_workflow_run(wr, script, user_id, session_id, bot):
  ① 全量快照 → state_dir()/workflow_runs/{bot_key}/{ts}_{safe_label}.json
     （B1 2026-10-30: 按 bot 工作区分子目录, 空 bot=小雷/）② user_id 非空补
     一行账本（tool=js_workflow, tool_args=graph=<快照路径>）。①② 均静默失败,
     绝不阻塞 workflow 主流程。
- run_claude_workflow 出口调 persist（返回值不变）, 快照 session_id/bot 从
  环境变量 XIAOLEI_SESSION_ID / XIAOLEI_SESSION_BOT 读（execute_python 子进程
  由 tool_executor 注入）。

B1 2026-10-30 迁移: 快照从 workflow_runs/{ts}_{label}.json（平铺）→
workflow_runs/{bot_key}/{ts}_{label}.json（bot 工作区）；测试路径断言同步更新。

风格: _hermetic_environment 重定向 XIAOLEI_STATE_DIR（生产 ~/.xiaolei 不碰）;
假 WorkflowResult + monkeypatch runtime.run, 不真起 node 子进程。
"""

import json
import os

import pytest

import core.memory.conversation_ledger as ledger_mod
from core.multi_agent_v2.workflow.js_workflow import (
    ClaudeCodeWorkflow,
    WorkflowResult,
    persist_workflow_run,
    run_claude_workflow,
)
from core.multi_agent_v2.workflow.models import PhaseRecord

FAKE_GRAPH = {
    "nodes": [
        {"label": "arch", "prompt": "顶层架构分析", "status": "done", "duration": 12000, "phase": "分析"},
        {"label": "fe", "prompt": "前端架构分析", "status": "done", "duration": 9000, "phase": "分析"},
        {"label": "final", "prompt": "汇总收尾", "status": "done", "duration": 4000, "phase": "收尾"},
    ],
    "edges": [
        {"from": "arch", "to": "final"},
        {"from": "fe", "to": "final"},
    ],
}


def _fake_wr() -> WorkflowResult:
    return WorkflowResult(
        success=True,
        output="done",
        label="分析 <v2>/DAG",
        elapsed=30.5,
        phases=[PhaseRecord(title="分析", detail="", agent_calls=2, elapsed=12.0)],
        agent_graph=FAKE_GRAPH,
        metadata={"agent_count": 3, "model_records": {"agnes-3.0-flash": 3}, "budget": {"total": 50000, "spent": 9000}},
    )


def test_persist_writes_snapshot(_hermetic_environment):
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    # B1 2026-10-30: bot="" → 小雷桶（workflow_runs/小雷/）
    p = persist_workflow_run(_fake_wr(), script="export const meta = {};")
    assert p and os.path.exists(p), "落盘成功必须返回 json 路径"
    d = state_dir / "workflow_runs" / "小雷"
    assert pathlib.Path(p).parent == d, "B1: 快照落 state_dir()/workflow_runs/小雷/（hermetic 即时生效）"
    payload = json.loads(open(p, encoding="utf-8").read())
    # 快照 = 完整可渲染数据源：图/脚本/阶段/预算都在
    assert payload["agent_graph"] == FAKE_GRAPH
    assert payload["script"] == "export const meta = {};"
    assert payload["success"] is True and payload["agent_count"] == 3
    assert payload["phases"][0]["title"] == "分析"
    # B1: 快照带 bot 字段（空 bot → ""）
    assert payload["bot"] == "", "B1: 空 bot 快照的 bot 字段必须是空串"
    # 文件名安全化: <>/ 与空格全变 _, 防路径穿越
    assert os.path.basename(p) == f"{payload['ts']}_分析__v2__DAG.json"


def test_persist_writes_snapshot_with_bot(_hermetic_environment):
    """B1 2026-10-30: 指定 bot 时快照落 workflow_runs/{bot}/ 子目录。"""
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    p = persist_workflow_run(_fake_wr(), script="export const meta = {};", bot="测试bot")
    assert p and os.path.exists(p), "落盘成功必须返回 json 路径"
    d = state_dir / "workflow_runs" / "测试bot"
    assert pathlib.Path(p).parent == d, "B1: 指定 bot 快照落 workflow_runs/测试bot/"
    payload = json.loads(open(p, encoding="utf-8").read())
    assert payload["bot"] == "测试bot", "B1: 快照 bot 字段必须等于传入值"


def test_persist_silent_on_failure(tmp_path, monkeypatch, _hermetic_environment):
    import core.multi_agent_v2.workflow.js_workflow as jsw
    blocker = tmp_path / "不是目录"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(jsw, "_workflow_runs_dir", lambda: blocker)
    assert persist_workflow_run(_fake_wr()) is None, "目录不可建 → 静默 None, 不抛"


def test_persist_ledger_line_only_with_user_id(tmp_path, monkeypatch, _hermetic_environment):
    import core.multi_agent_v2.workflow.js_workflow as jsw
    root = tmp_path / "history"
    monkeypatch.setattr(ledger_mod, "HISTORY_ROOT", root)

    # ① 无 user_id → 只 json, 不碰账本
    p1 = persist_workflow_run(_fake_wr(), user_id="")
    assert p1 and not (root / "default_user").exists(), "user_id 空 → 不写账本"
    # ② 有 user_id → 账本 role=tool 行 tool=js_workflow, tool_args 指快照
    p2 = persist_workflow_run(_fake_wr(), user_id="default_user", session_id="ui-sid")
    ledger_files = list((root / "default_user").glob("*.jsonl"))
    assert ledger_files, "user_id 非空 → 必须落账本"
    rows = [json.loads(l) for f in ledger_files for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
    js_rows = [r for r in rows if r.get("tool") == "js_workflow"]
    assert len(js_rows) == 1
    assert js_rows[0]["tool_success"] is True
    assert f"graph={p2}" in js_rows[0]["tool_args"]


def test_run_claude_workflow_persists_and_passes_through(monkeypatch, _hermetic_environment):
    import asyncio
    wr = _fake_wr()

    async def _fake_run(self, script, **kw):
        return wr

    monkeypatch.setattr(ClaudeCodeWorkflow, "run", _fake_run)
    out = asyncio.run(run_claude_workflow("export const meta = {};"))
    assert out is wr, "落盘是增强, 返回值语义不变"
    import pathlib
    state_dir = pathlib.Path(_hermetic_environment)
    # B1 2026-10-30: 快照落小雷桶（无 env 时 bot="" → 小雷）
    xlb_dir = state_dir / "workflow_runs" / "小雷"
    assert xlb_dir.is_dir() and any(xlb_dir.iterdir()), "B1: run_claude_workflow 出口必须触发小雷桶落盘"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
