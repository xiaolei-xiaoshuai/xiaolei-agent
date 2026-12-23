"""回归守卫: `/switch` 切进旧会话后, 下一句话必须**接着那条会话**跑。

## 怎么发现的 (2026-10-20 真机实测)

```
1b9a69 ❯ /switch 1b9a6925          # 切进"搜索百度热搜"那条 (10 行, 已有交付物)
        ◇ 已切换会话 1b9a6925f502 — 搜索百度热搜
        · 接着说话 = 继续这个会话/任务 (消息会记在同一条会话里)
1b9a69 ❯ 你上一次给我交付的是什么？
        ◇ Session 1e0257aeec7d... → running      ← 开了**新**会话!
        我这边没有跨会话记忆，无法确认上一次给你交付的具体内容
```

对照库: 跑完 `1b9a6925` 还是 10 条消息, 全库会话数 9564 → 9565 (多了一条空会话)。

## 根因

`cli/handlers/chat_handler.py::handle_smart_request`:

```python
agent = WorkAgent()              # ← 不带 agent_id → 随机新会话
task = Task(..., description=request)   # ← 不带历史 → 模型不知道上次聊了什么
```

`/switch` 只改了屏幕上显示的 `cli.session_id` 和 `cli.chat_history`(用来铺历史),
建 agent 时两者都没用上 → 切换对**模型**零作用, "接着说话=继续" 是空头支票。

## 修法

1. `WorkAgent(agent_id=cli.session_id)` —— 消息落回**同一条**会话行
   (且不截断: 切进来的 id 可能是 ISO / slug 形态, `[:8]` 会落到别的会话上)
2. `_prior_conversation_block()` 把 `cli.chat_history` 压成 `<之前的对话>` 块,
   拼在新消息前面送进模型
3. 跑完把这一轮 append 回 `cli.chat_history`, 同一 REPL 里的下一句也带上下文
"""

import asyncio
from unittest.mock import MagicMock

import pytest

from cli.handlers import chat_handler as ch


# ── 1) 上下文块本身 ───────────────────────────────────────────────────────

def _cli(history=None, session_id="1b9a6925f502"):
    c = MagicMock()
    c.session_id = session_id
    c.user_id = "u"
    c.chat_history = list(history or [])
    return c


def test_prior_block_renders_history():
    block = ch._prior_conversation_block(_cli([
        {"role": "user", "content": "搜索百度热搜"},
        {"role": "assistant", "content": "任务已完成：报告已生成"},
    ]))

    assert "<之前的对话>" in block and "</之前的对话>" in block
    assert "你: 搜索百度热搜" in block
    assert "助手: 任务已完成：报告已生成" in block
    # 2026-10-20 迁移: 旧断言是 "接着它继续"(只讲继续)。真机发现它把上一轮结尾的
    # "下一步: 1./2." 当成用户的新指令 → 去重跑任务被护栏按停, 一句话没答。
    # 契约改为按**新消息意图**分流 (提问→直接答; 明确说继续→接着做),
    # 细节守卫见 tests/regress/test_regress_prior_context_question_vs_continue.py
    assert "新消息本身的意图" in block, "缺少意图分流说明 (提问 vs 继续)"
    assert "不要从头重做" in block, "缺少'别当新任务重做'的指令"


def test_prior_block_empty_without_history():
    assert ch._prior_conversation_block(_cli()) == ""


def test_prior_block_drops_trailing_duplicate_request():
    """聊天模式在调用前已把当前这句 append 进历史 → 不能出现两次。"""
    block = ch._prior_conversation_block(
        _cli([{"role": "user", "content": "旧话题"},
              {"role": "user", "content": "新这句"}]),
        request="新这句",
    )
    assert block.count("新这句") == 0, "当前这句被当成历史又灌了一遍"
    assert "旧话题" in block


def test_prior_block_is_capped():
    msgs = [{"role": "user", "content": "x" * 4000} for _ in range(20)]
    block = ch._prior_conversation_block(_cli(msgs))
    assert len(block) < ch._PRIOR_CONTEXT_MAX_CHARS + 500, "历史块没封顶 (会撑爆上下文)"


# ── 2) handle_smart_request 真的用上了会话 id 与历史 ──────────────────────

class _FakeAgent:
    instances = []

    def __init__(self, agent_id=None):
        self.agent_id = agent_id
        self.user_id = ""
        self.task = None
        _FakeAgent.instances.append(self)

    async def execute(self, task):
        self.task = task

        class _R:
            success = True
            output = "好的"
            error = ""
            metadata = {}
            exit_reason = "completed_with_answer"
            execution_time = 0.0

        return _R()


@pytest.fixture
def fake_agent(monkeypatch):
    _FakeAgent.instances = []
    monkeypatch.setattr(
        "core.multi_agent_v2.agents.base.work_agent.WorkAgent", _FakeAgent
    )
    return _FakeAgent


def test_smart_request_reuses_switched_session(fake_agent):
    # 2026-10-26 迁移: 旧用例用"你上次交付了什么？"证明切会话后仍建 agent ——
    # 真机发现这类**追问历史**会被当成新任务重跑 (还改写了交付物)，现在的契约
    # 是直答历史、不进 ReAct (见 test_regress_prior_work_question_direct_answer.py)。
    # 会话复用改由动作型请求验证 (仍必须带着 <之前的对话> 和同一条 session id)。
    cli = _cli(session_id="1b9a6925f502",
               history=[{"role": "user", "content": "搜索百度热搜"},
                        {"role": "assistant", "content": "任务已完成：报告"}])

    asyncio.run(ch.ChatHandler(cli).handle_smart_request("基于搜索结果写一份报告"))

    agent = fake_agent.instances[-1]
    assert agent.agent_id == "1b9a6925f502", "没把 /switch 的会话 id 传给 agent (会开新会话)"
    desc = str(agent.task.description)
    assert "<之前的对话>" in desc, "历史没送进模型"
    assert "搜索百度热搜" in desc
    # 2026-10-22 迁移: 旧契约"请求排在最前"是为了会话流水显示真正的要求。
    # 真机 (dive 事故) 证明历史放在最后 = 位置更显著, 模型会把历史里的旧任务
    # 当成当前任务; 现在当前任务包在末尾的 <当前任务> 里。流水显示仍走
    # trace.start(request[:80]) (cli/handlers/chat_handler.py), 不依赖 description 首段。
    assert "<当前任务>" in desc
    assert desc.index("<之前的对话>") < desc.index("<当前任务>")
    assert "基于搜索结果写一份报告" in desc
    assert desc.index("基于搜索结果写一份报告") > desc.index("<当前任务>")


def test_smart_request_keeps_full_slug_session_id(fake_agent):
    """slug / ISO 形态的 id 不能被 `[:8]` 截断 —— 那会落到别的会话上。"""
    sid = "2026-10-01_053510_解释一下量子纠缠的基本概念"
    cli = _cli(session_id=sid)

    asyncio.run(ch.ChatHandler(cli).handle_smart_request("继续说"))

    assert fake_agent.instances[-1].agent_id == sid


def test_smart_request_appends_turn_to_history(fake_agent):
    """同一 REPL 里的下一句也要带上下文 (否则历史只生效一次)。"""
    cli = _cli(history=[{"role": "user", "content": "旧话题"}])

    asyncio.run(ch.ChatHandler(cli).handle_smart_request("接着来"))

    roles = [m["role"] for m in cli.chat_history]
    assert roles[-2:] == ["user", "assistant"]
    assert cli.chat_history[-2]["content"] == "接着来"
