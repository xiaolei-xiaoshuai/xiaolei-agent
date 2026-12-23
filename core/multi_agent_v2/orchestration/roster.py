"""B3 开局花名册 (docs/TECH_SPEC_sharedbus_comm.md 板块 B3, 2026-11-05)

设计基线（TECH_SPEC T3「开局花名册广播」+ B3 任务书）:
  编排 run 起跑时, 每个节点该知道:
    1. 本 run 有哪些协作 agent (node_label/role);
    2. 每个节点该跟谁通信 — 按 DAG 依赖边 + 产出/输入契约 (上游 = 输入契约源,
       下游 = 产出消费方);
    3. 通信方式: query_peers 工具查对方操作账本 (T1/T2) / followup_task 插话 /
       standby 唤醒 (T5, XIAOLEI_AGENT_STANDBY=on 时)。

改动 (最小侵入, 单 commit):
  - 本模块: build_roster(dag, ...) -> str 生成开局花名册文本 (全局);
    roster_slice(dag, node_label, ...) -> str 生成**与本节点相关的邻接切片**
    (token 有界 — 只注入直接上游 + 直接下游 + 本节点自己, 非邻接不进 prompt)。
  - orchestrator._execute_agent 节点起跑前: 读 get_active_dag() →
    roster_slice 注入 prompt (单节点 / 无对局 → 空串, 不刷 token)。
  - js_workflow.run() / _handle_ipc agent 分支: 静态提取本次 run 的 DAG
    (Python 看不到 Node 侧 $dag 建图) 并 set_active_dag。

数据源 (编排 DAG 的节点定义):
  dag = {"nodes": [ {"label": ..., "role": ..., "depends": [...],
                     "aliases": ["agent_label", ...]}, ...],
         "edges": [ {"from": ..., "to": ...}, ... ]}
  依赖边优先取 nodes[].depends; edges 兜底补全 (from→to 表「from 产出被 to 消费」,
  即 to 的上游是 from)。nodes/edges 都缺 → 无对局, 返回空串。
  aliases = agent 的展示 label (与节点 key 常不同, 见 _alias_map)。

token 有界 (env XIAOLEI_ROSTER_MAX_CHARS, 默认 1200, 0 = 关截断):
  超限直接截断并在尾部标「…(花名册已按 token 上限截断)」, 让下游知道不全。
"""

import os
import threading
from typing import Any, Dict, List, Optional

# 花名册默认上限 (字符): 单节点起跑 prompt 已含任务正文 + workflow_context,
# 花名册是有界附加段, 默认 1200 字符 (~300 token) 够 8 个节点的邻接切片。
_DEFAULT_ROSTER_MAX_CHARS = 1200


def _roster_max_chars() -> int:
    """花名册有界上限 (字符)。<=0 = 不截断 (调试用, 生产默认 1200)。"""
    try:
        return int(os.environ.get("XIAOLEI_ROSTER_MAX_CHARS", str(_DEFAULT_ROSTER_MAX_CHARS)))
    except (TypeError, ValueError):
        return _DEFAULT_ROSTER_MAX_CHARS


def _node_label(node: Any) -> str:
    """节点 label (dict 取 label/name; 裸 str 原样返回)。空 → ''。"""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, dict):
        return str(node.get("label") or node.get("name") or "").strip()
    return ""


def _node_role(node: Any) -> str:
    """节点 role (dict 取 role; 裸 str 无 role → '')。"""
    if isinstance(node, dict):
        return str(node.get("role") or "").strip()
    return ""


def _node_depends(node: Any) -> List[str]:
    """节点声明的依赖 (dict 的 depends/deps; 裸 str 无 → [])。"""
    if isinstance(node, dict):
        raw = node.get("depends") if node.get("depends") is not None else node.get("deps")
        if raw is None:
            return []
        if isinstance(raw, (list, tuple)):
            return [str(x).strip() for x in raw if str(x).strip()]
        return [str(raw).strip()] if str(raw).strip() else []
    return []


def _dedupe(seq: List[str]) -> List[str]:
    """保序去重 (花名册里同一 label 不重复列)。"""
    seen = set()
    out = []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _dag_nodes(dag: Any) -> List[str]:
    """从 dag 提取全部 node_label (保留出现序)。nodes 缺 → 从 edges 兜底。"""
    if not isinstance(dag, dict):
        return []
    nodes = dag.get("nodes")
    labels: List[str] = []
    if isinstance(nodes, (list, tuple)):
        for n in nodes:
            lb = _node_label(n)
            if lb and lb not in labels:
                labels.append(lb)
    if labels:
        return labels
    # edges 兜底: 收齐 from/to 端点 (去重保序)
    edges = dag.get("edges")
    if isinstance(edges, (list, tuple)):
        for e in edges:
            for k in ("from", "to"):
                if isinstance(e, dict):
                    v = str(e.get(k) or "").strip()
                    if v and v not in labels:
                        labels.append(v)
    return labels


def _dag_edges(dag: Any) -> List[Dict[str, str]]:
    """归一化依赖边: [{"from": 上游, "to": 下游}]。

    优先 nodes[].depends (显式声明); edges (from→to) 补全没被 declares 覆盖的边。
    """
    edges: List[Dict[str, str]] = []
    seen_pairs = set()
    if isinstance(dag, dict):
        # nodes[].depends
        nodes = dag.get("nodes")
        if isinstance(nodes, (list, tuple)):
            for n in nodes:
                lb = _node_label(n)
                if not lb:
                    continue
                for dep in _node_depends(n):
                    if dep and dep != lb:
                        key = (dep, lb)
                        if key not in seen_pairs:
                            seen_pairs.add(key)
                            edges.append({"from": dep, "to": lb})
        # edges 兜底补全
        raw_edges = dag.get("edges")
        if isinstance(raw_edges, (list, tuple)):
            for e in raw_edges:
                if not isinstance(e, dict):
                    continue
                f = str(e.get("from") or "").strip()
                t = str(e.get("to") or "").strip()
                if f and t and f != t and (f, t) not in seen_pairs:
                    seen_pairs.add((f, t))
                    edges.append({"from": f, "to": t})
    return edges


def _role_map(dag: Any) -> Dict[str, str]:
    """label → role (nodes[] 里有的才填, 没有的空串)。"""
    m: Dict[str, str] = {}
    if isinstance(dag, dict):
        nodes = dag.get("nodes")
        if isinstance(nodes, (list, tuple)):
            for n in nodes:
                lb = _node_label(n)
                if lb:
                    m[lb] = _node_role(n)
    return m


def _node_aliases(node: Any) -> List[str]:
    """节点别名 (agent 的展示 label 等, 与节点 key 不同名)。缺省 → []。"""
    if isinstance(node, dict):
        raw = node.get("aliases")
        if raw is None:
            raw = node.get("labels")
        if isinstance(raw, (list, tuple)):
            return [str(x).strip() for x in raw if str(x).strip()]
        if isinstance(raw, str) and raw.strip():
            return [raw.strip()]
    return []


def _alias_map(dag: Any) -> Dict[str, str]:
    """别名 → 节点 key 的解析表 (节点 key 映射到自身, 保证幂等)。

    为什么要别名: workflow 契约里 `$dag` 的 depends 只能写**节点 key**, 而
    `agent({label})` 的 label 只是展示名, 两者常不同 (节点 `架构设计:` +
    `label: "arch_design"`)。`_execute_agent` 拿到的却是 label —— 不做解析
    就永远是「查无此节点」→ 花名册静默空转 (真机最常见的形态)。
    """
    m: Dict[str, str] = {}
    if isinstance(dag, dict):
        nodes = dag.get("nodes")
        if isinstance(nodes, (list, tuple)):
            for n in nodes:
                key = _node_label(n)
                if not key:
                    continue
                m.setdefault(key, key)
                for a in _node_aliases(n):
                    if a and a not in m:
                        m[a] = key
    return m


def _resolve_label(dag: Any, label: str) -> str:
    """把 agent 的 label 解析成 DAG 节点 key (找不到 → 原样返回)。"""
    return _alias_map(dag).get(label, label)


def resolve_label(dag: Any, label: str) -> str:
    """公开的别名解析：把 agent 的运行时 label 解析成 DAG 节点 key。

    工作流契约里 $dag 的 depends 只能写节点 key，而 agent({label}) 的 label
    只是展示名，两者常不同（节点 key "arch" + label "架构设计"）。
     orchestrator._execute_agent 调用此函数把运行时 label 映射到 DAG 节点 key，
    避免状态机因标签不一致而自注册重复节点，导致监控页出现重复/错位节点。

    找不到别名时原样返回 label，安全降级。
    """
    return _resolve_label(dag, label)


def _neighbors(dag: Any, label: str) -> Dict[str, List[str]]:
    """某节点的邻接切片: 直接上游 (输入契约源) + 直接下游 (产出消费方)。"""
    edges = _dag_edges(dag)
    upstream = _dedupe([e["from"] for e in edges if e["to"] == label])
    downstream = _dedupe([e["to"] for e in edges if e["from"] == label])
    return {"upstream": upstream, "downstream": downstream, "self": label}


def _comm_hints() -> str:
    """通信方式说明 (单一来源, T2 query_peers + followup_task + T5 standby + B6 主席)。

    standby 提示受 env XIAOLEI_AGENT_STANDBY 门控 (与 orchestrator.agent_standby_enabled
    同口径): 默认 auto/off 不打 standby 提示 (功能没开不该在 prompt 里许诺)。
    B6 (T6): 每节点 prompt 都带对等直连边界 —— 主 agent 降主席, 平时不中转述;
    下游要上游成果直接 query_peers / followup_task, 不经主 agent。
    """
    try:
        from core.multi_agent_v2.orchestration.orchestrator import agent_standby_enabled
        standby_on = agent_standby_enabled()
    except Exception:
        standby_on = False
    lines = [
        "- query_peers(agent_id=..., node_label=..., op=...): 查其它节点的操作账本 "
        "(写了哪些文件/暴露哪些接口/做了什么), 消息为主、查为兜底。",
        "- followup_task: 给后台子代理插话追加任务 (节点还在跑时插话)。",
        "- 对等直连: 需要上游节点成果 → 直接 query_peers / followup_task, "
        "不经主 agent 中转述。主 agent(主席) 只出场三处: verifier 终局门禁 + "
        "回复用户 + 对等卡死时升级 LLM 仲裁 (平时不插手消息)。",
    ]
    if standby_on:
        lines.append("- standby 唤醒: 已完成的节点保留实例 (T5), 可被消息唤醒复用续跑。")
    return "\n".join(lines)


def _entry_line(label: str, role: str, status: str = "") -> str:
    """花名册单行: label + role (+ status 可选)。"""
    parts = [label]
    if role:
        parts.append(f"({role})")
    if status:
        parts.append(f"[{status}]")
    return " ".join(parts)


def roster_slice(
    dag: Any,
    node_label: str,
    max_chars: Optional[int] = None,
) -> str:
    """B3: 生成与本节点相关的**邻接切片** (token 有界, 注入起跑 prompt 用)。

    只含: 本节点 + 直接上游 (输入契约源) + 直接下游 (产出消费方) + 通信方式说明。
    非邻接节点**不注入** (全局花名册走 build_roster, 本函数是 per-node 切片)。

    Args:
        dag: 编排 DAG 定义 dict (nodes + edges), 见模块头。
        node_label: 当前节点的 label (节点 key 或其 agent label 别名均可)。
        max_chars: 有界上限 (缺省读 env XIAOLEI_ROSTER_MAX_CHARS, 默认 1200)。

    Returns:
        花名册切片文本; 单节点/无对局 (邻接为空且本节点也无) → 空串 (不刷 token)。
    """
    node_label = str(node_label or "").strip()
    if not node_label:
        return ""
    if max_chars is None:
        max_chars = _roster_max_chars()

    # label → 节点 key (agent 的 label 与 $dag 节点 key 常不同, 见 _alias_map)
    node_label = _resolve_label(dag, node_label)
    neighbors = _neighbors(dag, node_label)
    upstream, downstream = neighbors["upstream"], neighbors["downstream"]
    if not upstream and not downstream:
        return ""  # 无对局 (孤立节点) → 不注入, 不刷 token

    roles = _role_map(dag)
    max_chars = int(max_chars) if max_chars else 0

    parts: List[str] = []
    # 本节点
    self_role = roles.get(node_label, "")
    parts.append(f"## 协作花名册（本 run 节点，只列与「{node_label}」直接相关的）")
    parts.append(f"- 你: {_entry_line(node_label, self_role, '当前节点')}")
    # 直接上游 (输入契约源: 它们的产出是本节点输入)
    if upstream:
        _lines = [
            f"  - {_entry_line(u, roles.get(u, ''))} (你的输入来源, 产出将喂给你)"
            for u in upstream
        ]
        parts.append("直接上游（输入契约源）:\n" + "\n".join(_lines))
    # 直接下游 (产出消费方: 本节点产出将喂给它们)
    if downstream:
        _lines = [
            f"  - {_entry_line(d, roles.get(d, ''))} (你的产出去向, 将消费你的输出)"
            for d in downstream
        ]
        parts.append("直接下游（产出消费方）:\n" + "\n".join(_lines))
    # 通信方式
    parts.append("通信方式:\n" + _comm_hints())

    text = "\n".join(parts)
    return _wrap_bounded(text, max_chars)


def build_roster(
    dag: Any,
    max_chars: Optional[int] = None,
) -> str:
    """B3: 生成**开局全局花名册**文本 (本 run 全部协作 agent + 通信方式)。

    全量版用于编排开局广播 (T3 全局花名册); per-node 注入走 roster_slice
    (邻接切片, token 有界)。

    Args:
        dag: 编排 DAG 定义 dict (nodes + edges), 见模块头。
        max_chars: 有界上限 (缺省读 env XIAOLEI_ROSTER_MAX_CHARS, 默认 1200)。

    Returns:
        花名册文本; 无节点 (空 dag / 无对局) → 空串 (不刷 token)。
    """
    labels = _dedupe(_dag_nodes(dag))
    if len(labels) < 2:
        return ""  # 单节点 / 无对局 → 不注入
    if max_chars is None:
        max_chars = _roster_max_chars()

    roles = _role_map(dag)
    edges = _dag_edges(dag)
    max_chars = int(max_chars) if max_chars else 0

    parts: List[str] = []
    parts.append("## 协作花名册（本 run 全部协作节点）")
    # 全部 agent (label + role)
    _agent_lines: List[str] = []
    for lb in labels:
        role = roles.get(lb, "")
        # 该节点的上游/下游计数 (简要看邻接)
        _up = _dedupe([e["from"] for e in edges if e["to"] == lb])
        _dn = _dedupe([e["to"] for e in edges if e["from"] == lb])
        adj = ""
        if _up or _dn:
            _bits = []
            if _up:
                _bits.append("输入来自 " + ", ".join(_up[:3]))
            if _dn:
                _bits.append("产出喂给 " + ", ".join(_dn[:3]))
            adj = "（" + "；".join(_bits) + "）"
        _agent_lines.append(f"- {_entry_line(lb, role)}{adj}")
    parts.append("\n".join(_agent_lines))
    # 通信方式
    parts.append("通信方式:\n" + _comm_hints())

    text = "\n".join(parts)
    return _wrap_bounded(text, max_chars)


# ── 花名册块标记 (与 completion_contract.strip_roster_block 单一口径) ──
# 有闭合标记的原因: 契约/自测门必须能把「通信说明」整块剥掉 —— 花名册里的
# 「写了哪些文件」「节点 label」不是本节点的交付要求 (对比 SharedBus 成果块
# 当年无闭合标记, 只能切到文末, 出过「上游成果冒充任务要求」的误判)。
_ROSTER_OPEN = "<协作花名册>"
_ROSTER_CLOSE = "</协作花名册>"
_TRUNC_NOTE = " …(花名册已按 token 上限截断)"


def _wrap_bounded(inner: str, max_chars: int) -> str:
    """加块标记 + token 有界截断 (截断发生在块内, 闭合标记必须保留)。

    max_chars 是**整块**上限 (含标记): 这样注入端算的 token 预算才准。
    截断标注自己也算长度, 因此实际可能超出不超过 40 字符 (可接受, 测试按此口径)。
    """
    max_chars = int(max_chars or 0)
    if max_chars > 0:
        budget = max_chars - len(_ROSTER_OPEN) - len(_ROSTER_CLOSE) - 2
        if budget < 0:
            budget = 0
        if len(inner) > budget:
            keep = max(0, budget - len(_TRUNC_NOTE))
            inner = inner[:keep] + _TRUNC_NOTE
    return f"{_ROSTER_OPEN}\n{inner}\n{_ROSTER_CLOSE}"


# ── B3: 当前 run 的 active DAG 注册 (per-run 单一来源) ──────────────────
# js_workflow.run() 入口把 DAG 定义 (nodes + edges) set 进来; 节点起跑时
# orchestrator._execute_agent 经 get_active_dag() 读 → roster_slice 注入。
# 用 threading.Lock + 模块级变量 (无 loop 绑定), 跨 asyncio.run 安全。
# 同一 run 内多个节点共享同一份 DAG 定义 (节点起跑是 run 内并发, 不嵌套 run)。

_active_dag: Optional[Dict[str, Any]] = None
_active_dag_lock = threading.Lock()


def set_active_dag(dag: Optional[Dict[str, Any]]) -> None:
    """js_workflow.run() 入口调用: 把本次 run 的 DAG 定义注册进来。

    dag = {"nodes": [...], "edges": [...]} (见模块头数据源说明)。
    传 None / 空 → 清掉 (无对局 run, 节点起跑不注入花名册)。
    """
    global _active_dag
    with _active_dag_lock:
        _active_dag = dag if (isinstance(dag, dict) and dag) else None


def get_active_dag() -> Optional[Dict[str, Any]]:
    """当前 run 的 DAG 定义 (无 → None, 节点起跑跳过花名册注入)。"""
    with _active_dag_lock:
        return _active_dag


__all__ = [
    "build_roster",
    "roster_slice",
    "set_active_dag",
    "get_active_dag",
    "resolve_label",
]
