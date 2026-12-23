"""回归: B6 主 Agent 降「主席」— 只监管 + 回复用户 (docs/TECH_SPEC_sharedbus_comm.md 板块 T6, 2026-11-05)

根因/动机: 主 agent 旧定位是「消息交换机 + 有损转述中继」— 替下游节点把上游
子代理的成果压缩成 500/200 字摘要塞进 task.description (work_agent 注入块
meta.summary[:200] + middlewares KEPA final[:500] 链路) 或经主 agent 转述。
下游拿到的是有损文本, 不知道去哪里查全量; 主 agent 被拽进每条消息链路。
B6 把主 agent 瘦身为「主席」: 只在 ① verifier 证据门（终局门禁）② 回复用户
③ 对等卡死时升级 LLM 仲裁 三处出场; 下游节点直接 query_peers / followup_task
对等直连自取全量, 保留**可查询入口**而非塞截断文本。

守卫 (5 项验收, 全 hermetic):
  1. 主 agent prompt 不再含强制中继/转述措辞 (base.txt / task.txt / spawn closure);
  2. 下游可直连查上游 (对等): work_agent 注入块 = 可查询入口 (来源+知识键+query_peers
     指针, 负向: 不再塞摘要文本); roster 通信方式含对等直连边界;
  3. 主 agent 保留 verifier 门禁与回复用户 (负向确认还在: 验收纪律段 + 用户侧汇总出口);
  4. 卡死仲裁仍走 LLM: chair.llm_arbitrate_stuck 真调 router (mock 断言),
     orchestrator failover 预算耗尽处已接线 chair_arbitration;
  5. 负向: 无 LLM 仲裁时不崩 — router 不可用 → 机械兜底 (decision=continue,
     行为零变化); 开关 off → source=off; LLM 越界/异常 → 兜底不抛。
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents.base.work_agent import shared_bus_queryable_hint
from core.multi_agent_v2.orchestration import chair as _chair
from core.multi_agent_v2.orchestration import roster as _roster
from core.multi_agent_v2.orchestration import orchestrator as _orch


def _prompt(name: str) -> str:
    return (REPO_ROOT / "prompts" / name).read_text(encoding="utf-8")


def _spawn_src() -> str:
    return (REPO_ROOT / "core" / "multi_agent_v2" / "agents" / "subagent" / "spawn.py").read_text(encoding="utf-8")


# ── 1. 主 agent prompt 不再含强制中继/转述措辞 ─────────────────────────────


def test_base_prompt_no_relay_forcing():
    """base.txt: 主代理只汇总**给用户**, 下游对等直连 — 旧的「主代理只汇总」
    裸措辞（中继歧义）已移除, 且对等直连指针在场。"""
    txt = _prompt("system/base.txt")
    assert "主代理只汇总结果**给用户**" in txt, "主代理汇总职责须明确为用户侧出口"
    assert "对等直连" in txt, "base prompt 须允许下游对等直连"
    assert "query_peers" in txt, "base prompt 须给对等直连工具指针"
    assert "主代理只汇总，**禁止**" not in txt, "旧强制措辞(中继歧义)不许复活"


def test_task_prompt_peer_direct_connection():
    """task.txt: 汇总给用户 + 下游节点直接对等查询, 不塞转述文本。"""
    txt = _prompt("tools/task.txt")
    assert "给用户" in txt, "汇总出口须指向用户"
    assert "query_peers" in txt, "task prompt 须给对等直连指针"
    assert "不要把转述的成果文本塞进任务描述" in txt, "禁止有损转述塞进下游任务描述"


def test_spawn_closure_no_relay():
    """spawn.py 后台收口指令第 4 条: 主代理只汇总给用户 + 下游对等直连, 不经主代理转述。"""
    src = _spawn_src()
    assert "主代理只汇总子代理结果给用户" in src
    assert "不经主代理转述" in src, "closure 指令须声明下游走对等直连"


# ── 2. 下游可直连查上游（对等）────────────────────────────────────────────


class _FakeBus:
    """假 SharedBus: search_knowledge 按 tag 命中返回 (key, data, meta)"""

    def __init__(self, hits):
        self._hits = hits

    async def search_knowledge(self, tag: str):
        return dict(self._hits.get(tag, {}))


async def test_injection_is_queryable_entry_not_lossy_summary():
    """work_agent 注入块: 给可查询入口 (来源+知识键+query_peers 指针),
    不再把 meta.summary[:200] 有损文本塞进下游 prompt。"""
    bus = _FakeBus({
        "百度热搜": {
            "search:百度热搜": {
                "data": {"items": ["x"] * 10},
                "meta": {
                    "source": "other_agent_1",
                    "summary": "百度热搜TOP10已抓取并生成分析报告在桌面" * 3,
                },
            }
        }
    })
    hint = await shared_bus_queryable_hint("百度热搜 数据出报告", bus)
    assert hint, "命中知识必须注入"
    assert "📋 其他 Agent 已有成果:" in hint, "可剥离前缀必须保留 (契约剥离正则锚定)"
    assert "other_agent_1" in hint, "可查询入口须含来源 agent"
    assert "search:百度热搜" in hint, "可查询入口须含知识键"
    assert "query_peers" in hint, "须含对等直连工具指针"
    assert "TOP10已抓取" not in hint, "B6 负向: 不再塞有损摘要文本"


async def test_injection_no_hit_returns_empty():
    """bus 无命中 → 空串, 原链路零影响 (不误伤)。"""
    bus = _FakeBus({})
    assert await shared_bus_queryable_hint("随便搜个东西", bus) == ""


async def test_injection_never_raises():
    """bus 抛异常 → 兜底空串, 永不中断任务链。"""

    class _BoomBus:
        async def search_knowledge(self, tag):
            raise RuntimeError("boom")

    assert await shared_bus_queryable_hint("x", _BoomBus()) == ""


def test_roster_comm_hints_chairman_boundary():
    """roster 通信方式: 对等直连边界 + 主席三处出场 (结构「通信方式:」保留)。"""
    hints = _roster._comm_hints()
    assert "对等直连" in hints
    assert "主席" in hints
    assert "query_peers" in hints and "followup_task" in hints
    # 既有守卫锚定的结构不被破坏
    text = _roster.build_roster({"nodes": [{"label": "a"}, {"label": "b"}],
                                 "edges": [{"from": "a", "to": "b"}]})
    assert "通信方式:\n" in text, "roster 注入块结构须保留"
    assert "query_peers" in text


# ── 3. 主 agent 保留 verifier 门禁与回复用户（负向确认还在）────────────────


def test_main_agent_keeps_verifier_gate_and_user_reply():
    """B6 只删中继, 不删门禁: 验收纪律段 + 用户侧汇总出口必须在场。"""
    base = _prompt("system/base.txt")
    assert "验收纪律（MUST — 改完必须真跑一遍）" in base, "verifier 终局门禁段不许删"
    assert "完成的唯一依据是验收器的真实输出" in base, "证据门核心句不许删"
    assert "Sub-agent results are not visible to the user" in base, "回复用户职责不许删"
    duties = _chair.chair_duties()
    assert any("verifier" in d for d in duties), "主席职责须含 verifier 门禁"
    assert any("回复用户" in d for d in duties), "主席职责须含回复用户"


def test_chair_boundary_declarations_present():
    """主席边界声明 (B6 删掉的东西的负向锚): 不做消息交换机 / 不做有损转述中继。"""
    joined = "\n".join(_chair.chair_duties())
    assert "不做消息交换机" in joined
    assert "不做有损转述中继" in joined
    assert "query_peers" in joined


# ── 4. 卡死仲裁仍走 LLM（真调断言 + 接线确认）─────────────────────────────


class _FakeRouter:
    def __init__(self, reply: str, available: bool = True, boom: bool = False):
        self._reply = reply
        self._available = available
        self._boom = boom
        self.calls = []

    def is_available(self) -> bool:
        return self._available

    async def chat(self, messages, **kwargs):
        if self._boom:
            raise RuntimeError("llm boom")
        self.calls.append(messages)
        return self._reply


def test_arbitration_calls_llm_and_parses_decision():
    """LLM 可用 → 真调 router.chat 并按 JSON 决策 (redispatch)。"""
    import asyncio

    router = _FakeRouter('{"decision": "redispatch", "reason": "换个指令重派"}')
    verdict = asyncio.run(_chair.llm_arbitrate_stuck(
        {"label": "chess_rules", "exit_reason": "llm_timeout",
         "error": "撞墙", "attempts": 3},
        router=router,
    ))
    assert verdict["source"] == "llm", f"LLM 可用必须走 LLM 通道: {verdict}"
    assert verdict["decision"] == "redispatch"
    assert router.calls, "必须真调 router.chat (mock 断言)"
    assert "chess_rules" in router.calls[0][0]["content"], "仲裁 prompt 须喂卡死事实"


def test_arbitration_out_of_range_decision_falls_back():
    """LLM 决策越界 (不在四枚举内) → 机械兜底 continue, 不吞 LLM 野话。"""
    import asyncio

    verdict = asyncio.run(_chair.llm_arbitrate_stuck(
        {"label": "a", "exit_reason": "agent_timeout"},
        router=_FakeRouter('{"decision": "nuke_everything", "reason": "x"}'),
    ))
    assert verdict["source"] == "mechanical"
    assert verdict["decision"] == "continue"


def test_orchestrator_wires_chair_arbitration():
    """orchestrator._failover_retry 预算耗尽处已接线: 失败结果写
    metadata['chair_arbitration'], 仅 LLM 主动判 redispatch 才加做定向重派。"""
    src = Path(_orch.__file__).read_text(encoding="utf-8")
    assert "from .chair import llm_arbitrate_stuck" in src, "仲裁接线点必须存在"
    assert '"chair_arbitration"' in src, "裁决须落 ar.metadata 供上层/DAG 消费"
    assert '_verdict.get("decision") == "redispatch" and _verdict.get("source") == "llm"' in src, \
        "加做重派只允许 LLM 主动决策 (机械/off 路径零行为变化)"
    assert "XIAOLEI_CHAIR_ARBITER" in Path(_chair.__file__).read_text(encoding="utf-8"), \
        "仲裁开关 env 必须存在 (off = 回滚路径)"


# ── 5. 负向: 无 LLM 仲裁时不崩（机械兜底 / 开关 off / 异常）─────────────────


def test_no_llm_router_mechanical_fallback_never_raises():
    """router 不可用 → 机械兜底 continue (行为零变化), 永不抛。"""
    import asyncio

    verdict = asyncio.run(_chair.llm_arbitrate_stuck(
        {"label": "a", "exit_reason": "llm_error"},
        router=_FakeRouter("", available=False),
    ))
    assert verdict["source"] == "mechanical"
    assert verdict["decision"] == "continue", "机械路径不加新动作 (保住旧 failover 语义)"


def test_no_llm_default_router_in_test_env(monkeypatch):
    """不注入 router (取 get_llm_router 单例, 被 monkeypatch 成取不到) → 兜底不崩。
    确定性: patch 掉 llm_backend.get_llm_router, 不依赖测试宇宙凭据状态。"""
    import asyncio

    import core.engine.llm_backend as _lb

    monkeypatch.setattr(_lb, "get_llm_router", lambda: None, raising=False)
    verdict = asyncio.run(_chair.llm_arbitrate_stuck({"label": "a"}))
    assert verdict["source"] == "mechanical", f"取不到 router 须机械兜底: {verdict}"
    assert verdict["decision"] in _chair.DECISIONS


def test_chair_mode_off_short_circuits(monkeypatch):
    """XIAOLEI_CHAIR_ARBITER=off → 不调 LLM, source=off (回滚路径)。"""
    import asyncio

    monkeypatch.setenv("XIAOLEI_CHAIR_ARBITER", "off")
    assert _chair.chair_mode() == "off"
    router = _FakeRouter('{"decision": "redispatch"}')
    verdict = asyncio.run(_chair.llm_arbitrate_stuck({"label": "a"}, router=router))
    assert verdict["source"] == "off"
    assert router.calls == [], "off 模式绝不发起 LLM 调用"


def test_llm_exception_falls_back_never_raises():
    """router.chat 抛异常 → 机械兜底, 不冒泡。"""
    import asyncio

    verdict = asyncio.run(_chair.llm_arbitrate_stuck(
        {"label": "a", "exit_reason": "agent_timeout"},
        router=_FakeRouter("", boom=True),
    ))
    assert verdict["source"] == "mechanical"
    assert verdict["decision"] == "continue"


def test_mechanical_summary_tail_no_main_agent_relay():
    """orchestrator 机械交代尾注: 对等直连指针在场, 「主代理基于上述文件继续」
    中继措辞不许复活 (既有守卫只锚定「不要从头重读」, 该句须保留)。"""
    import re

    src = Path(_orch.__file__).read_text(encoding="utf-8")
    m = re.search(r"lines\.append\(\s*\"注：以上是机械记录[^\n]*", src)
    assert m, "机械交代尾注段必须存在"
    assert "query_peers" in m.group(0) or "query_peers" in src, "尾注须指对等直连入口"
    assert "由主代理基于上述文件继续" not in src, "主代理中继措辞不许复活"
    assert "不要从头重读" in src, "既有守卫锚定句不许删"
