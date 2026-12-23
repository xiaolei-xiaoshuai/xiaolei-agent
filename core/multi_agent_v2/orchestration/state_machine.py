"""B7 确定性 DAG 状态机 (docs/TECH_SPEC_sharedbus_comm.md 板块 B7 / T7 状态机实现)

治「静态 DAG 跑完没人回头看 + 只能整类重派」：给编排 run 配一台
**确定性事件驱动调度器** —— 纯逻辑、零 LLM、零 async。它只回答一个问题：
「下一个该起跑 / 该回炉 / 该跳过的节点是谁」。checker 失败时只把当事节点
翻 NEEDS_REWORK（挂单、定点回炉），预算用尽才 FAILED + 下游级联 SKIPPED，
而不是把整条 DAG 重派。

设计红线（用户 2026-11-05 拍板 + B7 任务书）：
  - 纯同步纯逻辑：本模块不 import LLM、不 import orchestrator、无 async/await、
    不碰网络/磁盘 —— 可单测、可回放、可确定性断言。
  - 已知 2 bug 已修（见 transition 里 EV_AWAIT_PEERS / EV_CHECKER_FAIL 两段注释）：
      ① EV_AWAIT_PEERS 旧实现只认 DONE/READY 起始态，但节点 start() 后实际是
         RUNNING → 现允许 RUNNING→AWAITING_PEER（standby 语义: 跑完了不释放, 等对等唤醒）。
      ② EV_CHECKER_FAIL 从 RUNNING 态的迁移返回语义与守卫对齐：无论回炉还是
         判死，都统一返回「当前可起跑节点列表」(ready_nodes), 由调用方读
         tickets()/state() 拿回炉单 —— 不返回节点自身或 True/False。
  - 集成默认关：XIAOLEI_DAG_STATE_MACHINE 未设/0 = 完全不接线, orchestrator 走
    既有 _failover_retry/_no_progress_gate 老路径, 行为零变化（负向对照）。

DAG 形状（与 roster.py 同源约定，自包含解析不 import roster 防循环）：
  dag = {"nodes": [ {"label": key, "role":..., "depends":[...],
                     "aliases":[...]} , ...],
         "edges": [ {"from": 上游, "to": 下游}, ... ]}
  依赖边语义: from→to 表「from 产出被 to 消费」, 即 to 的上游是 from。
  nodes[].depends 优先, edges 兜底补全; 两者都缺 → 空 DAG（全部无依赖并行就绪）。
"""

import asyncio
import os
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

# ── 状态常量 ────────────────────────────────────────────────────────────
PENDING = "pending"            # 未就绪, 等上游 DONE
READY = "ready"                # 上游全 DONE, 可起跑
RUNNING = "running"            # 已起跑, 执行中
AWAITING_PEER = "awaiting_peer"  # 跑完了不释放(standby), 等对等消息唤醒
NEEDS_REWORK = "needs_rework"  # checker 失败, 回炉单挂着, 等定点回炉
DONE = "done"                  # 终态: 成功（节点自报完成, 未必过验收）
VERIFIED = "verified"          # 终态: 验收通过（DONE 之后经验证器证据门确认）
FAILED = "failed"              # 终态: 回炉预算用尽 / 硬失败
SKIPPED = "skipped"            # 终态: 上游 FAILED/SKIPPED 级联跳过
QUEUED = "queued"              # 旁路记账: 因全局预算耗尽被挡在起跑线（非终态）

# 终态集（进终态的节点不再迁移, 但 DONE 可经 EV_VERIFIED 升到 VERIFIED）
TERMINAL = frozenset({DONE, VERIFIED, FAILED, SKIPPED})
# 非终态「活」集合（级联 skip 时会翻成 SKIPPED 的活态）
_LIVE = frozenset({PENDING, READY, AWAITING_PEER, NEEDS_REWORK, QUEUED})

# ── 事件常量 ────────────────────────────────────────────────────────────
EV_START = "start"                # 节点起跑 PENDING/READY/NEEDS_REWORK → RUNNING
EV_NODE_DONE = "node_done"        # 节点成功 RUNNING/NEEDS_REWORK → DONE
EV_NODE_FAILED = "node_failed"    # 节点硬失败 RUNNING → FAILED (+ 下游级联)
EV_CHECKER_FAIL = "checker_fail"  # checker 未过 RUNNING → NEEDS_REWORK(预算) / FAILED
EV_REWORK_DONE = "rework_done"    # 定点回炉完成 NEEDS_REWORK → DONE
EV_PEER_MESSAGE = "peer_message"  # 对等消息到达 AWAITING_PEER → READY (唤醒)
EV_AWAIT_PEERS = "await_peers"    # 节点进 standby 等对等 RUNNING/DONE/READY → AWAITING_PEER
EV_VERIFIED = "verified"          # 验收证据门通过 DONE → VERIFIED (做完了 vs 验过了分离)
EV_ARBITRATED = "arbitrated"       # 仲裁裁决回写（纯记录台账, 不改生命周期态, 不计迁移）
EV_BUDGET_BLOCK = "budget_block"  # 预算耗尽挡在起跑线 READY/PENDING → QUEUED（旁路记账）
EV_BUDGET_RELEASE = "budget_release"  # 预算恢复 QUEUED → READY（幂等）

# ── 协作角色（正交维度, 与节点生命周期态无关）──────────────────────────
# 一个 RUNNING 节点同时在"执行/指挥/等表决/仲裁中"之一。与 8 状态正交:
# 状态回答"节点跑到哪一步", 角色回答"这位运行者此刻在干什么"。
ROLE_EXECUTOR = "executor"          # 干活（默认, architect/coder/qa 等职能节点）
ROLE_COORDINATOR = "coordinator"    # 指挥/汇总（chair/主 agent）
ROLE_AWAIT_DECISION = "await_decision"  # 等表决（对等卡死, 升级仲裁前）
ROLE_ARBITRATING = "arbitrating"    # 仲裁中（chair.llm_arbitrate_stuck 执行期）
_COLLAB_ROLES = frozenset({ROLE_EXECUTOR, ROLE_COORDINATOR,
                           ROLE_AWAIT_DECISION, ROLE_ARBITRATING})


@dataclass(frozen=True)
class DAGEvent:
    """一次状态迁移事件：(事件种类, 当事节点, 可选载荷)。

    payload 承载非结构化上下文（如回炉指令、对等消息内容），状态机本身不解析,
    原样透传给调用方（tickets() 里可读）。
    """
    kind: str
    node_id: str
    payload: Dict[str, Any] = field(default_factory=dict)


def _dedupe(seq: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _node_label(n: Any) -> str:
    if isinstance(n, str):
        return n.strip()
    if isinstance(n, dict):
        return str(n.get("label") or n.get("id") or n.get("name") or "").strip()
    return ""


def _parse_graph(dag: Any) -> Dict[str, Any]:
    """解析 dag → {"nodes":[ids], "up":{id:[up...]}, "down":{id:[down...]}}。

    节点集 = nodes[].label ∪ edges 端点 ∪ depends 引用（谁被引用谁就是节点）。
    up[id] = 直接上游（须全 DONE 才就绪）; down[id] = 直接下游。
    """
    ids: List[str] = []

    def _add(i: str) -> None:
        if i and i not in ids:
            ids.append(i)

    up: Dict[str, List[str]] = {}
    down: Dict[str, List[str]] = {}

    def _edge(f: str, t: str) -> None:
        if not f or not t or f == t:
            return
        _add(f)
        _add(t)
        up.setdefault(t, [])
        down.setdefault(f, [])
        if f not in up[t]:
            up[t].append(f)
        if t not in down[f]:
            down[f].append(t)

    if isinstance(dag, dict):
        nodes = dag.get("nodes")
        if isinstance(nodes, (list, tuple)):
            for n in nodes:
                lb = _node_label(n)
                if lb:
                    _add(lb)
                if isinstance(n, dict):
                    deps = n.get("depends") if n.get("depends") is not None else n.get("deps")
                    if deps is None:
                        deps = []
                    if isinstance(deps, str):
                        deps = [deps]
                    for d in list(deps):
                        _edge(str(d).strip(), lb)
        edges = dag.get("edges")
        if isinstance(edges, (list, tuple)):
            for e in edges:
                if isinstance(e, dict):
                    _edge(str(e.get("from") or "").strip(),
                          str(e.get("to") or "").strip())

    # 兜底: 保证每个已知 id 都有 up/down 键（无依赖节点 → 空上游 → 直接就绪）
    for i in ids:
        up.setdefault(i, [])
        down.setdefault(i, [])
    return {"nodes": ids, "up": up, "down": down}


class DAGStateMachine:
    """确定性事件驱动 DAG 调度器（纯逻辑, 零 LLM, 零 async）。

    用法::

        sm = DAGStateMachine(dag, default_rework_budget=1)
        launchable = sm.start()                 # 开局可跑节点（上游全空的）
        for nid in launchable:
            sm.transition(DAGEvent(EV_START, nid))   # 起跑
        sm.transition(DAGEvent(EV_NODE_DONE, nid))   # 成功 → 下游自动就绪
        sm.transition(DAGEvent(EV_CHECKER_FAIL, nid))# 失败 → 定点回炉 / 判死
        while not sm.is_terminal():
            ... sm.start() / sm.transition(...)

    语义:
      - 上游全 DONE 的 PENDING → READY（_recompute_ready）。
      - 上游有 FAILED/SKIPPED 的下游活节点 → 级联 SKIPPED（_cascade_skip）。
      - checker_fail 只回炉当事节点（rework_budget-1 + 挂单）, 不碰别的节点。
      - 回炉预算用尽 → 该节点 FAILED → 下游级联 SKIPPED。
    """

    def __init__(
        self,
        dag: Any,
        default_rework_budget: int = 1,
        max_transitions: int = 0,
        roles: Optional[Dict[str, str]] = None,
    ) -> None:
        graph = _parse_graph(dag)
        self._nodes: List[str] = graph["nodes"]
        self._up: Dict[str, List[str]] = graph["up"]
        self._down: Dict[str, List[str]] = graph["down"]
        self._default_budget = int(default_rework_budget)
        # 每节点回炉预算（默认值）+ 已挂的回炉单（node -> {budget_left, payload,...}）
        self._states: Dict[str, str] = {i: PENDING for i in self._nodes}
        self._budget: Dict[str, int] = {i: self._default_budget for i in self._nodes}
        self._tickets: Dict[str, Dict[str, Any]] = {}
        # 协作角色（正交维度）: 默认全执行者, 建机时可按 roster role 覆盖
        self._roles: Dict[str, str] = {i: ROLE_EXECUTOR for i in self._nodes}
        if roles:
            for k, v in roles.items():
                if k in self._roles and v in _COLLAB_ROLES:
                    self._roles[k] = v
        self._transition_count: int = 0
        # 第三期⑤: 仲裁裁决台账（node -> verdict）。纯记录, 与生命周期态正交,
        # 常发生在节点已 FAILED 的终局之后, 故不受终态粘性限制。
        self._arbitrations: Dict[str, Dict[str, Any]] = {}
        # 第三期⑦: 全局预算视图（运行层在停发/收尾点同步进来, 只读面暴露给看板）。
        # 空 dict = 运行层未上报（不臆造数据）。
        self._budget_view: Dict[str, Any] = {}
        # max_transitions: 0 = 不设上限（默认）; >0 = 超过即 RuntimeError（防死循环回放）
        self._max_transitions = int(max_transitions)
        # 开局: 上游全空的节点 PENDING → READY
        self._recompute_ready()

    # ── 只读面 ──────────────────────────────────────────────────────────
    def state(self, node_id: str) -> str:
        """某节点当前状态（未知节点 → ValueError）。"""
        if node_id not in self._states:
            raise ValueError(f"unknown node: {node_id}")
        return self._states[node_id]

    def states(self) -> Dict[str, str]:
        """全部节点状态快照（浅拷贝, 改它不影响机器）。"""
        return dict(self._states)

    def ready_nodes(self) -> List[str]:
        """当前可起跑节点（READY）, 保 DAG 拓扑序（上游在前）。"""
        return [i for i in self._nodes if self._states[i] == READY]

    def tickets(self) -> Dict[str, Dict[str, Any]]:
        """挂着的回炉单（node -> 单）。只含 NEEDS_REWORK 的节点。"""
        return {k: dict(v) for k, v in self._tickets.items()}

    def arbitrations(self) -> Dict[str, Dict[str, Any]]:
        """仲裁裁决台账（node -> 最近一次 verdict 的浅拷贝）。

        与生命周期态正交: 记录裁决不翻节点状态、不计迁移上限。
        返回浅拷贝, 调用方改它不影响机器。
        """
        return {k: dict(v) for k, v in self._arbitrations.items()}

    def budget_view(self) -> Dict[str, Any]:
        """全局预算视图（运行层同步进来的最近一帧, 浅拷贝）。

        空 dict = 运行层还没上报过（不是"预算为 0", 是"未知"）。
        """
        return dict(self._budget_view)

    def sync_budget_view(self, view: Any) -> None:
        """合并预算视图（只更新传入的键, 其余保留）。

        非 dict 输入直接忽略（不抛）—— 运行层上报字段可能缺失/类型不稳,
        预算看板是旁路信息, 绝不该因为它崩掉调度。
        """
        if not isinstance(view, dict):
            return
        self._budget_view.update(dict(view))

    def queued_nodes(self) -> List[str]:
        """当前因预算被挡在起跑线的节点（QUEUED）, 保 DAG 拓扑序。"""
        return [i for i in self._nodes if self._states[i] == QUEUED]

    # ── 协作角色（正交维度, 不污染节点状态迁移）────────────────────────
    def role(self, node_id: str) -> str:
        """节点当前协作角色（未知节点 → ValueError）。"""
        if node_id not in self._roles:
            raise ValueError(f"unknown node: {node_id}")
        return self._roles[node_id]

    def roles(self) -> Dict[str, str]:
        """全部节点角色快照（浅拷贝）。"""
        return dict(self._roles)

    def set_role(self, node_id: str, role: str) -> None:
        """切换节点协作角色。不调用 _mark_transition —— 角色是正交维度,
        不算一次状态迁移（仲裁中出现/复位不该耗尽迁移上限）。"""
        if node_id not in self._roles:
            raise ValueError(f"unknown node: {node_id}")
        if role not in _COLLAB_ROLES:
            raise ValueError(f"unknown role: {role}")
        self._roles[node_id] = role

    def is_terminal(self) -> bool:
        """全部节点进终态 → True（调度器可以收工）。"""
        return all(s in TERMINAL for s in self._states.values())

    def transition_count(self) -> int:
        return self._transition_count

    def node_ids(self) -> List[str]:
        return list(self._nodes)

    # ── 快照序列化 (纯逻辑, 不碰磁盘 — 磁盘 I/O 在 state_machine_snapshot.py) ──
    def to_dict(self) -> Dict[str, Any]:
        """导出可恢复快照（纯内存字典, 零磁盘 I/O）。

        含重建机器所需的全部内部态: DAG 图 / 各节点状态 / 回炉预算 / 挂单 /
        迁移计数 / 上限。payload 内的值原样保留（调用方保证 JSON 可序列化）。
        """
        return {
            "version": 1,
            "dag": {"nodes": list(self._nodes),
                    "up": {k: list(v) for k, v in self._up.items()},
                    "down": {k: list(v) for k, v in self._down.items()}},
            "states": dict(self._states),
            "budget": dict(self._budget),
            "tickets": {k: dict(v) for k, v in self._tickets.items()},
            "roles": dict(self._roles),
            "arbitrations": {k: dict(v) for k, v in self._arbitrations.items()},
            "budget_view": dict(self._budget_view),
            "default_budget": self._default_budget,
            "transition_count": self._transition_count,
            "max_transitions": self._max_transitions,
        }

    @classmethod
    def from_dict(cls, snap: Dict[str, Any]) -> "DAGStateMachine":
        """从快照恢复机器（纯内存, 零磁盘 I/O）。

        不重放事件 —— 直接还原内部态, 因此恢复后 transition_count 精确延续。
        缺字段容错: dag/states 缺失 → ValueError; 可选字段给默认值。
        """
        if not isinstance(snap, dict):
            raise ValueError("snapshot must be a dict")
        dag = snap.get("dag")
        states = snap.get("states")
        if not isinstance(dag, dict) or not isinstance(states, dict):
            raise ValueError("snapshot missing dag/states")
        # 关键: 必须把快照里的 up 还原成 depends 喂进 _parse_graph,
        # 否则恢复出的机器拓扑全空 → 后续 _recompute_ready/_cascade_skip 基于空图算错
        # (states 看着对, 但下游级联/就绪判断全错)。nodes 保序, depends 由 up 重建。
        snap_nodes = list(dag.get("nodes") or [])
        snap_up = dag.get("up") or {}
        rebuild_nodes = []
        for nid in snap_nodes:
            deps = [u for u in (snap_up.get(nid) or []) if u in snap_nodes]
            rebuild_nodes.append({"label": nid, "depends": deps})
        obj = cls({"nodes": rebuild_nodes},
                  default_rework_budget=int(snap.get("default_budget", 1) or 1),
                  max_transitions=int(snap.get("max_transitions", 0) or 0))
        known = set(obj._states)
        obj._states = {k: v for k, v in states.items() if k in known}
        for k in known:
            obj._states.setdefault(k, PENDING)
        obj._budget = {k: int(v) for k, v in (snap.get("budget") or {}).items() if k in known}
        for k in known:
            obj._budget.setdefault(k, obj._default_budget)
        obj._tickets = {k: dict(v) for k, v in (snap.get("tickets") or {}).items() if k in known}
        # 角色兼容旧快照: 无 roles 字段 → 全执行者（保持 version=1 不拒收旧快照）
        _roles = {k: v for k, v in (snap.get("roles") or {}).items()
                  if k in known and v in _COLLAB_ROLES}
        for k in known:
            _roles.setdefault(k, ROLE_EXECUTOR)
        obj._roles = _roles
        # 第三期⑤/⑦ 兼容旧快照: 无 arbitrations/budget_view 字段 → 空台账/空视图
        obj._arbitrations = {k: dict(v) for k, v in (snap.get("arbitrations") or {}).items()
                             if k in known}
        _bv = snap.get("budget_view")
        obj._budget_view = dict(_bv) if isinstance(_bv, dict) else {}
        obj._transition_count = int(snap.get("transition_count", 0) or 0)
        return obj

    # ── 起跑 ────────────────────────────────────────────────────────────
    def start(self, nodes: Optional[List[str]] = None) -> List[str]:
        """起跑一批节点 → 返回「现在可起跑节点列表」。

        nodes=None: 把当前全部 READY 起跑（开局第一波 / 每波推进）。
        nodes=[...]: 只起指定节点（须 READY/PENDING/NEEDS_REWORK）。
        起跑后重算就绪 + 级联跳过, 返回新的可起跑列表。
        """
        targets = list(nodes) if nodes is not None else self.ready_nodes()
        for nid in targets:
            if nid not in self._states:
                # JS 自由脚本不预声明 $dag 节点：start 对未知节点也自注册
                #（与 transition 语义一致，避免两处行为不一致）。
                self._states[nid] = PENDING
                self._up[nid] = []
                self._down[nid] = []
                self._budget[nid] = self._default_budget
                self._roles[nid] = ROLE_EXECUTOR
                self._nodes.append(nid)
            cur = self._states[nid]
            if cur in TERMINAL:
                raise ValueError(f"cannot start terminal node: {nid} ({cur})")
            if cur in (PENDING, READY, NEEDS_REWORK):
                self._mark_transition()
                self._states[nid] = RUNNING
        # 起跑可能让别处就绪 / 级联 —— 统一重算
        self._recompute_ready()
        self._cascade_skip()
        return self.ready_nodes()

    # ── 事件迁移 ────────────────────────────────────────────────────────
    def transition(self, event: DAGEvent) -> List[str]:
        """喂一个事件 → 迁移 → 返回「现在可起跑节点列表」（bug② 统一返回语义）。

        调用方要回炉单 / 节点态, 读 tickets() / state(), 不靠返回值猜。
        """
        kind = event.kind
        nid = event.node_id
        if nid not in self._states:
            # JS workflows may not pre-declare all nodes via $dag(); nodes
            # self-register on first state transition instead of erroring.
            # (2026-11-19: prevents "unknown node" ValueError for freely-run
            # JS scripts that call agent() without a $dag() wrapper.)
            self._states[nid] = PENDING
            self._up[nid] = []
            self._down[nid] = []
            self._budget[nid] = self._default_budget
            self._roles[nid] = ROLE_EXECUTOR
            self._nodes.append(nid)

        # 终态粘性 (幂等): 已进终态的节点再收到 done/failed/checker/rework 事件
        # 一律 no-op —— 重复投递 / 回放不翻终态、不崩 (守卫「终态幂等」)。
        if kind in (EV_NODE_DONE, EV_NODE_FAILED, EV_CHECKER_FAIL, EV_REWORK_DONE) \
                and self._states[nid] in TERMINAL:
            return self.ready_nodes()

        if kind == EV_START:
            # 终态粘性: 死的节点(DONE/FAILED/SKIPPED)不会被 start 复活(no-op)
            if self._states[nid] in TERMINAL:
                return self.ready_nodes()
            self._mark_transition()
            self._states[nid] = RUNNING

        elif kind == EV_NODE_DONE:
            self._mark_transition()
            self._states[nid] = DONE
            self._tickets.pop(nid, None)
            self._recompute_ready()
            self._cascade_skip()

        elif kind == EV_NODE_FAILED:
            self._mark_transition()
            self._states[nid] = FAILED
            self._tickets.pop(nid, None)
            self._cascade_skip()

        elif kind == EV_CHECKER_FAIL:
            # checker 未过: 看回炉预算。还有 → 定点回炉（NEEDS_REWORK + 挂单）;
            # 用尽 → FAILED + 下游级联 SKIPPED。
            self._mark_transition()
            left = self._budget.get(nid, 0)
            if left > 0:
                self._budget[nid] = left - 1
                self._states[nid] = NEEDS_REWORK
                # 挂单: 只记回炉信息, 不碰其它节点（定点回炉, 非整条重派）
                # 第三期③: 失败分类/重派策略落到单子顶层, 供调度/审计直读;
                # 老 payload 无分类字段 → 默认 unknown/rework（向后兼容）。
                _pl = dict(event.payload or {})
                self._tickets[nid] = {
                    "node": nid,
                    "budget_left": left - 1,
                    "reason": "checker_fail",
                    "failure_class": _pl.get("failure_class") or "unknown",
                    "strategy": _pl.get("strategy") or "rework",
                    "payload": _pl,
                }
            else:
                self._states[nid] = FAILED
                self._tickets.pop(nid, None)
                self._cascade_skip()

        elif kind == EV_REWORK_DONE:
            # 定点回炉完成: NEEDS_REWORK → DONE（预算不动, 单撤掉）
            self._mark_transition()
            if self._states[nid] not in (NEEDS_REWORK, RUNNING):
                raise ValueError(
                    f"rework_done on {nid} in state {self._states[nid]} "
                    f"(须 NEEDS_REWORK/RUNNING)"
                )
            self._states[nid] = DONE
            self._tickets.pop(nid, None)
            self._recompute_ready()
            self._cascade_skip()

        elif kind == EV_PEER_MESSAGE:
            # 对等消息到达: 唤醒 AWAITING_PEER → READY（standby 不死, 可被唤醒）
            self._mark_transition()
            if self._states[nid] != AWAITING_PEER:
                raise ValueError(
                    f"peer_message on {nid} in state {self._states[nid]} "
                    f"(须 AWAITING_PEER)"
                )
            self._states[nid] = READY
            self._recompute_ready()

        elif kind == EV_AWAIT_PEERS:
            # 已知 bug①（B7 任务书）: 节点 start() 后实际是 RUNNING, 旧实现只认
            # DONE/READY → 现允许 RUNNING/DONE/READY → AWAITING_PEER（standby 等对等）。
            self._mark_transition()
            cur = self._states[nid]
            if cur not in (RUNNING, READY, DONE):
                raise ValueError(
                    f"await_peers on {nid} in state {cur} "
                    f"(须 RUNNING/READY/DONE)"
                )
            self._states[nid] = AWAITING_PEER

        elif kind == EV_VERIFIED:
            # 验收证据门通过: DONE → VERIFIED。只允许 DONE 升级（做完了才能验过）;
            # VERIFIED 幂等（重复验收 no-op）, 其它态拒绝（防跳步把未完成的标记为验过）。
            cur = self._states[nid]
            if cur == VERIFIED:
                return self.ready_nodes()
            if cur != DONE:
                raise ValueError(
                    f"verified on {nid} in state {cur} (须 DONE)"
                )
            self._mark_transition()
            self._states[nid] = VERIFIED

        elif kind == EV_ARBITRATED:
            # 第三期⑤: 仲裁裁决回写 —— 纯记录, 不翻生命周期态、不计迁移上限
            # （正交性: 仲裁常发生在节点已 FAILED 的终局, 终态粘性不拦它）。
            self._arbitrations[nid] = dict(event.payload or {})

        elif kind == EV_BUDGET_BLOCK:
            # 第三期⑦: 预算耗尽把节点挡在起跑线 —— 旁路记账, 不计迁移上限。
            # 只动 READY/PENDING（在飞 RUNNING 已在跑不能撤, 终态不翻）。
            cur = self._states[nid]
            if cur in (READY, PENDING):
                self._states[nid] = QUEUED
            self.sync_budget_view(event.payload or {})

        elif kind == EV_BUDGET_RELEASE:
            # 第三期⑦: 预算恢复放行 —— QUEUED → READY。幂等（非 QUEUED 不动）。
            if self._states[nid] == QUEUED:
                self._states[nid] = READY

        else:
            raise ValueError(f"unknown event kind: {kind}")

        # 统一返回语义（bug②）: 任何事件都返回「现在可起跑节点列表」
        return self.ready_nodes()

    # ── 内部: 迁移计数 + 就绪重算 + 级联跳过 ──────────────────────────
    def _mark_transition(self) -> None:
        self._transition_count += 1
        if self._max_transitions > 0 and self._transition_count > self._max_transitions:
            raise RuntimeError(
                f"DAGStateMachine: 迁移次数 {self._transition_count} 超上限 "
                f"{self._max_transitions}（疑似事件回放死循环）"
            )

    def _recompute_ready(self) -> None:
        """上游全 DONE 的 PENDING → READY。"""
        for nid in self._nodes:
            if self._states[nid] != PENDING:
                continue
            ups = self._up.get(nid, [])
            if all(self._states.get(u) == DONE for u in ups):
                self._states[nid] = READY

    def _cascade_skip(self) -> None:
        """上游有 FAILED/SKIPPED 的下游活节点 → 级联 SKIPPED（不动 RUNNING/DONE）。

        迭代到不动点（一条链上游挂 → 整条下游全跳）。RUNNING 节点不级联（已在跑,
        让编排层决定）; DONE 节点终态不翻。
        """
        changed = True
        while changed:
            changed = False
            for nid in self._nodes:
                cur = self._states[nid]
                if cur not in _LIVE:
                    continue
                ups = self._up.get(nid, [])
                if any(self._states.get(u) in (FAILED, SKIPPED) for u in ups):
                    self._states[nid] = SKIPPED
                    self._tickets.pop(nid, None)
                    changed = True


# ── 集成钩子（默认关, 负向对照: 不设 env 时全部 no-op 返回 None）────────
# orchestrator._execute_agent 节点结束 / checker 失败处调用这些 ——
# XIAOLEI_DAG_STATE_MACHINE=1 才真接线; 默认/0 直接 return None, 走老路径。

_ACTIVE_MACHINE: Optional[DAGStateMachine] = None


class DAGEventBroadcaster:
    """状态机事件广播器（单例）。

    状态机钩子是纯同步调用，可能在非事件循环线程触发；WebSocket 订阅者
    是 async 回调。广播器在同步线程安全地维护订阅者集合，将 async 回调
    通过 run_coroutine_threadsafe 调度到捕获的事件循环上，避免在状态机
    中引入 async/await 依赖。
    """

    def __init__(self) -> None:
        self._subscribers: set[Callable[[DAGEvent], None]] = set()
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    def subscribe(self, callback: Callable[[DAGEvent], None]) -> None:
        with self._lock:
            self._subscribers.add(callback)
            if self._loop is None:
                try:
                    self._loop = asyncio.get_running_loop()
                except RuntimeError:
                    # 无运行中的事件循环（同步上下文订阅），稍在 broadcast 时再解析
                    pass

    def unsubscribe(self, callback: Callable[[DAGEvent], None]) -> None:
        with self._lock:
            self._subscribers.discard(callback)

    def broadcast(self, event: DAGEvent) -> None:
        with self._lock:
            subs = list(self._subscribers)
            loop = self._loop
        if not subs:
            return
        for cb in subs:
            if asyncio.iscoroutinefunction(cb):
                if loop is None:
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        continue  # 无事件循环，无法投递 async 回调
                asyncio.run_coroutine_threadsafe(cb(event), loop)
            else:
                cb(event)


# 单例广播器，extensions / session_adapter 挂载 WebSocket 订阅者。
broadcaster = DAGEventBroadcaster()


def dag_state_machine_enabled() -> bool:
    """env 门控: XIAOLEI_DAG_STATE_MACHINE=1/true/on 才启用（默认关）。"""
    raw = os.environ.get("XIAOLEI_DAG_STATE_MACHINE", "")
    return str(raw).strip().lower() in ("1", "true", "on", "yes")


def _resolve_hook_label(label: Any) -> str:
    """把钩子的运行时 label 解析成 DAG 节点名（别名优先，中文节点名合法）。

    JS workflow 的 $dag 用节点名建图（"总体设计"/"引擎模块"/"集成"），而
    agent(opts.label) 是英文展示名（designer/engine/integrator/...）。本状态机
    的节点集来自 $dag，钩子若直接拿 agent label 会 self-register 一批英文节点：
    快照节点翻倍、中文节点卡 running、transition_count 虚高、无终态。

    解析口径：roster.aliases 表（designer → 总体设计），命中换成节点名；无匹配
    或活动 DAG 缺失 → 原样返回，兼容非 DAG 场景的自注册老行为。
    门控关 → 原样返回，保证 XIAOLEI_DAG_STATE_MACHINE 默认关时行为零变化。
    """
    text = str(label or "").strip()
    if not text or not dag_state_machine_enabled():
        return text
    try:
        from .roster import get_active_dag, resolve_label
        return resolve_label(get_active_dag(), text)
    except Exception:
        return text  # 解析永不阻断状态机钩子


def set_dag_state_machine(sm: Optional[DAGStateMachine]) -> None:
    """登记本 run 的状态机实例（js_workflow / 编排驱动层在建机后调用）。"""
    global _ACTIVE_MACHINE
    _ACTIVE_MACHINE = sm


def get_dag_state_machine() -> Optional[DAGStateMachine]:
    return _ACTIVE_MACHINE


def reset_dag_state_machine() -> None:
    """清空（run 结束 / 测试复位）。"""
    global _ACTIVE_MACHINE
    _ACTIVE_MACHINE = None


def _fire(event: DAGEvent) -> Optional[List[str]]:
    """门控 + 取机 + 迁移。未启用 / 无机器 → None（调用方据此走老路径）。"""
    if not dag_state_machine_enabled():
        return None
    sm = _ACTIVE_MACHINE
    if sm is None:
        return None
    return sm.transition(event)


def hook_node_start(label: str) -> Optional[List[str]]:
    """节点起跑：PENDING/READY/NEEDS_REWORK → RUNNING。

    在 orchestrator._execute_agent 里 agent 真正起跑前调用，让前端监控页
    能把节点标成「运行中」。门控关/无机 → None，零副作用。
    """
    event = DAGEvent(EV_START, _resolve_hook_label(label))
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_node_done(label: str) -> Optional[List[str]]:
    event = DAGEvent(EV_NODE_DONE, _resolve_hook_label(label))
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_node_failed(label: str) -> Optional[List[str]]:
    event = DAGEvent(EV_NODE_FAILED, _resolve_hook_label(label))
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_checker_fail(label: str, payload: Optional[Dict[str, Any]] = None) -> Optional[List[str]]:
    event = DAGEvent(EV_CHECKER_FAIL, _resolve_hook_label(label), payload or {})
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_await_peers(label: str) -> Optional[List[str]]:
    event = DAGEvent(EV_AWAIT_PEERS, _resolve_hook_label(label))
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_peer_message(label: str, payload: Optional[Dict[str, Any]] = None) -> Optional[List[str]]:
    event = DAGEvent(EV_PEER_MESSAGE, _resolve_hook_label(label), payload or {})
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_rework_done(label: str) -> Optional[List[str]]:
    event = DAGEvent(EV_REWORK_DONE, _resolve_hook_label(label))
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_verified(label: str, payload: Optional[Dict[str, Any]] = None) -> Optional[List[str]]:
    """验收证据门通过后升级节点 DONE → VERIFIED（可选接线, 不改默认流程）。"""
    event = DAGEvent(EV_VERIFIED, _resolve_hook_label(label), payload or {})
    result = _fire(event)
    broadcaster.broadcast(event)
    return result


def hook_set_role(label: str, role: str) -> bool:
    """切换节点协作角色（正交维度, 不算状态迁移）。门控关/无机 → False 无副作用。"""
    if not dag_state_machine_enabled():
        return False
    sm = _ACTIVE_MACHINE
    if sm is None:
        return False
    try:
        sm.set_role(_resolve_hook_label(label), role)
        return True
    except (ValueError, KeyError):
        return False


def hook_arbitrated(label: str, verdict: Optional[Dict[str, Any]] = None) -> bool:
    """把仲裁裁决回写成状态机台账（第三期⑤）。门控关/无机/未知节点 → False 无副作用。

    与生命周期态正交: 只记台账, 不翻节点状态、不计迁移上限。
    """
    if not dag_state_machine_enabled():
        return False
    sm = _ACTIVE_MACHINE
    if sm is None:
        return False
    if not isinstance(verdict, dict):
        return False
    label = _resolve_hook_label(label)
    if label not in sm._states:
        return False  # 未知节点 → False (文档契约)
    try:
        event = DAGEvent(EV_ARBITRATED, label, dict(verdict))
        sm.transition(event)
        broadcaster.broadcast(event)
        return True
    except (ValueError, KeyError):
        return False


def hook_budget_block(label: str, view: Optional[Dict[str, Any]] = None) -> bool:
    """预算耗尽: 把节点挡在起跑线（第三期⑦）。门控关/无机/未知节点 → False。

    顺带把运行层预算视图同步进状态机（看板可读）。
    """
    if not dag_state_machine_enabled():
        return False
    sm = _ACTIVE_MACHINE
    if sm is None:
        return False
    label = _resolve_hook_label(label)
    if label not in sm._states:
        return False  # 未知节点 → False (文档契约)
    try:
        event = DAGEvent(EV_BUDGET_BLOCK, label, dict(view or {}))
        sm.transition(event)
        broadcaster.broadcast(event)
        return True
    except (ValueError, KeyError):
        return False


def hook_budget_release(label: str) -> bool:
    """预算恢复: 放行被挡节点 QUEUED → READY（第三期⑦）。幂等, 门控关 → False。"""
    if not dag_state_machine_enabled():
        return False
    sm = _ACTIVE_MACHINE
    if sm is None:
        return False
    label = _resolve_hook_label(label)
    if label not in sm._states:
        return False  # 未知节点 → False (文档契约)
    try:
        event = DAGEvent(EV_BUDGET_RELEASE, label)
        sm.transition(event)
        broadcaster.broadcast(event)
        return True
    except (ValueError, KeyError):
        return False


def hook_sync_budget_view(view: Optional[Dict[str, Any]] = None) -> bool:
    """只同步预算视图（不翻任何节点状态）。门控关/无机 → False。"""
    if not dag_state_machine_enabled():
        return False
    sm = _ACTIVE_MACHINE
    if sm is None:
        return False
    if not isinstance(view, dict):
        return False
    try:
        sm.sync_budget_view(view)
        return True
    except (ValueError, KeyError):
        return False


def build_and_arm(dag: Any, default_rework_budget: int = 1,
                  max_transitions: int = 0,
                  roles: Optional[Dict[str, str]] = None) -> Optional[DAGStateMachine]:
    """从 DAG 建机并登记为活动实例（编排驱动层开局调用）。

    门控关 → 返回 None 且不登记（负向: 默认完全不影响 orchestrator）。
    roles: 节点初始协作角色（roster role 映射而来, 可选）。
    """
    if not dag_state_machine_enabled():
        return None
    sm = DAGStateMachine(dag, default_rework_budget=default_rework_budget,
                         max_transitions=max_transitions, roles=roles)
    set_dag_state_machine(sm)
    return sm


__all__ = [
    "PENDING", "READY", "RUNNING", "AWAITING_PEER", "NEEDS_REWORK",
    "DONE", "VERIFIED", "FAILED", "SKIPPED", "QUEUED", "TERMINAL",
    "EV_START", "EV_NODE_DONE", "EV_NODE_FAILED", "EV_CHECKER_FAIL",
    "EV_REWORK_DONE", "EV_PEER_MESSAGE", "EV_AWAIT_PEERS", "EV_VERIFIED",
    "EV_ARBITRATED", "EV_BUDGET_BLOCK", "EV_BUDGET_RELEASE",
    "ROLE_EXECUTOR", "ROLE_COORDINATOR", "ROLE_AWAIT_DECISION", "ROLE_ARBITRATING",
    "DAGEvent", "DAGStateMachine", "DAGEventBroadcaster", "broadcaster",
    "dag_state_machine_enabled", "set_dag_state_machine", "get_dag_state_machine",
    "reset_dag_state_machine", "build_and_arm",
    "hook_node_start", "hook_node_done", "hook_node_failed", "hook_checker_fail",
    "hook_await_peers", "hook_peer_message", "hook_rework_done", "hook_verified",
    "hook_set_role", "hook_arbitrated",
    "hook_budget_block", "hook_budget_release", "hook_sync_budget_view",
]