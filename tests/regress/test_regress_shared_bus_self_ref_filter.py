"""回归守卫: WorkAgent SharedBus 注入块 **自引用过滤** (2026-11-08, orca 现场根因③)

根因 (2026-11-08 09:28 现场): 会话 12a1cad6「你来跑吧」被串到 github 线。
SharedBus 的「📋 其他 Agent 已有成果」注入块(`shared_bus_queryable_hint`)把
**本 agent 自己沉淀的知识**(`analysis:<agent_id>` / `kepa:*`, source=本 agent_id 或
"unknown")也以「其他 Agent 的成果」口吻塞进 task.description, 进一步把注意力拉向
旧的 github 任务。"别人的成果"才该提示下游, 自己的不该。

修复: `shared_bus_queryable_hint(desc, bus, exclude_source="")` 新增
`exclude_source` 参数; `_execute_fast` 调用时传 `self.agent_id`。函数内部对
`_src` 为空(无来源)或 `_src == exclude_source` 的条目一律跳过。

守卫:
  A. 本 agent 自己存的 `analysis:<agent_id>`(source=agent_id) → **不**注入
     (exclude_source 命中, 不出现 📋 标记)
  B. 其他 agent 的知识(source=other) → **仍**注入 (负向对照, 不误伤正常链路)
  C. 无来源条目(source 空) → **不**注入 (无来源没有"对等直连"意义, 纯噪音)
  D. 混合: 一条 self(source=agent_id) + 一条 other → 只注入 other
  E. 直接调函数: exclude_source 命中跳过, 空/不命中保留
"""
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.base.models import Task
from core.multi_agent_v2.agents.base.work_agent import WorkAgent, shared_bus_queryable_hint
from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus

_INJECT_MARK = "📋 其他 Agent 已有成果"


@pytest.fixture
async def clean_bus():
    bus = get_shared_bus()
    await bus.clear_knowledge()
    yield bus
    await bus.clear_knowledge()


# ── E: 纯函数口径 (不依赖 WorkAgent 快路径) ────────────────────────────

async def test_hint_filters_out_self_source(clean_bus):
    """E1: 本 agent 自己存的知识(source==exclude_source)不注入; 其他 agent 的注入"""
    await clean_bus.store_knowledge(
        key="analysis:self_agent",
        data={"result": "本 agent 的分析"},
        tags={"github"},
        source="self_agent",
        summary="s",
    )
    await clean_bus.store_knowledge(
        key="analysis:other_agent",
        data={"result": "别人的分析"},
        tags={"github"},
        source="other_agent",
        summary="s",
    )
    # 本 agent 视角: 排除 self_agent → 只应出现 other_agent
    hint = await shared_bus_queryable_hint("github 仓库", clean_bus, exclude_source="self_agent")
    assert _INJECT_MARK in hint, "有其他 agent 知识时须注入"
    assert "other_agent" in hint, "别人的成果须保留"
    assert "self_agent" not in hint, "本 agent 自己的成果不得以'其他 Agent'口吻串入 (根因③)"


async def test_hint_skips_sourceless(clean_bus):
    """E2: 无来源条目(source 空)一律跳过 — 无对等直连意义, 纯噪音"""
    await clean_bus.store_knowledge(
        key="kepa:update_goal:0",
        data={"x": 1},
        tags={"github"},
        source="",          # 无来源
        summary="s",
    )
    hint = await shared_bus_queryable_hint("github 仓库", clean_bus, exclude_source="me")
    assert _INJECT_MARK not in hint, "无来源条目不得注入"


# ── A/B/C/D: 走 WorkAgent 快路径 (execute → shared_bus_queryable_hint) ──

async def test_work_agent_does_not_inject_its_own_knowledge(clean_bus, monkeypatch):
    """A: 本 agent 之前沉淀的 analysis:<self_id> 不得在自己下一任务里以'其他 Agent'口吻出现"""
    import core.multi_agent_v2.agents.unified_agent as _ua

    captured = {}

    async def _fake(desc, *a, **k):
        captured["desc"] = desc
        return {"success": True, "answer": "FAKE_SHORT", "iterations": 1}

    monkeypatch.setattr(_ua, "run_unified", _fake)

    # 本 agent 上一任务沉淀的知识 (source = 本 agent_id)
    await clean_bus.store_knowledge(
        key="analysis:wo_self",
        data={"result": "上一轮自己存的东西"},
        tags={"github"},
        source="wo_self",
        summary="s",
    )
    agent = WorkAgent(agent_id="wo_self")
    await agent.execute(Task(task_id="t", type="general", description="github 仓库 看看"))
    assert _INJECT_MARK not in captured["desc"], "本 agent 自己的知识不得注入 (自引用过滤)"


async def test_work_agent_still_injects_other_agent_knowledge(clean_bus, monkeypatch):
    """B (负向对照): 其他 agent 的知识须仍注入 — 过滤不能误伤正常链路"""
    import core.multi_agent_v2.agents.unified_agent as _ua

    captured = {}

    async def _fake(desc, *a, **k):
        captured["desc"] = desc
        return {"success": True, "answer": "FAKE_SHORT", "iterations": 1}

    monkeypatch.setattr(_ua, "run_unified", _fake)

    await clean_bus.store_knowledge(
        key="analysis:other_wo",
        data={"result": "别的 agent 存的"},
        tags={"github"},
        source="other_wo",
        summary="s",
    )
    agent = WorkAgent(agent_id="wo_me")
    await agent.execute(Task(task_id="t", type="general", description="github 仓库 看看"))
    assert _INJECT_MARK in captured["desc"], "其他 agent 的知识仍须注入 (负向对照)"
    assert "other_wo" in captured["desc"]
