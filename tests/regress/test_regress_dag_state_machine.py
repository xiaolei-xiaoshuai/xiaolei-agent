"""B7 回归守卫：确定性 DAG 状态机（orchestration/state_machine.py）

docs/TECH_SPEC_sharedbus_comm.md 板块 B7（T7 状态机实现）+ 用户明确要求的状态机：
**确定性事件驱动调度器，纯逻辑零 LLM 零 async**。治「静态 DAG 跑完没人回头看 +
只能整类重派」，让 checker 失败只定点回炉当事节点，而非整条重派。

覆盖（≥11 例，B7 任务书逐条）：
  1 线性链：上游 DONE 才解锁下游，逐波推进到终局。
  2 菱形并行：两个中点同时就绪，汇合点须两上游全 DONE。
  3 checker_fail 定点回炉：rework_budget-1 + 挂单 + 只回炉当事节点（下游不动）。
  4 预算用尽：→ FAILED + 下游级联 SKIPPED。
  5 节点失败级联：硬失败 → 下游级联 SKIPPED。
  6 standby 不死 + 对等唤醒：RUNNING→AWAITING_PEER（bug①）+ 唤醒回 READY。
  7 未知节点报错。
  8 终态幂等：终态节点重复事件 no-op。
  9 迁移上限：超 max_transitions → RuntimeError。
  10 钩子默认关：env 未设时 hook_* 全返回 None（走老路径，负向对照）。
  11 启用时开局可跑：armed 后 ready_nodes() 正确列出根节点。
  12 启用时 checker_fail 钩子真接线：NEEDS_REWORK + 挂单。
  13 e2e 两节点 A→B 直连 + standby 唤醒全链路。

纯同步：本文件无 async / 无 LLM / 不碰网络。env 门控用 monkeypatch，活动实例
用 reset_dag_state_machine() 复位，避免跨用例串台。
"""

import pytest

from core.multi_agent_v2.orchestration import state_machine as sm_mod
from core.multi_agent_v2.orchestration.state_machine import (
    DAGEvent,
    DAGStateMachine,
    DONE,
    FAILED,
    NEEDS_REWORK,
    PENDING,
    READY,
    RUNNING,
    SKIPPED,
    AWAITING_PEER,
    TERMINAL,
    EV_START,
    EV_NODE_DONE,
    EV_NODE_FAILED,
    EV_CHECKER_FAIL,
    EV_REWORK_DONE,
    EV_PEER_MESSAGE,
    EV_AWAIT_PEERS,
)


def _linear_dag():
    # A → B → C
    return {"nodes": ["A", "B", "C"],
            "edges": [{"from": "A", "to": "B"}, {"from": "B", "to": "C"}]}


def _diamond_dag():
    # A → B, A → C, B → D, C → D
    return {"nodes": ["A", "B", "C", "D"],
            "edges": [{"from": "A", "to": "B"}, {"from": "A", "to": "C"},
                      {"from": "B", "to": "D"}, {"from": "C", "to": "D"}]}


def _two_node_dag():
    # A → B
    return {"nodes": ["A", "B"], "edges": [{"from": "A", "to": "B"}]}


@pytest.fixture(autouse=True)
def _reset_machine():
    sm_mod.reset_dag_state_machine()
    yield
    sm_mod.reset_dag_state_machine()
    import os
    os.environ.pop("XIAOLEI_DAG_STATE_MACHINE", None)


# ── 1 线性链 ──────────────────────────────────────────────────────────
def test_linear_chain_unlocks_in_order():
    sm = DAGStateMachine(_linear_dag())
    # 开局只有根节点 A 可跑
    assert sm.ready_nodes() == ["A"]
    assert sm.start() == []            # A 起跑 → 没有新的可跑节点
    assert sm.state("A") == RUNNING
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    assert sm.state("A") == DONE
    assert sm.ready_nodes() == ["B"]   # A DONE 才解锁 B
    sm.start(["B"])
    sm.transition(DAGEvent(EV_NODE_DONE, "B"))
    assert sm.ready_nodes() == ["C"]
    sm.start(["C"])
    sm.transition(DAGEvent(EV_NODE_DONE, "C"))
    assert sm.is_terminal() is True
    assert set(sm.states().values()) == {DONE}


# ── 2 菱形并行 ────────────────────────────────────────────────────────
def test_diamond_parallel_midpoints_and_join():
    sm = DAGStateMachine(_diamond_dag())
    assert sm.ready_nodes() == ["A"]
    sm.start()
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    # 两个中点同时就绪（并行）
    assert sm.ready_nodes() == ["B", "C"]
    # 汇合点 D 须 B、C 全 DONE
    sm.start()
    sm.transition(DAGEvent(EV_NODE_DONE, "B"))
    assert sm.state("D") == PENDING    # 只 DONE 一个上游, D 未就绪
    sm.transition(DAGEvent(EV_NODE_DONE, "C"))
    assert sm.ready_nodes() == ["D"]   # 两上游全 DONE, D 就绪
    sm.start(["D"])
    sm.transition(DAGEvent(EV_NODE_DONE, "D"))
    assert sm.is_terminal() is True


# ── 3 checker_fail 定点回炉（budget-1 + 挂单 + 只回炉当事节点）────────
def test_checker_fail_rework_budget_ticket_only_node():
    sm = DAGStateMachine(_two_node_dag(), default_rework_budget=1)
    sm.start()                       # A running
    assert sm.state("B") == PENDING
    ready = sm.transition(DAGEvent(EV_CHECKER_FAIL, "A"))
    # 定点回炉：A → NEEDS_REWORK, budget 1→0, 挂单；B 完全不动（只回炉当事节点）
    assert sm.state("A") == NEEDS_REWORK
    assert sm.state("B") == PENDING
    t = sm.tickets().get("A")
    assert t is not None
    assert t["budget_left"] == 0
    assert t["reason"] == "checker_fail"
    # 定点回炉完成 → A DONE, 下游解锁
    sm.start(["A"])                 # 回炉重跑 A（NEEDS_REWORK → RUNNING）
    sm.transition(DAGEvent(EV_REWORK_DONE, "A"))
    assert sm.state("A") == DONE
    assert sm.tickets().get("A") is None
    assert sm.ready_nodes() == ["B"]


# ── 4 预算用尽 → FAILED + 下游级联 SKIPPED ────────────────────────────
def test_budget_exhausted_failed_cascade_skip():
    sm = DAGStateMachine(_two_node_dag(), default_rework_budget=1)
    sm.start()
    sm.transition(DAGEvent(EV_CHECKER_FAIL, "A"))     # 回炉 (budget→0)
    sm.start(["A"])
    sm.transition(DAGEvent(EV_CHECKER_FAIL, "A"))     # 预算已尽 → FAILED
    assert sm.state("A") == FAILED
    assert sm.state("B") == SKIPPED                   # 下游级联跳过
    assert sm.is_terminal() is True
    assert set(sm.states().values()) <= {FAILED, SKIPPED}


# ── 5 节点失败级联 ────────────────────────────────────────────────────
def test_node_failed_cascades_downstream():
    sm = DAGStateMachine(_linear_dag())
    sm.start()
    sm.transition(DAGEvent(EV_NODE_FAILED, "A"))
    assert sm.state("A") == FAILED
    assert sm.state("B") == SKIPPED
    assert sm.state("C") == SKIPPED                   # 级联到整条下游
    assert sm.is_terminal() is True


# ── 6 standby 不死 + 对等唤醒（bug① 修: RUNNING 也能进 AWAITING_PEER）
def test_standby_not_dying_and_peer_wake():
    sm = DAGStateMachine(_two_node_dag())
    sm.start()
    # 已知 bug①：节点 start() 后实际是 RUNNING, 旧实现只认 DONE/READY →
    # 现 RUNNING 也能进 standby（AWAITING_PEER）
    sm.transition(DAGEvent(EV_AWAIT_PEERS, "A"))
    assert sm.state("A") == AWAITING_PEER
    # standby 不死：AWAITING_PEER 非终态, 不会被级联/跳过杀掉
    assert AWAITING_PEER not in TERMINAL
    assert sm.is_terminal() is False
    # 对等消息唤醒 → READY, 可再起跑（同实例复用, 记忆保留语义）
    sm.transition(DAGEvent(EV_PEER_MESSAGE, "A"))
    assert sm.state("A") == READY
    sm.transition(DAGEvent(EV_START, "A"))
    assert sm.state("A") == RUNNING
    # DONE 节点进 standby 再唤醒（经典 standby 复用路径）
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    sm.transition(DAGEvent(EV_AWAIT_PEERS, "A"))
    assert sm.state("A") == AWAITING_PEER
    sm.transition(DAGEvent(EV_PEER_MESSAGE, "A"))
    assert sm.state("A") == READY


# ── 7 未知节点自注册（2026-11-19）──────────────────────────────────────
# 旧语义：未知节点抛 ValueError；新语义：JS 自由脚本不预声明 $dag 节点，
# 节点在首次状态迁移/start 时自动注册（PENDING → 正常流转）。
# 迁自 test_unknown_node_raises（语义变更：unknown node 不再报错，而是自注册）。
def test_unknown_node_self_registers():
    sm = DAGStateMachine(_two_node_dag())
    # transition 对未知节点不再抛 ValueError，而是自注册为 PENDING 后流转
    sm.transition(DAGEvent(EV_NODE_DONE, "ZZZ"))
    assert sm.state("ZZZ") == DONE, "未知节点应自注册并进入 DONE"
    # start 对未知节点也应自注册并进入 RUNNING
    sm.transition(DAGEvent(EV_START, "YYY"))
    assert sm.state("YYY") == RUNNING, "start 应自注册并进入 RUNNING"
    # states() 包含自注册节点
    assert "ZZZ" in sm.states()
    assert "YYY" in sm.states()


# ── 8 终态幂等（重复事件 no-op）──────────────────────────────────────
def test_terminal_idempotent():
    sm = DAGStateMachine(_two_node_dag())
    sm.start()
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    st_before = dict(sm.states())
    # 终态节点重复投 done/failed/start → 全 no-op, 状态不变
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    sm.transition(DAGEvent(EV_NODE_FAILED, "A"))
    sm.transition(DAGEvent(EV_START, "A"))
    assert sm.states() == st_before
    assert sm.state("A") == DONE
    # (B 因 A DONE 已解锁为 READY, 非终态 → is_terminal 仍 False, 幂等不影响它)
    assert sm.state("B") == READY
    assert sm.is_terminal() is False


# ── 9 迁移上限 RuntimeError ───────────────────────────────────────────
def test_transition_cap_runtimeerror():
    # 用 standby 震荡（AWAIT ↔ 唤醒）制造连续非终态迁移, 撞到上限
    sm = DAGStateMachine(_two_node_dag(), max_transitions=3)
    sm.transition(DAGEvent(EV_AWAIT_PEERS, "A"))    # 1: A READY→AWAITING_PEER
    sm.transition(DAGEvent(EV_PEER_MESSAGE, "A"))   # 2: AWAITING→READY
    sm.transition(DAGEvent(EV_AWAIT_PEERS, "A"))    # 3: READY→AWAITING
    assert sm.transition_count() == 3
    with pytest.raises(RuntimeError):
        sm.transition(DAGEvent(EV_PEER_MESSAGE, "A"))   # 第 4 次 → 超上限
    # max_transitions=0 = 不设上限（默认）: 震荡 10 次不报错
    sm2 = DAGStateMachine(_two_node_dag())
    for i in range(10):
        if i % 2 == 0:
            sm2.transition(DAGEvent(EV_AWAIT_PEERS, "A"))
        else:
            sm2.transition(DAGEvent(EV_PEER_MESSAGE, "A"))
    assert sm2.transition_count() == 10


# ── 10 钩子默认关返回 None（走老路径, 负向对照）────────────────────
def test_hooks_disabled_return_none(monkeypatch):
    monkeypatch.delenv("XIAOLEI_DAG_STATE_MACHINE", raising=False)
    assert sm_mod.dag_state_machine_enabled() is False
    sm = DAGStateMachine(_two_node_dag())
    sm_mod.set_dag_state_machine(sm)
    # 默认关：即使机器在, 所有 hook 全 no-op 返回 None（orchestrator 走老路径）
    assert sm_mod.hook_node_done("A") is None
    assert sm_mod.hook_node_failed("A") is None
    assert sm_mod.hook_checker_fail("A") is None
    assert sm_mod.hook_await_peers("A") is None
    assert sm_mod.hook_peer_message("A") is None
    assert sm_mod.hook_rework_done("A") is None
    # 状态机本身没被动过（hook no-op）—— A 仍是开局重算出的 READY, 没被 hook 翻态
    assert sm.state("A") == READY
    # build_and_arm 门控关 → 不建机不登记
    assert sm_mod.build_and_arm(_two_node_dag()) is None


# ── 11 启用时开局可跑节点 ────────────────────────────────────────────
def test_armed_ready_nodes_at_start(monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    assert sm_mod.dag_state_machine_enabled() is True
    sm = sm_mod.build_and_arm(_diamond_dag())
    assert sm is not None
    assert sm_mod.get_dag_state_machine() is sm
    # 开局可跑节点 = 根节点 A（菱形）
    assert sm.ready_nodes() == ["A"]
    assert sm.start() == []          # A 起跑
    assert sm.state("A") == RUNNING


# ── 12 启用时 checker_fail 钩子真接线 ────────────────────────────────
def test_hook_checker_fail_wired_when_enabled(monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    sm = sm_mod.build_and_arm(_two_node_dag())
    sm.start()                       # A running
    # 节点终局走 orchestrator 钩子：checker 类失败 → EV_CHECKER_FAIL
    ready = sm_mod.hook_checker_fail("A", {"exit_reason": "completion_contract_unmet"})
    assert ready == []               # A 回炉, 无新可跑节点
    assert sm.state("A") == NEEDS_REWORK
    assert "A" in sm.tickets()
    assert sm.state("B") == PENDING
    # 定点回炉成功 → done 钩子解锁下游
    sm_mod.hook_rework_done("A")
    assert sm.state("A") == DONE
    assert sm.ready_nodes() == ["B"]


# ── 13 e2e：两节点 A→B 直连 + standby 唤醒 ───────────────────────────
def test_e2e_two_node_direct_and_standby_wake(monkeypatch):
    monkeypatch.setenv("XIAOLEI_DAG_STATE_MACHINE", "1")
    sm = sm_mod.build_and_arm(_two_node_dag())
    # A（上游）起跑 → 跑完进 standby（不死, 等 B 的对等消息）
    sm.start()
    assert sm.state("A") == RUNNING
    sm.transition(DAGEvent(EV_AWAIT_PEERS, "A"))          # A → standby
    assert sm.state("A") == AWAITING_PEER
    # B（下游）此时仍 PENDING（A 没 DONE, 未解锁）—— A 在 standby 等对等
    assert sm.state("B") == PENDING
    # A 交活 DONE（直连语义: A 的产出被 B 消费）→ B 解锁
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    assert sm.ready_nodes() == ["B"]
    sm.start(["B"])
    # B 起跑, 需要 A 补一刀 → 对等消息唤醒 standby 的 A（A 已 DONE, 重新唤醒复用）
    sm.transition(DAGEvent(EV_NODE_DONE, "B"))
    # A（DONE）收 B 的对等消息 → 唤醒回 READY（standby 复用, 非新建）
    sm.transition(DAGEvent(EV_AWAIT_PEERS, "A"))
    sm.transition(DAGEvent(EV_PEER_MESSAGE, "A"))
    assert sm.state("A") == READY
    # 全链终局
    sm.transition(DAGEvent(EV_NODE_DONE, "A"))
    assert sm.is_terminal() is True
    assert set(sm.states().values()) == {DONE}
