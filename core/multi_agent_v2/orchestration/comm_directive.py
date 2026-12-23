"""B4 逐步通信指令 communicates_with (docs/TECH_SPEC_sharedbus_comm.md 板块 B4 / T4, 2026-11-05)

设计基线（TECH_SPEC T4「逐步通信指令」+ B4 任务书）:
  B3 花名册告诉每个节点「本 run 有谁」; 真机仍然「各写各的、接口零交集」——
  因为没人要求节点动工前**看**协作方的产出。B4 让 workflow 每个节点可声明:

      $dag({
        ui: {
          task: () => agent("...", { label: "ui" }),
          depends: ["engine"],
          communicates_with: ["engine", "renderer"],   // 可选, 不强制
        },
      })

  节点起跑时:
    - **声明了** communicates_with → 做 targeted 切片: 只查这些 peer 的
      SharedBus 操作账本条目 (写了哪些文件 / 暴露哪些接口) 注入 prompt,
      token 有界 (env XIAOLEI_COMM_MAX_CHARS, 默认 1000; 每 peer 最多取最近 6 条);
    - **没声明** → orchestrator 落回 B3 花名册注入 (默认行为零变化)。

数据源 (单一职责, 不重复实现):
  - workflow_contract.extract_communicates_with(script): 契约侧静态解析
    (字段可选/允许但不强制, 与产物文件名 label 门禁互不相干);
  - js_workflow._extract_dag_static: 静态 DAG 提取把 communicates_with 带进
    node dict (对象形态 + 数组形态共用 _node_meta);
  - SharedBus.query_ledger (T1): 每个 peer 的紧凑操作条目 (target 已截 200 字符)。

解耦: 本模块只吃「dag 定义 + 账本查询结果」, 不 import orchestrator,
不在导入期碰 SharedBus 单例 (bus 延迟到 build_comm_slice 内取, 测试可注入 ledger)。
"""

from typing import Any, Callable, Dict, List, Optional

# 有界上限 (字符): 单节点起跑 prompt 已含任务正文 + workflow_context,
# 通信切片是附加段。默认 1000 字符 (~250 token), 够 3 个 peer × 4 条操作。
_DEFAULT_COMM_MAX_CHARS = 1000
# 每个 peer 最多注入多少条 **最近** 操作 (账本按时间顺序追加, 取尾部)。
_PER_PEER_LIMIT = 6
# 单条 target 展示长度 (账本本身已截 200, 展示再收一层防刷屏)。
_TARGET_DISPLAY_MAX = 120
# 声明 peer 数上限 (超出靠字典序截断, 让下游知道不全)。
_MAX_PEERS = 12


def _comm_max_chars() -> int:
    """通信切片有界上限 (字符)。<=0 = 不截断 (调试用, 生产默认 1000)。"""
    import os

    try:
        return int(os.environ.get("XIAOLEI_COMM_MAX_CHARS", str(_DEFAULT_COMM_MAX_CHARS)))
    except (TypeError, ValueError):
        return _DEFAULT_COMM_MAX_CHARS


def _node_label(node: Any) -> str:
    """节点 label (dict 取 label/name; 裸 str 原样返回)。空 → ''。"""
    if isinstance(node, str):
        return node.strip()
    if isinstance(node, dict):
        return str(node.get("label") or node.get("name") or "").strip()
    return ""


def _node_role(node: Any) -> str:
    if isinstance(node, dict):
        return str(node.get("role") or "").strip()
    return ""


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


def _dag_nodes(dag: Any) -> List[Dict[str, Any]]:
    """dag → node dict 列表 (裸 str 包成 {"label": s})。"""
    if not isinstance(dag, dict):
        return []
    nodes = dag.get("nodes")
    out: List[Dict[str, Any]] = []
    if isinstance(nodes, (list, tuple)):
        for n in nodes:
            if isinstance(n, dict):
                if _node_label(n):
                    out.append(n)
            elif isinstance(n, str) and n.strip():
                out.append({"label": n.strip()})
    return out


def _find_node(dag: Any, label: str) -> Optional[Dict[str, Any]]:
    """按节点 key 或 agent label 别名找节点定义 (找不到 → None)。"""
    label = str(label or "").strip()
    if not label:
        return None
    nodes = _dag_nodes(dag)
    for n in nodes:
        if _node_label(n) == label:
            return n
    for n in nodes:
        if label in _node_aliases(n):
            return n
    return None


def _raw_targets(node: Optional[Dict[str, Any]]) -> List[str]:
    """节点 spec 里声明的 communicates_with 原样列表 (缺失 → [])。"""
    if not isinstance(node, dict):
        return []
    raw = node.get("communicates_with")
    if raw is None:
        raw = node.get("communicatesWith")
    if raw is None:
        raw = node.get("communicate_with")
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        vals = [str(x).strip() for x in raw]
    else:
        vals = [str(raw).strip()]
    return [v for v in vals if v]


def comm_targets(dag: Any, node_label: str) -> List[str]:
    """本节点声明的通信对象 (保序去重; 未声明 / 空声明 → [])。

    声明的 label 可以是 DAG 节点 key, 也可以是 agent label 别名 —— 原样返回,
    查账本时再由 `_peer_labels` 展开别名 (账本里 node_label 记的是 agent label)。
    自指 (声明自己) 被剔除, 避免把本节点尚未完成的操作当「协作方产出」注入。
    """
    self_label = str(node_label or "").strip()
    node = _find_node(dag, self_label)
    if node is None:
        return []
    self_keys = {_node_label(node)} | set(_node_aliases(node))
    out: List[str] = []
    for t in _raw_targets(node):
        if t in self_keys or t == self_label:
            continue
        if t not in out:
            out.append(t)
    return out[:_MAX_PEERS]


def has_comm_directive(dag: Any, node_label: str) -> bool:
    """节点是否声明了 communicates_with (有至少一个有效目标)。"""
    return bool(comm_targets(dag, node_label))


def _peer_labels(dag: Any, target: str) -> List[str]:
    """peer 的账本过滤 label 集合: 节点 key + 该节点全部别名 (agent label)。

    为什么要展开: 账本里 node_label 记的是编排节点 agent 的 label
    (orchestrator._execute_agent 的 label), 而 communicates_with 可能写节点 key。
    两者不同名时不展开就永远「查无此 peer」→ 切片静默空转 (花名册同款坑)。
    """
    labels = [str(target or "").strip()]
    node = _find_node(dag, target)
    if node is not None:
        labels.append(_node_label(node))
        labels.extend(_node_aliases(node))
    out: List[str] = []
    for x in labels:
        if x and x not in out:
            out.append(x)
    return out


def _peer_role(dag: Any, target: str) -> str:
    node = _find_node(dag, target)
    return _node_role(node) if node is not None else ""


def _default_ledger(labels: List[str], limit: int) -> List[Dict[str, Any]]:
    """默认账本查询: SharedBus 单例 (T1), 每个 label 精确匹配。

    延迟 import + 延迟取单例: 本模块导入期不碰 SharedBus (测试可注入 ledger,
    也避免循环 import: shared_bus 与本模块无依赖, 但保持纯函数边界)。
    """
    try:
        from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus

        bus = get_shared_bus()
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for lb in labels:
        try:
            out.extend(bus.query_ledger(node_label=lb, limit=limit))
        except Exception:
            continue
    return out


def _clean_text(text: Any, cap: int) -> str:
    """单行化 + 截断 (账本 target 可能是多行 shell 命令)。"""
    s = " ".join(str(text or "").split())
    return s[:cap] + ("…" if len(s) > cap else "")


def _format_entry(entry: Dict[str, Any]) -> str:
    """一条账本条目 → 紧凑单行 (op + target + exposed)。"""
    op = _clean_text(entry.get("op") or "op", 24)
    target = _clean_text(entry.get("target") or "", _TARGET_DISPLAY_MAX)
    line = f"  · {op} {target}".rstrip()
    exposed = entry.get("exposed") or []
    if isinstance(exposed, (list, tuple)) and exposed:
        _exp = ", ".join(str(x) for x in exposed[:8])
        line += f"（暴露: {_exp}）"
    return line


def _collect_entries(
    dag: Any,
    targets: List[str],
    ledger: Optional[Callable[[List[str], int], List[Dict[str, Any]]]],
) -> Dict[str, List[Dict[str, Any]]]:
    """每个目标 peer → 最近 N 条账本条目 (按 ts 排序, 去重)。"""
    query = ledger or _default_ledger
    out: Dict[str, List[Dict[str, Any]]] = {}
    for t in targets:
        labels = _peer_labels(dag, t)
        try:
            raw = query(labels, 200) or []
        except Exception:
            raw = []
        # 去重 (同一节点 key 与别名的两次查询会返回同一条)
        seen = set()
        entries: List[Dict[str, Any]] = []
        for e in raw:
            if not isinstance(e, dict):
                continue
            sig = (e.get("agent_id"), e.get("ts"), e.get("op"), e.get("target"))
            if sig in seen:
                continue
            seen.add(sig)
            entries.append(e)
        entries.sort(key=lambda e: float(e.get("ts") or 0), reverse=True)
        # 账本按时间追加, query_ledger 的 limit 截的是**最早** N 条 →
        # 这里取最近 _PER_PEER_LIMIT 条, 且**最近的排最前**:
        # 切片被 token 上限截断时截的是尾部, 保留最近的操作才有用
        # (「对方现在写成什么样」)。
        out[t] = entries[:_PER_PEER_LIMIT]
    return out


# ── 通信切片块标记 (与 completion_contract.strip_comm_block 单一口径) ──
# 有闭合标记的原因同花名册: 块里全是**别人**写的文件路径 / 接口名, 契约与
# 自测门若把它当任务正文, 会把 peer 的产物误判成本节点的必需交付物
# (SharedBus 成果块 2026-11-02 事故同款)。
_COMM_OPEN = "<协作通信>"
_COMM_CLOSE = "</协作通信>"
_TRUNC_NOTE = " …(通信切片已按 token 上限截断)"


def _wrap_bounded(inner: str, max_chars: int) -> str:
    """加块标记 + token 有界截断 (截断发生在块内, 闭合标记必须保留)。"""
    max_chars = int(max_chars or 0)
    if max_chars > 0:
        budget = max_chars - len(_COMM_OPEN) - len(_COMM_CLOSE) - 2
        if budget < 0:
            budget = 0
        if len(inner) > budget:
            keep = max(0, budget - len(_TRUNC_NOTE))
            inner = inner[:keep] + _TRUNC_NOTE
    return f"{_COMM_OPEN}\n{inner}\n{_COMM_CLOSE}"


def build_comm_slice(
    dag: Any,
    node_label: str,
    max_chars: Optional[int] = None,
    ledger: Optional[Callable[[List[str], int], List[Dict[str, Any]]]] = None,
) -> str:
    """B4: 本节点声明了 communicates_with → targeted 账本切片 (否则空串)。

    Args:
        dag: 编排 DAG 定义 (nodes 里每项可带 communicates_with: [labels])。
        node_label: 当前节点 label (节点 key 或 agent label 别名均可)。
        max_chars: 有界上限 (缺省读 env XIAOLEI_COMM_MAX_CHARS, 默认 1000)。
        ledger: 账本查询注入点 (签名 (labels, limit) -> entries), 缺省查
            SharedBus 单例; 测试可注入假账本, 不碰全局状态。

    Returns:
        带 `<协作通信>` 闭合标记的切片文本; 未声明 communicates_with → 空串
        (调用方据此落回 B3 花名册, 默认行为零变化)。
    """
    targets = comm_targets(dag, node_label)
    if not targets:
        return ""  # 未声明 → 不注入 (落回 B3 花名册)
    if max_chars is None:
        max_chars = _comm_max_chars()

    entries_by_peer = _collect_entries(dag, targets, ledger)
    node = _find_node(dag, node_label)
    self_name = _node_label(node) if node is not None else str(node_label or "").strip()

    parts: List[str] = [
        f"## 协作通信（本节点声明 communicates_with，只列 {len(targets)} 个目标节点）",
        f"你（{self_name}）要跟这些节点对齐接口。以下是它们**已入账的实际操作**"
        f"（SharedBus 操作账本，只取最近几条）：",
    ]
    for t in targets:
        role = _peer_role(dag, t)
        head = f"- {t}" + (f" (role={role})" if role else "")
        entries = entries_by_peer.get(t) or []
        if entries:
            parts.append(head + "：\n" + "\n".join(_format_entry(e) for e in entries))
        else:
            parts.append(
                head + "：账本暂无操作记录（可能还没动工）—— 可 "
                f'query_peers(node_label="{t}") 复查，或直接消息追问。'
            )
    parts.append(
        "沟通要求：动手前先对齐上述文件名 / 暴露的接口名；若与本节点计划冲突，"
        "先用 query_peers 查清再改，不要各写各的。"
    )

    text = "\n".join(parts)
    return _wrap_bounded(text, max_chars)


__all__ = [
    "comm_targets",
    "has_comm_directive",
    "build_comm_slice",
]
