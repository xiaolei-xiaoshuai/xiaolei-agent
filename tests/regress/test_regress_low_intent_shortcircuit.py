"""回归守卫: 低意图输入门槛 (2026-10-17 缺陷3, "你好"日志答非所问)

根因 (2026-10-17 "你好" 终端日志): 用户发 "你好" 被拉进完整 ReAct —
SharedBus 前置 + 10 轮工具循环 + 工作主题记忆注入 (agent_notes 被采集主题饱和)
→ agent 拿 "你好" 去 ls/read_file 探仓库, 答非所问。

修复: WorkAgent._execute_fast 入口 (bus/guidance 注入之前) 做纯问候/确认整串
严格匹配 → 确定性 ACK 直接返回, 整条工具链路零成本。fail-open: 任何任务字样
不进门槛。"继续/resume" 类刻意不进门槛 (goal 续接触发语, 必须走 ReAct)。

守卫断言:
  A. 分类器: 问候/确认 → True; 任务/续接/空串 → False
  B. WorkAgent.execute("你好") → success + 问候 ACK + low_intent_ack 标记, 且 run_unified 未被调用
  C. 任务类输入不进门槛 → run_unified 被正常调用
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import core.multi_agent_v2.agents.unified_agent as _ua
from core.multi_agent_v2.agents.low_intent import is_low_intent_input, low_intent_reply
from core.multi_agent_v2.agents.base.work_agent import WorkAgent
from core.multi_agent_v2.agents.base.models import Task


# ════════════════════════════════════════════════════════════════
# A. 分类器
# ════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("text", [
    "你好", "你好！", "您好", "hi", "HI", "hello", "hey", "在吗", "在么",
    "好的", "好", "嗯", "嗯嗯", "ok", "OK", "收到", "明白", "谢谢", "辛苦了",
])
def test_greeting_ack_is_low_intent(text):
    assert is_low_intent_input(text), f"{text!r} 必须命中低意图门槛"


@pytest.mark.parametrize("text", [
    "帮我搜索百度热搜", "继续", "继续上次任务", "写个html报告",
    "你好，帮我查一下热搜", "搜索百度热搜并在桌面生成分析报告", "", "  ",
    "hello 帮我写个脚本", "继续接着做", "read_file core/x.py",
])
def test_task_and_resume_input_not_low_intent(text):
    assert not is_low_intent_input(text), f"{text!r} 不得进低意图门槛"


def test_thanks_reply_distinct():
    assert "不客气" in low_intent_reply("谢谢")
    assert "不客气" not in low_intent_reply("你好")


# ════════════════════════════════════════════════════════════════
# B/C. WorkAgent 入口短路
# ════════════════════════════════════════════════════════════════

class _RunUnifiedSentinel:
    """记录 run_unified 是否被调用 (门槛命中时必须是 0 次)"""

    def __init__(self):
        self.calls = []

    async def __call__(self, desc, *args, **kwargs):
        self.calls.append(desc)
        # 保持与真 run_unified 同形: 返回 result dict (work_agent 消费 success/answer/iterations)
        return {"success": True, "answer": "FAKE", "iterations": 1}


@pytest.fixture
def fake_unified(monkeypatch):
    sentinel = _RunUnifiedSentinel()
    monkeypatch.setattr(_ua, "run_unified", sentinel)
    return sentinel


async def test_greeting_shortcircuits_before_react(fake_unified):
    agent = WorkAgent(agent_id="gate_t1")
    ar = await agent.execute(Task(task_id="t1", type="general", description="你好"))
    assert ar.success is True
    assert "你好" in str(ar.output)
    assert ar.metadata.get("low_intent_ack") is True
    assert fake_unified.calls == [], "门槛命中时 run_unified 不得被调用"


async def test_thanks_shortcircuits(fake_unified):
    agent = WorkAgent(agent_id="gate_t2")
    ar = await agent.execute(Task(task_id="t2", type="general", description="谢谢"))
    assert ar.success is True
    assert "不客气" in str(ar.output)
    assert fake_unified.calls == []


async def test_task_input_not_shortcircuited(fake_unified):
    agent = WorkAgent(agent_id="gate_t3")
    ar = await agent.execute(Task(
        task_id="t3", type="general",
        description="帮我搜索百度热搜并在桌面生成分析报告"))
    assert len(fake_unified.calls) == 1, "任务类输入必须走 run_unified (门槛 fail-open)"
    assert fake_unified.calls[0].startswith("帮我搜索百度热搜")
    # 注: SharedBus 可能往 desc 前置"📋 已有成果"块, 所以用 startswith 判原文在场


async def test_resume_word_not_shortcircuited(fake_unified):
    """'继续' 是 goal 续接触发语, 不得进门槛 (必须走正常链路找未完成目标)"""
    agent = WorkAgent(agent_id="gate_t4")
    await agent.execute(Task(task_id="t4", type="general", description="继续"))
    assert len(fake_unified.calls) == 1, "'继续' 不得被门槛拦截"
