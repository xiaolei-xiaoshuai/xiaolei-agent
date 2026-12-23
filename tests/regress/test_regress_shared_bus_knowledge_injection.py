"""回归守卫: WorkAgent SharedBus 前置搜索注入 / 回写 死代码复活 (2026-10-17)

根因: work_agent.py 的 _execute_fast 两处用 `re.findall` 提取关键词/标签 —
  - 前置块 (~L113): re.findall(r'[一-鿟\\w]{2,}', desc)[:5] → bus.search_knowledge
  - 回写块 (~L214): re.findall(...) → bus.store_knowledge(tags=...)
但模块顶部从未 import re → NameError 被两处 `except Exception: pass` 吞掉 →
SharedBus 工作记忆注入/沉淀**从未真正工作过** (静默死代码)。

修复: work_agent.py 模块顶部加 `import re`。

守卫断言 (monkeypatch run_unified 为记录型 fake, hermetic; get_shared_bus 单例
须 clear_knowledge 前后清理, 防串测):
  A. bus 已有知识 (tags 命中 desc 词) → run_unified 收到的 desc 含 "📋 其他 Agent 已有成果"
     + **可查询入口**（B6 语义迁移 2026-11-05: 来源 agent + 知识键 + query_peers 指针,
     不再塞 meta.summary[:200] 有损摘要 — 下游对等直连自取全量, 主 agent 不中继）
  B. 任务成功且 answer > 20 字 → bus.get_knowledge(f"analysis:{agent_id}") 非 None
  C. 回归: bus 无知识 → 不注入 (fake desc 保持原文), 不误伤正常链路
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.agents.unified_agent as _ua
from core.multi_agent_v2.agents.base.models import Task
from core.multi_agent_v2.agents.base.work_agent import WorkAgent
from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus

_INJECT_MARK = "📋 其他 Agent 已有成果"


class _RunUnifiedSentinel:
    """记录 run_unified 收到的 desc (注入块改动的是它收到的第一参数)"""

    def __init__(self):
        self.calls = []

    async def __call__(self, desc, *args, **kwargs):
        self.calls.append(desc)
        # 与真 run_unified 同形: success/answer 短 (≤20 字) → 不触发回写块
        return {"success": True, "answer": "FAKE", "iterations": 1}


@pytest.fixture
def fake_unified(monkeypatch):
    sentinel = _RunUnifiedSentinel()
    monkeypatch.setattr(_ua, "run_unified", sentinel)
    return sentinel


@pytest.fixture
async def clean_bus():
    """SharedBus 是全局单例 — 前后清知识, 防跨测试污染 (hermetic)"""
    bus = get_shared_bus()
    await bus.clear_knowledge()
    yield bus
    await bus.clear_knowledge()


async def test_bus_knowledge_injected_into_description(clean_bus, fake_unified):
    """A: 前置搜索启用 — 其他 Agent 沉淀的知识按 tag 命中 desc 词时注入"""
    await clean_bus.store_knowledge(
        key="search:百度热搜",
        data={"items": ["占位数据"]},
        tags={"百度热搜"},
        source="other_agent_1",
        summary="百度热搜TOP10已抓取并生成分析报告在桌面",
    )
    agent = WorkAgent(agent_id="bus_t1")
    # 注: search_knowledge 是 tag 集合成员精确匹配 (非子串); 描述须让 "百度热搜"
    # 成为独立 token (空格隔开) 才能被 re.findall 词切提出来命中 tag
    ar = await agent.execute(Task(task_id="t1", type="general", description="百度热搜 数据出报告"))
    assert ar.success is True
    assert len(fake_unified.calls) == 1, "任务类输入必须走 run_unified"
    injected = fake_unified.calls[0]
    assert _INJECT_MARK in injected, "bus 已有知识必须注入 desc (前置块复活)"
    # B6 语义迁移 (2026-11-05, spec T6): 旧断言「注入内容须含知识摘要」(meta.summary[:200]
    # 有损转述塞进 task.description) 已废止 — 注入改为**可查询入口**:
    # 来源 agent + 知识键 + query_peers 指针, 下游对等直连自取全量, 主 agent 不中继。
    assert "other_agent_1" in injected, "可查询入口须含来源 agent"
    assert "search:百度热搜" in injected, "可查询入口须含知识键"
    assert "query_peers" in injected, "可查询入口须含对等直连指针 (query_peers)"
    assert "百度热搜TOP10已抓取" not in injected, "B6: 不再塞有损摘要文本 (负向)"


async def test_successful_result_written_back_to_bus(clean_bus, monkeypatch):
    """B: 回写块启用 — 成功任务 (answer>20字) 沉淀 knowledge 供后续 Agent 检索"""

    async def _fake_long(desc, *args, **kwargs):
        return {
            "success": True,
            "answer": "报告完成: 百度热搜数据已保存到桌面, 共 10 条, 含热度指数",
            "iterations": 1,
        }

    monkeypatch.setattr(_ua, "run_unified", _fake_long)
    agent = WorkAgent(agent_id="bus_t2")
    ar = await agent.execute(Task(task_id="t2", type="general", description="分析百度热搜"))
    assert ar.success is True
    entry = await clean_bus.get_knowledge(f"analysis:bus_t2")
    assert entry is not None, "成功任务必须回写 bus (回写块复活)"
    assert "报告完成" in str(entry.get("result", ""))


async def test_no_knowledge_no_injection(clean_bus, fake_unified):
    """C (回归): bus 无知识 → 不注入, run_unified 收到原始 desc"""
    agent = WorkAgent(agent_id="bus_t3")
    ar = await agent.execute(Task(task_id="t3", type="general", description="搜索并整理新闻"))
    assert ar.success is True
    assert len(fake_unified.calls) == 1
    assert _INJECT_MARK not in fake_unified.calls[0], "无知识时不得注入占位标记"
    assert fake_unified.calls[0].startswith("搜索并整理新闻")
