"""回归: orchestrate 结果截断上限 (2000→6000) + 子代理会话终态落盘。

根因 (2026-09-20 审计): orchestrate_subagents 返回给父代理的 output 上限 2000 字,
报告类产出半截 → 父代理判定"没有实际内容"弃用, 被迫 shell 重做全部探查。
另外同步路径完成后不回写会话文件, subagent_sessions/* 永远停在 pending。
"""
import json
from pathlib import Path

import pytest

from core.multi_agent_v2.agents.subagent import spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.types import get_session_manager


@pytest.mark.asyncio
async def test_orchestrate_output_cap_6000(monkeypatch):
    async def _fake_spawn(**kwargs):
        return {"success": True, "output": "X" * 8000, "error": "", "session_id": "fake",
                "elapsed": 1.0, "artifacts_dir": "", "tool_results": []}
    monkeypatch.setattr(spawn_mod, "spawn_subagent", _fake_spawn)
    res = await spawn_mod.orchestrate_subagents([{"id": "a", "prompt": "p"}])
    assert res["success"] is True
    out = res["results"][0]["output"]
    assert len(out) == 6000, f"上限应为 6000, 实际 {len(out)}"


@pytest.mark.asyncio
async def test_sync_spawn_persists_final_state(tmp_path, monkeypatch):
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    # 每个测试独立会话管理器 (单例缓存了旧 storage_dir)
    import core.multi_agent_v2.agents.subagent.types as types_mod
    monkeypatch.setattr(types_mod, "_session_manager", None)
    get_session_manager()

    import core.multi_agent_v2.agents.react_core as react_core

    async def _fake_run_react(**kwargs):
        return {"success": True, "answer": "done", "tool_results": [], "final_answer": "done"}
    monkeypatch.setattr(react_core, "run_react", _fake_run_react)

    res = await spawn_mod.spawn_subagent(task_description="测试任务", parent_id="p1")
    assert res["success"] is True
    sess = get_session_manager().get(res["session_id"])
    assert sess.state == "completed"
    # 磁盘上必须回写终态 (不是 create() 时的 pending)
    f = Path(types_mod.get_session_manager()._get_storage_dir()) / f"{res['session_id']}.json"
    on_disk = json.loads(f.read_text(encoding="utf-8"))
    assert on_disk["state"] == "completed"
