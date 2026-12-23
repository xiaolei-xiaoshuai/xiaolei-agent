"""Phase 状态机 — 把散点 exit_reason 收敛为声明式 phase→transition 表。

方案② (P1 地基): react_core.py 里 ~30 个 exit_reason 散点 if/else 的"消费"
方式从散点收敛成查表 next_phase()。终态判定对齐 codex AgentStatus.is_final
语义 (薄 + 确定性)。

红线 (对齐 AGENTS.md):
  - 本模块只"消费" exit_reason (查表推 phase), 不产生、不改变任何
    exit_reason 赋值行为 — 五道完成闸门 / stall guard / goal 持久化 全部
    原样保留, 本模块不碰。
  - 完成类/未完成类 exit_reason 的单一来源复用
    core.memory.task_continuation (已对齐 goal_store / -c 续接), 不另抄一份。

价值:
  - 子代理"做到哪一步了"首次可观测: phase 序列可记进台账 (SubagentSession.phase)
  - 收敛逻辑从"魔法数字 + 散点 if/else"变成可 review 的表 (PHASE_TRANSITIONS)
  - 终态判定单一入口 is_final_phase(), 供方案① wait_agent / 方案③ list_agents
    后续引用
"""
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional


# 6 phase — 对齐方案② 设计。blocked 是终态; exploring/wrapping 在表外
# (任何 exit_reason 都可停留, 防误杀合法的"原地再跑一轮")。
PHASE_EXPLORING = "exploring"
PHASE_PLANNING = "planning"
PHASE_ACTING = "acting"
PHASE_VERIFYING = "verifying"
PHASE_WRAPPING = "wrapping"
PHASE_BLOCKED = "blocked"

# 终态集合 — 对齐 codex is_final。blocked 终态保留断点 (goal_store 已存),
# 可 -c 续接; 终态只是 phase 机不再推进, 不改 exit_reason 语义。
FINAL_PHASES = frozenset({PHASE_BLOCKED})

# 完成类 exit_reason — 单一来源复用 task_continuation, 不另抄字面量。
from core.memory.task_continuation import _COMPLETED_EXIT_REASONS  # noqa: E402

# 未完成类 (终态 → blocked) exit_reason 集合。
# 与 task_continuation._is_unfinished_exit_reason 语义一致: 任何非空且非完成类
# 的 exit_reason 都算未完成收尾 → blocked。这里显式列出常见项做"表",
# 兜底规则 (未列出的非完成类非空 reason) 也归 blocked, 防新增 reason 漏判。
_BLOCKED_EXIT_REASONS = frozenset({
    "agent_declared_blocked", "idle_round_limit", "no_progress_8_rounds",
    "missing_deliverable", "production_gate_no_deliverable",
    "data_reference_missing", "user_aborted", "loop_detected",
    "round_limit", "llm_timeout", "llm_error", "llm_empty_response",
    "middleware_kill_llm", "middleware_kill_plan", "middleware_kill_tool",
    "interrupted", "subagent_idle_timeout",
    # 2026-10-20: LLM 全后端不可用 → 挂起 (可恢复中断, 仍未完成 → blocked)
    "llm_unavailable_suspended",
    # W1 (2026-10-08): 子代理首调 LLM 60s 卡死 fail-fast → 未完成类, 归 blocked
    "subagent_first_call_stall",
})


@dataclass(frozen=True)
class Phase:
    """单个 phase 声明: 名字 + 触发转移的 exit_reason 子集。"""
    name: str
    exit_predicates: tuple = ()


# 声明式转移表 — 替代散点 if/else。cur phase 决定可用转移:
#   - exit_reason 命中 cur 的 exit_predicates → 转到该 reason 绑定的目标
#   - 未命中 / 空 reason → 原地停留 (防误杀, 对齐方案风险条款)
# 目标 phase 用 PHASE_* 常量绑定。
_PHASE_TARGETS: Dict[str, str] = {
    # exploring → verifying: 数据 grounding 门拒收, 需回验证
    "data_reference_missing": PHASE_VERIFYING,
    "missing_deliverable": PHASE_VERIFYING,
    # planning → wrapping: 计划全完成
    "plan_completed": PHASE_WRAPPING,
    # acting → verifying: 产出交付物
    "deliverable_complete": PHASE_WRAPPING,
    "subagent_deliverable_complete": PHASE_WRAPPING,
    # verifying → wrapping: 答案式收尾
    "completed_with_answer": PHASE_WRAPPING,
    "agent_declared_complete": PHASE_WRAPPING,
    # * → blocked: 任一未完成/暂停/错误类 reason
    "agent_declared_blocked": PHASE_BLOCKED,
    "idle_round_limit": PHASE_BLOCKED,
    "no_progress_8_rounds": PHASE_BLOCKED,
    "user_aborted": PHASE_BLOCKED,
    "loop_detected": PHASE_BLOCKED,
    "round_limit": PHASE_BLOCKED,
    "llm_timeout": PHASE_BLOCKED,
    "llm_error": PHASE_BLOCKED,
    "llm_empty_response": PHASE_BLOCKED,
    "middleware_kill_llm": PHASE_BLOCKED,
    "middleware_kill_plan": PHASE_BLOCKED,
    "middleware_kill_tool": PHASE_BLOCKED,
    "production_gate_no_deliverable": PHASE_BLOCKED,
    "subagent_idle_timeout": PHASE_BLOCKED,
    # 2026-10-20: LLM 全后端不可用 → 挂起, 未完成类 → blocked
    "llm_unavailable_suspended": PHASE_BLOCKED,
    # W1 (2026-10-08): 子代理首调 LLM 60s 卡死 fail-fast → blocked (同 idle 语义)
    "subagent_first_call_stall": PHASE_BLOCKED,
}

# 各 phase 的 exit_predicates (触发"离开本 phase"的 reason 子集) —
# 与 _PHASE_TARGETS 对应, 查表时先匹配 cur 的 predicates。
PHASES: List[Phase] = [
    Phase(PHASE_EXPLORING, ("data_reference_missing", "missing_deliverable")),
    Phase(PHASE_PLANNING, ("plan_completed",)),
    Phase(PHASE_ACTING, ("deliverable_complete", "subagent_deliverable_complete")),
    Phase(PHASE_VERIFYING, ("data_reference_missing", "completed_with_answer",
                           "agent_declared_complete")),
    Phase(PHASE_WRAPPING, ()),  # 终态前, 不再转移 (只有 blocked 类才走)
    Phase(PHASE_BLOCKED, ()),   # 终态
]

_PHASE_BY_NAME = {p.name: p for p in PHASES}


def next_phase(cur: str, exit_reason: str) -> str:
    """查表推进: 给定当前 phase + 本轮 exit_reason, 返回下一 phase。

    规则 (对齐方案② + 风险条款"原地停留防误杀"):
      - 空 reason / reason 不在 _PHASE_TARGETS → 原地停留 (同 phase 再一轮)
      - reason 在 _PHASE_TARGETS 且 cur 的 exit_predicates 含该 reason → 转目标
      - reason 在 _PHASE_TARGETS 但 cur 不含 (跨 phase 跳) → 仍转目标
        (exit_reason 是全局信号, 不锁死 phase; 防"phase 过严误杀合法跳移")
      - 任何非完成类非空 reason (含未列出的新增项) → blocked (兜底)

    纯函数, 无副作用 — 调用方 (react_core 轮末) 把结果写回 ctx.phase。
    """
    er = str(exit_reason or "").strip()
    if not er:
        return cur
    if er in _COMPLETED_EXIT_REASONS:
        # 完成类: 已在 wrapping 则停留; 否则转 wrapping
        return cur if cur == PHASE_WRAPPING else PHASE_WRAPPING
    if er in _PHASE_TARGETS:
        return _PHASE_TARGETS[er]
    # 兜底: 未知非完成类 reason → blocked (与 task_continuation 未完成语义一致)
    return PHASE_BLOCKED


def is_final_phase(phase: str) -> bool:
    """终态判定 — 对齐 codex AgentStatus.is_final。

    终态 = blocked (保留断点可续接)。wrapping 是"即将收尾"非终态,
    允许 LLM 最后一轮补答 (completed_with_answer 等)。
    """
    return phase in FINAL_PHASES


def initial_phase() -> str:
    """起始 phase — 默认 exploring (无 plan 先探数据; 有 plan 由调用方设 planning)。"""
    return PHASE_EXPLORING


def phase_sequence(exit_reasons: List[str], start: str = PHASE_EXPLORING) -> List[str]:
    """给定 exit_reason 序列, 推演出 phase 序列 (纯函数, 供守卫断言)。"""
    seq = [start]
    for er in exit_reasons:
        start = next_phase(start, er)
        seq.append(start)
    return seq
