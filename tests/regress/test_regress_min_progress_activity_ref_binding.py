# tests/regress/test_regress_min_progress_activity_ref_binding.py
"""修⑨ 回归守卫: agent 活动戳从来没被刷新过 (P0, 2026-11-05 批 4)。

现场 (run 1793803589 国际象棋, 2026-11-04 22:37-22:39):
  4 个下游节点 22:37:18 同时起跑 → **全部**在 22:39:18 被判 no_progress 掐断
  (正好 120s), 其中 2 个**已经写盘成功** (sounds.js 9183 字符 / renderer.js
  22261 字符)。4 个一起开跑、一起被杀, 不像"逐个空闲判定", 像"起跑计时器"。

根因:
  `react_core._touch_agent_activity` 解析 agent 的顺序是
  `ctx.agent` → `ctx._chain._agent`; 但
    · `RunContext` 根本没有 `agent` 字段;
    · `MiddlewareChain.bind_agent()` 只把 agent 挂到**每个 middleware** 的
      `mw._agent` 上 (middleware.py:226-228), **chain 自己从来没有 `_agent`**。
  → `_agent` 恒为 None → `last_activity_ref[0]` 永远停在 `WorkAgent.execute`
    起跑时置的 `time.monotonic()` → `_idle_since_last_activity` 返回「起跑至今
    的全程时长」→ min_progress `idle > T(120)` 在 121s 必命中, 与任务是否真的
    在干活完全无关。连带 2026-11-02 的 stallMs 看门狗 (900s) 同样读这个 ref。

红线 (本文件断言):
  · `MiddlewareChain` 必须有 `_agent`, 且 `bind_agent` 之后 = 传入的 agent;
  · `_touch_agent_activity` 用**真实** `build_default_chain()` 绑定后, 必须把
    `last_activity_ref[0]` 推到 > 0 (现场 10 行复现脚本的直接断言);
  · 兜底: chain 上没有 `_agent` (旧 chain 对象/别人直接给 middleware 挂) 时,
    仍要能从 `chain._middlewares` 里找到 agent;
  · `ctx.agent` 存在时优先用它;
  · 任何属性缺失/垃圾对象 → 永不抛 (主循环绝不能被看门狗辅助函数带崩);
  · 编排层 `_idle_since_last_activity` 在 touch 之后必须是小值 (不是全程时长)。
"""
import time

import pytest

from core.multi_agent_v2.agents.middleware import BaseMiddleware, MiddlewareChain, RunContext
from core.multi_agent_v2.agents.react_core import _touch_agent_activity, build_default_chain


class _FakeAgent:
    """最小 WorkAgent 替身 — 只要有 last_activity_ref。"""

    def __init__(self):
        self.last_activity_ref = [0.0]


def test_chain_exposes_agent_attribute_before_bind():
    """chain 必须声明 `_agent` 属性 (None), 不能靠 getattr 默认值碰运气。"""
    chain = MiddlewareChain()
    assert hasattr(chain, "_agent")
    assert chain._agent is None


def test_chain_bind_agent_sets_chain_level_agent():
    """bind_agent 除了逐 middleware 挂, 还要在 chain 自身留一份。"""
    chain = MiddlewareChain()
    chain.add(BaseMiddleware())
    agent = _FakeAgent()
    chain.bind_agent(agent)
    assert chain._agent is agent


def test_touch_activity_updates_ref_on_real_default_chain():
    """现场复现: 真实 build_default_chain() + bind + touch → ref 必须 > 0。

    修复前这条必红 (ref 恒为 [0.0], 与 run 1793803589 的现象一致)。
    """
    chain = build_default_chain()
    agent = _FakeAgent()
    chain.bind_agent(agent)

    ctx = RunContext("用 write_file 写 chess_logic.js")
    ctx._chain = chain

    before = agent.last_activity_ref[0]
    _touch_agent_activity(ctx)
    assert before == 0.0
    assert agent.last_activity_ref[0] > 0
    assert agent.last_activity_ref[0] == pytest.approx(ctx._last_activity_ts)


def test_touch_activity_falls_back_to_middleware_agent():
    """旧 chain 对象没有 `_agent` 时, 仍能从 middleware 里兜底找到 agent。"""
    chain = MiddlewareChain()
    mw = BaseMiddleware()
    chain.add(mw)
    agent = _FakeAgent()
    mw._agent = agent  # 只有 middleware 上有
    assert chain._agent is None

    ctx = RunContext("t")
    ctx._chain = chain
    _touch_agent_activity(ctx)
    assert agent.last_activity_ref[0] > 0


def test_touch_activity_prefers_ctx_agent():
    """ctx.agent 存在时优先用它 (别被 chain 上的旧 agent 覆盖)。"""
    chain_agent = _FakeAgent()
    ctx_agent = _FakeAgent()
    chain = MiddlewareChain()
    chain.bind_agent(chain_agent)

    ctx = RunContext("t")
    ctx._chain = chain
    ctx.agent = ctx_agent  # dataclass 无 __slots__, 允许外部挂

    _touch_agent_activity(ctx)
    assert ctx_agent.last_activity_ref[0] > 0
    assert chain_agent.last_activity_ref[0] == 0.0


def test_touch_activity_never_raises_on_junk():
    """永不抛: 没有 chain / chain 是垃圾 / ref 是只读元组。"""

    class _Bad:
        last_activity_ref = ()  # 不可写

    class _Good:
        last_activity_ref = [0.0]

    cases = [RunContext("t"), None, _Bad()]
    for ctx in cases:
        _touch_agent_activity(ctx)  # 不抛即通过

    ctx = RunContext("t")
    chain = MiddlewareChain()
    chain.bind_agent(_Good())
    ctx._chain = chain
    _touch_agent_activity(ctx)  # ref 不可写 → 静默跳过, 不抛


def test_idle_after_touch_is_small_not_full_elapsed():
    """编排层读到的 idle 必须是「刚摸过」的小值, 不是「起跑至今」。"""
    from core.multi_agent_v2.orchestration.orchestrator import _idle_since_last_activity

    chain = build_default_chain()
    agent = _FakeAgent()
    chain.bind_agent(agent)
    ctx = RunContext("t")
    ctx._chain = chain
    _touch_agent_activity(ctx)

    start = time.time() - 600.0  # 假装起跑 10 分钟前
    idle = _idle_since_last_activity(
        lambda: getattr(agent, "last_activity_ref", None), start,
    )
    assert idle < 5.0
