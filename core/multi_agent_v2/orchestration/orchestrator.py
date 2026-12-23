"""
Orchestrator — 多Agent 编排引擎

核心功能:
  - AgentPool 复用 WorkAgent 实例
  - agent() 从池借 WorkAgent，执行子任务，完成后清理
  - 纯 Python 编排（非 JS）
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

_DEFAULT_POOL_SIZE = 8

# ── T5 (2026-11-05): 节点不死 standby 门控 (docs/TECH_SPEC_sharedbus_comm.md 板块 T5) ──
# 2026-11-20 (方案动作 1+2, Hermes执行记录/…节点Agent静默待机与质检判词自修方案.md):
#   · 门控默认 auto → **on**（旧默认 auto=关 是 T5 四洞之①: 生产路径从不进架）;
#   · 进架决策从「只认成功」扩到「成功 或 可回炉失败」(四洞之②: QC 失败节点
#     最该被唤醒自修, 旧语义却永远 reset);
#   · TTL 默认 600 → 3600s: TTL 降级为**内存泄漏上限**, 不再是「死亡点」——
#     死亡由「run 结束 + XIAOLEI_AGENT_STANDBY_RUN_GRACE 宽限」决定 (四洞之④)。
# XIAOLEI_AGENT_STANDBY: on (默认) / 1 / true / yes → 开; auto / 0 / off → 关
#                        （关 = 节点结束维持旧池回收语义, 一行不破坏, 回滚路径）。
# XIAOLEI_AGENT_STANDBY_TTL: standby 保留窗口（秒, 默认 3600）, 仅作泄漏上限
# (run 外到期自动回收归还通用池: reset + 终态 release_mailbox);
# <=0 = 永不过期（调试用, 仍受 _STANDBY_MAX 上限保护; run 结束时 on_run_end
# 不覆写 inf 条目, 调试语义保留）。
# XIAOLEI_AGENT_STANDBY_RUN_GRACE: run 结束后在架实例的宽限窗口（秒, 默认 300）——
# 「任务结束过后才能死」: run 内 TTL 免疫 (gc_standby 不扫), run 结束（最外层
# run 深度回零）才把各在架实例到期时刻统一标成 now+grace; <=0 = run 结束立即回收。
_DEFAULT_AGENT_STANDBY = "on"
_DEFAULT_AGENT_STANDBY_TTL = 3600.0
_DEFAULT_AGENT_STANDBY_RUN_GRACE = 300.0
_STANDBY_MAX = 32

# 2026-11-20: 可回炉失败集 — 这些 exit_reason 的失败节点结束**也进 standby 架**
# （不 reset、保 ex_sid + 会话账本 + mailbox）, 给「唤醒原 agent 直接告诉他问题
# 让他自己修」(L1 原地自修 / L2 repair_peer) 留实例。
#
# 2026-12-04 P1: 扩展为全部「活干了但没过关 / 可修复」的失败类型，不再只保守
# 含 quality_check_failed + invariant_violation。verification_* / required_file_missing /
# data_reference_missing / missing_deliverable / tool_timeout 均属"交付有瑕疵但可修"，
# 放入 standby 架后 repair_peer 可唤醒原 agent 实例针对判词自修，避免新开会话
# 从头重做烧预算。
# 非回炉类 (llm_error, agent_timeout, user_aborted, no_progress…) 保持不进架：
# 它们不是"交付瑕疵"，重开新实例也改不了根因。
_REWORK_STANDBY_REASONS = frozenset({
    "quality_check_failed",
    "invariant_violation",
    "verification_failed",
    "verification_selftest_failed",
    "verification_claim_unbacked",
    "required_file_missing",
    "data_reference_missing",
    "missing_deliverable",
    "tool_timeout",
})


def agent_standby_enabled() -> bool:
    """T5 门控: on/1/true/yes 开（**默认开**, 2026-11-20）; auto/0/off 关（回滚）。"""
    v = os.environ.get("XIAOLEI_AGENT_STANDBY", _DEFAULT_AGENT_STANDBY).strip().lower()
    return v in ("on", "1", "true", "yes")


def agent_standby_ttl() -> float:
    """standby 保留窗口（秒, 默认 3600）—— 仅作泄漏上限; 死亡点 = run 结束+grace。"""
    try:
        return float(os.environ.get("XIAOLEI_AGENT_STANDBY_TTL", str(_DEFAULT_AGENT_STANDBY_TTL)))
    except (TypeError, ValueError):
        return _DEFAULT_AGENT_STANDBY_TTL


def agent_standby_run_grace() -> float:
    """run 结束后在架实例的宽限窗口（秒, 默认 300）。<=0 = run 结束立即回收。"""
    try:
        return float(os.environ.get("XIAOLEI_AGENT_STANDBY_RUN_GRACE",
                                    str(_DEFAULT_AGENT_STANDBY_RUN_GRACE)))
    except (TypeError, ValueError):
        return _DEFAULT_AGENT_STANDBY_RUN_GRACE


def _standby_release_decided(success: bool, exit_reason: str = "") -> bool:
    """节点结束回收决策: 门控开 **且** (成功 或 可回炉失败) → standby; 否则旧回收语义。

    2026-11-20 (方案动作 1): exit_reason ∈ _REWORK_STANDBY_REASONS 的失败（初版
    仅 quality_check_failed）也进架 —— 原实例 + ex_sid + 会话账本 + mailbox 全
    保留, 等「直接告诉问题让他自修」的唤醒。其它失败（用户意图类 / LLM 类 /
    非 REWORK 契约类）仍走旧 reset+归还（坏状态实例不该留在架上, 负向对照
    由 test_regress_standby_admits_reworkable_fail 钉住）。
    向后兼容: 单参调用（旧调用点）语义不变 — 失败仍不进架。
    """
    if not agent_standby_enabled():
        return False
    if bool(success):
        return True
    return str(exit_reason or "").strip() in _REWORK_STANDBY_REASONS


def _save_dag_sm_snapshot_if_enabled(label: str = "") -> None:
    """C2: 状态机快照统一落盘入口（单一来源，供 orchestrator 各终态插槽复用）。

    复用 env 门控 XIAOLEI_DAG_SM_SNAPSHOT + get_dag_state_machine() +
    current_run_id() + state_machine_snapshot.save()，失败以 WARNING 记录
    而非静默吞掉，方便排查「监控页无数据 / 节点态不实时」。
    """
    try:
        if os.environ.get("XIAOLEI_DAG_SM_SNAPSHOT", "1") in ("0", "false", "off", "no"):
            return
        from . import state_machine as _sm
        from . import state_machine_snapshot as _snap
        from .exec_context import current_run_id as _crid

        _sm_now = _sm.get_dag_state_machine()
        _rid = _crid()
        if _sm_now is None or not _rid:
            return
        _ok = _snap.save(_sm_now, _rid)
        if not _ok and label:
            logger.warning(
                f"Agent [{label}] DAG 状态机快照落盘失败（monitor 页可能不显示该节点终态）"
            )
    except Exception as _e:
        logger.warning(f"Agent [{label}] DAG 状态机快照异常: {_e}")


@dataclass
class _StandbyEntry:
    """standby 架条目: 任务完成后未终态的 agent（T5, 2026-11-05）。"""
    agent: Any
    label: str
    expires_at: float  # time.monotonic() 时刻; float("inf") = 无 TTL (ttl<=0)


class AgentPool:
    """轻量 WorkAgent 复用池"""

    def __init__(self, size: int = _DEFAULT_POOL_SIZE):
        self._size = size
        self._pool: asyncio.Queue = asyncio.Queue()
        self._initialized = False
        self._init_lock = asyncio.Lock()
        # T5: 与通用池并行的「standby 架」— agent_id → 条目。
        # 只有 release(agent, standby=True) 写入; 唤醒走 claim_standby;
        # TTL 到期 / 超上限溢出 / 通用池补给时走 gc_standby 终态回收。
        self._standby: Dict[str, _StandbyEntry] = {}
        # 2026-11-20 (方案动作 2): run 深度计数 — 「任务结束过后才能死」的单一来源。
        # js_workflow.ClaudeCodeWorkflow.run 最外层 wrapper 在进出时
        # on_run_start()/on_run_end() (嵌套 workflow() 同实例再 +1/-1, 只有回零才标宽限)。
        # 深度非零期间: gc_standby 不扫到期 (run 内 TTL 免疫)。
        self._run_depth = 0

    async def _ensure(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            # 双重检查
            if self._initialized:
                return
            from core.multi_agent_v2.agents.base.work_agent import WorkAgent

            for i in range(self._size):
                agent = WorkAgent(
                    agent_id=f"pool_{i:03d}",
                    name=f"worker_{i}",
                )
                self._pool.put_nowait(agent)
            self._initialized = True
            logger.info(f"AgentPool: {self._size} 个 WorkAgent 已预热")

    async def acquire(self, label: str = "") -> Any:
        await self._ensure()
        # T5: 顺带扫过期 standby（到期实例 reset 回灌通用池）— 保证「TTL 到期自动
        # 回收归还通用池」即使后续再没有 release 也成立。纯 dict 扫描 + 同步归还,
        # 无 await, 不破坏单事件循环假设。
        self.gc_standby()
        try:
            agent = await asyncio.wait_for(self._pool.get(), timeout=30.0)
            agent._pool_original_id = agent.agent_id
            agent._pool_original_name = agent.agent_name
            return agent
        except asyncio.TimeoutError:
            logger.warning("AgentPool 耗尽，临时创建新 Agent")
            from core.multi_agent_v2.agents.base.work_agent import WorkAgent

            tmp = WorkAgent(
                agent_id=f"tmp_{uuid.uuid4().hex[:6]}",
                name=label or "tmp_worker",
            )
            tmp._pool_original_id = tmp.agent_id
            tmp._pool_original_name = tmp.agent_name
            return tmp

    def release(self, agent: Any, standby: bool = False, label: str = "") -> None:
        """归还 agent。

        standby=False（默认）: 旧语义 — reset + 归还通用池（修复 #019 不变）。
        standby=True（T5, 2026-11-05）: **不 reset、不打回通用池、mailbox 不终态
        释放** — 保留 agent_id/label/role/personality/temp_memory/work_history,
        挂上（已有则保留）该 agent_id 的 mailbox, 进 standby 架带 TTL;
        TTL 到期 / 超上限溢出时由 gc_standby 终态回收（reset + 回灌通用池 +
        release_mailbox）。
        """
        if standby:
            self._standby_release(agent, label=label)
            return
        # 修复 #019: 拆开 try-except — reset 失败也要把 agent 归还池里
        # 原 bug: agent.reset() 抛异常 → 整个 release 失败 → agent 永不归还池里 → 池逐渐泄漏
        try:
            agent.reset()
        except Exception as e:
            # reset 失败不能阻断后续流程（否则池里 agent 永远少一个）
            logger.warning(
                f"AgentPool.release: agent.reset() 失败: {e}。"
                f"agent_id={getattr(agent, 'agent_id', 'unknown')} 仍会归还池里。",
                exc_info=True,
            )
        try:
            orig_id = getattr(agent, "_pool_original_id", None)
            orig_name = getattr(agent, "_pool_original_name", None)
            if orig_id:
                agent.agent_id = orig_id
            if orig_name:
                agent.agent_name = orig_name
            self._pool.put_nowait(agent)
        except asyncio.QueueFull:
            logger.warning(f"Agent pool 已满，丢弃 agent {getattr(agent, 'agent_id', 'unknown')}")

    # ── T5 standby 架（节点不死: 完成不 reset, 可被消息唤醒复用同一实例）────

    def _standby_release(self, agent: Any, label: str = "") -> None:
        """进 standby 架: 不 reset（记忆/角色/personality/mailbox 全保留）。"""
        key = str(getattr(agent, "agent_id", "") or "") or str(getattr(agent, "agent_name", "") or "")
        if not key:
            # 无身份可寻址 → 唤醒原语 (followup_task/wait_mailbox_update 都按 sid)
            # 打不到它, 退回旧语义, 宁可漏保不可挂到无名架子上
            logger.warning("AgentPool.release(standby): agent 无 agent_id/agent_name, 退回旧回收语义")
            self.release(agent)
            return
        _ttl = agent_standby_ttl()
        _expires = time.monotonic() + _ttl if _ttl > 0 else float("inf")
        # 保留/登记 mailbox: 进 standby 后该 sid 须「挂了 mailbox」才能被
        # followup_task / wait_mailbox_update / wait_agent 定向唤醒
        # (is_mailbox_session 判据); 终态回收才 release_mailbox。
        try:
            from core.multi_agent_v2.agents.subagent import mailbox as _mb
            _mb.get_mailbox(key)
        except Exception:
            logger.warning(f"AgentPool.release(standby): mailbox 登记失败 (sid={key}): {traceback.format_exc()}",
                           exc_info=False)
        self._standby[key] = _StandbyEntry(agent=agent, label=label or key, expires_at=_expires)
        # 顺带扫过期（自动回收）; 再限总量上限 — 溢出踢最旧（插入序）终态回收
        self.gc_standby()
        while len(self._standby) > _STANDBY_MAX:
            _oldest = next(iter(self._standby))
            self._reclaim_standby_entry(_oldest)

    def claim_standby(self, key: str) -> Optional[Any]:
        """唤醒: 按 agent_id 弹出 standby agent, 返回**同一实例**（记忆保留, 不新建）。

        不存在, 或已过期（过期 = 已被/同时被终态回收回灌通用池）→ 返回 None,
        调用方退回普通 acquire() 重新借池 — 绝不复用已被回收 reset 过的实例。

        2026-11-20: run 期间（_run_depth > 0）不做过期判定 —— 「任务结束过后
        才能死」: 在架实例在 run 内随时可被唤醒, 死亡统一由 on_run_end 标宽限。
        """
        entry = self._standby.get(key)
        if entry is None:
            return None
        if (self._run_depth == 0
                and entry.expires_at != float("inf")
                and time.monotonic() >= entry.expires_at):
            self._reclaim_standby_entry(key)
            return None
        self._standby.pop(key, None)
        return entry.agent

    def on_run_start(self) -> None:
        """2026-11-20 (方案动作 2): run 起跑 — 深度 +1。

        由 js_workflow.ClaudeCodeWorkflow.run 最外层 wrapper 调用（嵌套 workflow()
        走同一实例的 self.run, 再 +1, 安全）。
        """
        self._run_depth += 1

    def on_run_end(self) -> None:
        """2026-11-20 (方案动作 2): run 结束 — 深度 -1; 回零时全架标宽限。

        回零（最外层 run 结束）= 「任务结束过后才能死」的死亡点:
          - 有限 TTL 条目: expires_at 统一覆写成 now + XIAOLEI_AGENT_STANDBY_RUN_GRACE
            （默认 300s）— 此后 gc/claim 到期才回收;
          - float("inf") 条目跳过: TTL<=0 调试「永不过期」语义保留, on_run_end 不覆写;
          - 宽限 <=0: 直接标 now + 立即 gc_standby()（run 结束原地全收, 回滚路径）;
          - 嵌套 run 未回零 → 只减深度, 不标不扫。
        """
        self._run_depth = max(0, self._run_depth - 1)
        if self._run_depth > 0:
            return
        _grace = agent_standby_run_grace()
        _now = time.monotonic()
        for _k, _e in list(self._standby.items()):
            if _e.expires_at != float("inf"):
                _e.expires_at = _now + _grace
        if _grace <= 0:
            self.gc_standby()

    def gc_standby(self) -> int:
        """扫过期的 standby 条目 → 终态回收。返回回收个数（多次调用安全）。

        回收 = 旧 release 语义（reset + 回灌通用池, 修复 #019）+ release_mailbox
        （mailbox 只在终态释放 — 唤醒/续跑路径全程保着）。

        2026-11-20: run 期间（_run_depth > 0）直接返回 0 不扫 —— TTL 免疫,
        在架实例只会在「run 结束 + 宽限」后被回收。注意 _STANDBY_MAX 溢出
        淘汰（_standby_release 内直接调 _reclaim_standby_entry）不受此限 —
        那是内存上限兜底, 不是死亡点。
        """
        if self._run_depth > 0:
            return 0
        _now = time.monotonic()
        _expired = [k for k, e in self._standby.items()
                   if e.expires_at != float("inf") and _now >= e.expires_at]
        for _k in _expired:
            self._reclaim_standby_entry(_k)
        return len(_expired)

    def _reclaim_standby_entry(self, key: str) -> None:
        """终态回收单个条目: 弹出 → 旧 release（reset + 回灌通用池）→ 终态 release_mailbox。"""
        entry = self._standby.pop(key, None)
        if entry is None:
            return
        self.release(entry.agent)
        try:
            from core.multi_agent_v2.agents.subagent import mailbox as _mb
            _mb.release_mailbox(key)
        except Exception:
            logger.warning(f"AgentPool._reclaim_standby_entry: mailbox 终态释放失败 (sid={key}): "
                           f"{traceback.format_exc()}", exc_info=False)

    def standby_ids(self) -> List[str]:
        """当前在架的 agent_id 列表（插入序, 供诊断/花名册）。"""
        return list(self._standby.keys())

    def has_standby(self, key: str) -> bool:
        return key in self._standby

    @property
    def available(self) -> int:
        return self._pool.qsize() if self._initialized else self._size

    @property
    def total(self) -> int:
        return self._size


_agent_pool = AgentPool()


async def repair_peer(
    sid: str,
    verdict: str,
    task_description: str = "",
    timeout: Optional[float] = None,
    label: str = "",
    facts: str = "",
) -> Optional["AgentResult"]:
    """2026-11-20 (方案动作 4, L2): 唤醒 standby 架上的原 agent 直接告诉他问题自修。

    注解必须写成字符串: `AgentResult` 定义在本函数**之后** (L852+),
    def 时求值会 NameError (同 L778 _attach_three_way_diagnosis 的口径)。

    「直接告诉他问题是什么，然后让他自己去修」的可复用原语:
      - `claim_standby(sid)` 拿回**同一实例** (会话账本/记忆/mailbox 全保留,
        同 ex_sid 下 C4 账本恢复上一轮全部工具流水 — 他记得自己写过什么);
      - 不在架 (run 末宽限已过被 gc / 溢出淘汰 / 门控关) → 返回 None,
        调用方自行退路 (L3 契约重派 / 跳过);
      - prompt = (原任务截断, 有才带) + 【质检回炉指令】+ 判词实体, 硬约束
        「不要从头重做、不要重读全部文件, 针对判词实质修改交付物」;
      - 结果按**节点结束同款决策**收尾: 成功 / 可回炉失败 → 重新上架;
        其它失败 → reset + 归还通用池 (不外抛 — 回炉是 best-effort 售后动作)。

    单一来源: 判词剥「质检未通过:」前缀由调用方 (sweep / 未来手动入口) 做,
    本函数拿到的 verdict 就是判词实体。
    """
    agent = _agent_pool.claim_standby(sid)
    if agent is None:
        return None
    _lbl = label or str(getattr(agent, "agent_name", "") or sid)
    _verdict = str(verdict or "").strip()
    _parts: List[str] = []
    _desc = str(task_description or "").strip()
    if _desc:
        _parts.append(_desc[:1500])
    _parts.append(
        "【质检回炉指令】你上一轮的交付没有通过验收质检，问题是: "
        f"{_verdict[:500] or '(判词缺失, 请自查交付物后给出可验收的修改)'}。"
        "约束: 不要从头重做原任务、不要重读全部文件；"
        "基于你本会话（同 session 账本）已完成的成果，针对判词指出的问题"
        "实质修改交付物/正文，修完重述交付。"
    )
    # T1b (2026-11-30): 已确认事实卡片 — 上轮结论里抽出的坐标/结论行,
    # 回炉 agent 直接引用, 不重新验证 (facts 空则不附, 不造假)。
    _facts_block = str(facts or "").strip()
    if _facts_block:
        _parts.append(
            "【已确认事实 — 上轮结论, 直接引用不重推】\n"
            f"{_facts_block}\n"
            "只针对判词指出的问题实质修改, 上述事实已确认, 不必重新验证。"
        )
    from core.multi_agent_v2.agents.base.models import Task
    _task = Task(
        task_id=f"repair_{uuid.uuid4().hex[:8]}",
        type="general",
        description="\n\n".join(_parts),
        context={},
    )
    _to = clamp_agent_timeout(timeout if (timeout and timeout > 0) else 600, _lbl)
    # 三条路径 (正常 / 撞墙 / 异常) 都收敛成 _result, 走**同一个**收尾决策 —
    # claim_standby 已把条目弹出, 任何路径都不许提前 return 把实例弄丢
    # (丢 = 既不在架也不回池, 实例泄漏)。
    try:
        _result = await asyncio.wait_for(agent.execute(_task), timeout=_to)
    except asyncio.TimeoutError:
        logger.warning(f"repair_peer [{_lbl}] ({sid}) 自修撞墙 ({_to:.0f}s)")
        _result = AgentResult(
            success=False,
            error=f"质检回炉自修超时 ({_to:.0f}s)",
            diagnostic="repair_peer: 原地自修撞墙",
            exit_reason="agent_timeout",
            execution_time=float(_to),
            label=_lbl,
            agent_id=sid,
        )
    except Exception as _e:
        logger.warning(f"repair_peer [{_lbl}] ({sid}) 自修异常: {traceback.format_exc()}")
        _result = AgentResult(
            success=False,
            error=f"{type(_e).__name__}: {str(_e)[:120]}",
            exit_reason="llm_error",
            execution_time=0.0,
            label=_lbl,
            agent_id=sid,
        )
    _res = AgentResult(
        success=_result.success,
        output=getattr(_result, "output", "") or "",
        error=getattr(_result, "error", "") or "",
        diagnostic=getattr(_result, "diagnostic", None) or getattr(_result, "error", ""),
        exit_reason=getattr(_result, "exit_reason", ""),
        execution_time=getattr(_result, "execution_time", 0.0) or 0.0,
        label=_lbl,
        agent_id=sid,
        metadata=getattr(_result, "metadata", None) or {},
    )
    # C2: 自修结果喂状态机 + 落快照，监控页实时看到回炉节点终态
    try:
        from . import state_machine as _sm_r
        if _res.success:
            _sm_r.hook_rework_done(_lbl)
        elif _res.exit_reason in _CONTRACT_FAILOVER_REASONS:
            _sm_r.hook_checker_fail(_lbl, {"exit_reason": _res.exit_reason})
        else:
            _sm_r.hook_node_failed(_lbl)
    except Exception:
        logger.warning(f"repair_peer [{_lbl}] 状态机钩子异常: {traceback.format_exc()}")
    _save_dag_sm_snapshot_if_enabled(_lbl)

    # 与节点结束 finally 同款决策: 成功/可回炉失败 → 重新上架等下次唤醒;
    # 其它失败 → 池 release (修复 #019: release 内部自带 reset + 异常兜底,
    # 这里不再手动 reset, 防双 reset)
    if _standby_release_decided(_res.success, _res.exit_reason):
        try:
            _agent_pool.release(agent, standby=True, label=_lbl)
        except Exception:
            logger.warning(f"repair_peer [{_lbl}] standby release 失败: {traceback.format_exc()}")
    else:
        try:
            _agent_pool.release(agent)
        except Exception:
            logger.warning(f"repair_peer [{_lbl}] release 失败: {traceback.format_exc()}")
    return _res


async def sweep_run_end_qc_nodes(
    nodes: Optional[List[dict]],
    timeout: Optional[float] = None,
) -> List[dict]:
    """2026-11-20 (方案动作 4): run 结束对「质检失败且在架」的节点做自修扫尾。

    调用方: js_workflow.run_claude_workflow 顶层 (run 结束、persist 之前)。
    `nodes` = runtime._qc_failed_nodes (IPC 层登记的
    {sid, label, prompt, diagnostic} 列表, 单 agent + batch 两路)。

    语义 (保守, 全部有守卫):
      - 上限 XIAOLEI_REPAIR_MAX_ROUNDS (默认 6, 0=关): 一次 run 末尾不回炉整桌;
      - 逐个 `repair_peer(sid, 判词, 原任务)` — 唤醒**原 agent 实例**直接告诉他
        问题让他自己修 (用户原话), 不是开新会话重派;
      - 不在架 (宽限已过 / 溢出 / 门控关) → L3 兜底重派新实例 (outcome="repaired"/"still_failed"/"error", 带 l3: True),
        不再 no_rack 跳过 — run 末售后为瑕疵节点补一次回炉机会, 每节点最多重派 1 次;
      - 结果记入返回列表 (调用方放 wr.metadata["qc_run_end_repair"]),
        **不改**已定格的 DAG 节点结果 — 记录真相走 metadata + 日志,
        定格结果保持「run 内发生了什么」的原始事实。
    """
    _cap = int(os.environ.get("XIAOLEI_REPAIR_MAX_ROUNDS", "6"))
    _out: List[dict] = []
    if _cap <= 0 or not nodes:
        return _out
    for _n in nodes[:_cap]:
        _sid = str(_n.get("sid") or "")
        _lbl = str(_n.get("label") or _sid or "node")
        _diag = str(_n.get("diagnostic") or "")
        # 判词载体: "质检未通过: {判词}" → 剥前缀; 没有前缀就整段当判词
        _verdict = (_diag[len("质检未通过:"):].strip()
                    if _diag.startswith("质检未通过:") else _diag.strip())
        if not _sid:
            _out.append({"sid": _sid, "label": _lbl, "outcome": "no_sid"})
            continue
        # T1b (2026-11-30): 节点登记里的 output 抽「已确认事实」卡片, 回炉时直接引用
        _node_facts = _extract_rework_facts(str(_n.get("output") or ""))
        try:
            _res = await repair_peer(
                _sid, _verdict,
                task_description=str(_n.get("prompt") or ""),
                timeout=timeout, label=_lbl,
                facts=_node_facts,
            )
        except Exception:
            logger.warning(f"sweep_run_end_qc_nodes [{_lbl}] repair_peer 异常: "
                           f"{traceback.format_exc()}")
            _out.append({"sid": _sid, "label": _lbl, "outcome": "error"})
            continue
        if _res is None:
            # P1 (2026-12-04): L3 兜底重派 — claim_standby 为 None (宽限已过/溢出/门控关)
            # 时不直接放弃，而是新开一个 WorkAgent 实例跑「原任务 + 判词回炉指令」。
            # 这是 run 末售后，不擅自起太多会话：上限 XIAOLEI_REPAIR_MAX_ROUNDS
            # 已在本函数顶部截流，这里每个节点最多重派 1 次。
            logger.info(f"sweep QC 回炉 [{_lbl}] ({_sid}): 不在架 (宽限已过/门控关) → L3 重派新实例")
            try:
                _l3_agent = await _agent_pool.acquire(label=f"l3-repair-{_sid}")
                from core.multi_agent_v2.agents.base.models import Task
                _verdict = (_diag[len("质检未通过:"):].strip()
                            if _diag.startswith("质检未通过:") else _diag.strip())
                _l3_desc = (
                    f"{str(_n.get('prompt') or '')[:1500]}\n\n"
                    f"【质检回炉指令（L3 重派）】你上一轮的交付没有通过验收质检，问题是: "
                    f"{_verdict[:500] or '(判词缺失, 请自查交付物后给出可验收的修改)'}。"
                    "约束: 不要从头重做原任务、不要重读全部文件；"
                    "基于你已有的成果，针对判词指出的问题实质修改交付物/正文，修完重述交付。"
                )
                _l3_task = Task(
                    task_id=f"l3-repair-{uuid.uuid4().hex[:8]}",
                    type="general",
                    description=_l3_desc,
                    context={},
                )
                _to = clamp_agent_timeout(timeout if (timeout and timeout > 0) else 600, _lbl)
                _l3_res = await asyncio.wait_for(_l3_agent.execute(_l3_task), timeout=_to)
                await _agent_pool.release(_l3_agent)
                _l3_ok = bool(getattr(_l3_res, "success", False))
                (logger.info if _l3_ok else logger.warning)(
                    f"sweep QC L3 重派 [{_lbl}] ({_sid}): "
                    f"{'已修好' if _l3_ok else f'仍未通过 ({getattr(_l3_res, 'exit_reason', '')})'}")
                _out.append({"sid": _sid, "label": _lbl,
                             "outcome": "repaired" if _l3_ok else "still_failed",
                             "l3": True})
            except Exception as _e:
                logger.warning(f"sweep QC L3 重派 [{_lbl}] ({_sid}) 异常: {traceback.format_exc()}")
                _out.append({"sid": _sid, "label": _lbl, "outcome": "error", "l3": True})
        else:
            _ok = bool(_res.success)
            (logger.info if _ok else logger.warning)(
                f"sweep QC 回炉 [{_lbl}] ({_sid}): "
                f"{'已修好, 重新上架' if _ok else f'仍未通过 ({_res.exit_reason})'}")
            _out.append({"sid": _sid, "label": _lbl,
                         "outcome": "repaired" if _ok else "still_failed"})
    return _out


class BudgetTracker:
    """Token预算追踪器"""

    def __init__(self, total_budget: int | None = None):
        self.total_budget = total_budget
        self._spent = 0
        self._records = []

    def spend(self, amount: int, label: str = ""):
        """记录token消耗"""
        self._spent += amount
        self._records.append({"amount": amount, "label": label, "time": time.time()})

    def spent(self) -> int:
        """获取已使用token数"""
        return self._spent

    def remaining(self) -> int:
        """获取剩余token数，无预算返回infinity"""
        if self.total_budget is None:
            return float("inf")
        return max(0, self.total_budget - self._spent)

    def has_budget(self) -> bool:
        """检查是否还有预算"""
        return self.remaining() > 0


# 全局budget追踪器（按需初始化）
_budget_tracker: BudgetTracker | None = None


def set_budget(total: int | None):
    """设置全局预算"""
    global _budget_tracker
    _budget_tracker = BudgetTracker(total)


def get_budget() -> BudgetTracker | None:
    """获取预算追踪器"""
    return _budget_tracker


# ── P4 (2026-10-27 真机根因): agent 超时硬下限 ────────────────────────────
# LLM 生成的 workflow 脚本会写 `timeout: 30`。单次 ReAct 至少 1 次 LLM 调用
# (实测 qwen 本地 105.9s / Agnes TTFT 68-69s, 思考模型更久), 30s 必死; 而且
# `_execute_agent` 的 schema 重试循环会白烧 3×30s ≈ 90s 才报错。
# 这里定义**下限** (env XIAOLEI_MIN_AGENT_TIMEOUT 可调, 0=关闭钳制):
# 脚本/调用方给更低的值一律钳到下限, 并在钳制时打 WARNING 提示来源。
# 取 300s 的理由: 一次子任务 = 1-2 次 LLM 调用 (实测单次 60-150s, 思考模型更久)
# + 若干工具调用; 120s 会在"150s 慢调用 + 工具 + 第二轮"时再次误杀。300s 对齐
# `agent()` 的历史默认值, 是"一次完整 ReAct 轮次"的自然预算; 真挂死的 LLM
# 调用仍由 react_core 的 TTFT 心跳 (墙-30s) 提前暴露, 不会白等 300s。
_DEFAULT_MIN_AGENT_TIMEOUT = 300.0


def min_agent_timeout() -> float:
    """agent 超时下限 (秒)。<=0 表示关闭钳制 (回滚路径)。"""
    try:
        return float(os.environ.get(
            "XIAOLEI_MIN_AGENT_TIMEOUT", str(_DEFAULT_MIN_AGENT_TIMEOUT)))
    except (TypeError, ValueError):
        return _DEFAULT_MIN_AGENT_TIMEOUT


# ── 429 暂停（2026-11-02, 对齐 Claude Code run-pause 语义）─────────────────
# 编排 agent failover 前查 global_429_cooldown_until()，窗口未走完则 sleep
# （上限 XIAOLEI_AGENT_429_PAUSE_CAP 默认 90s，0=关闭暂停直接重派）。
# 设计意图：4 个 JS 编排 agent 并发 429 时，各自退避窗口错开（4.4s/12s/42s/…），
# 立即重派大概率仍落在同一次退避窗口内；等窗口走完再发下一次请求，
# 命中率显著提高。超时走 fail-open（和 provider_health 队列一致原则：排队可以
# 失效，但绝不把排队升级成卡死）。

def _429_pause_seconds() -> float:
    """429 冷却窗口剩余秒数（有上限，纯同步查询，永不阻塞）。

    返回调用方应立即 asyncio.sleep 的秒数；0 表示无需等待：
      · XIAOLEI_AGENT_429_PAUSE_CAP=0 → 关闭暂停（回滚路径，failover 立即重派）
      · global_429_cooldown_until() 已走完 → 0
      · 剩余时间 > cap → 只等 cap（fail-open，对齐 provider_health 队列原则）

    测试守卫：设 XIAOLEI_AGENT_429_PAUSE_CAP=0 可完全绕开 sleep。
    """
    _cap = float(os.environ.get("XIAOLEI_AGENT_429_PAUSE_CAP", "90"))
    if _cap <= 0:
        return 0.0
    try:
        from core.engine.llm_backend import global_429_cooldown_until
    except Exception:
        return 0.0
    _remaining = global_429_cooldown_until() - time.time()
    if _remaining <= 0:
        return 0.0
    return min(_remaining, _cap)


# ── stallMs 看门狗（2026-11-02, 对齐 Claude Code workflow stallMs 语义）────────
# 治「大任务写不完」: chess_rules 节点持续写 chess.js（chess 429PauseTest 现场
# 38 分钟被 600s/1200s 固定墙砍死，但文件其实一直在产出）。固定墙治不了这种
# 「还在干活但没干完」的场景，得改成「输出空闲看门狗」——只要 agent 最近有产出
# （工具调用成功 / LLM 成功回复，信号源 = agent.last_activity_ref[0]），就一直
# 续命，只有连续 N 秒没任何产出才判挂死。
#
# 两个参数（env 可调）：
#   · XIAOLEI_AGENT_STALL_MS    输出空闲窗口（秒），默认 900（15 分钟无产出判挂死）。
#                               <=0 关闭 stall 看门狗，退化为固定墙旧行为（回滚路径）。
#   · XIAOLEI_AGENT_STALL_MS_CAP 绝对总时长上限（秒），默认 3600。任何情况下 agent
#                               执行总时长不超过它（防真挂死烧额度）。<=0 关闭上限。
#
# 与 fixed 墙的关系：stall 看门狗开启时，config.agent_timeout 不再是「执行总时长」，
# 而是降级为「绝对上限之一」（与 STALL_MS_CAP 取较小值）；真正判挂死的是 stall 窗口。

_DEFAULT_AGENT_STALL = 900.0
_DEFAULT_AGENT_STALL_CAP = 3600.0


def agent_stall_ms() -> float:
    """输出空闲窗口（秒）。<=0 关闭 stall 看门狗（回滚到固定墙旧行为）。"""
    try:
        return float(os.environ.get("XIAOLEI_AGENT_STALL_MS", str(_DEFAULT_AGENT_STALL)))
    except (TypeError, ValueError):
        return _DEFAULT_AGENT_STALL


def agent_stall_cap() -> float:
    """绝对总时长上限（秒）。<=0 关闭绝对上限（无界续命，仅 stall 窗口判挂死）。"""
    try:
        return float(os.environ.get("XIAOLEI_AGENT_STALL_MS_CAP", str(_DEFAULT_AGENT_STALL_CAP)))
    except (TypeError, ValueError):
        return _DEFAULT_AGENT_STALL_CAP


async def _stall_watchdog_wait(
    exec_task,
    start: float,
    timeout: float,
    label: str,
    agent_ref_getter,
) -> bool:
    """stall 看门狗等待循环（对齐 Claude Code stallMs：输出空闲才判挂死）。

    返回 True = 任务在墙内完成（成功/失败都算"正常返回"，由调用方判）；
    返回 False = 撞墙/超时，调用方应 cancel exec_task 并走 agent_timeout 分支。

    判定规则（每 POLL 秒轮询一次）：
      1. exec_task.done()  → 立即返回 True（正常完成）；
      2. 绝对上限：now - start > cap（cap = min(timeout, STALL_MS_CAP)，
         两者都 >0 时取较小；STALL_MS_CAP<=0 则 cap=timeout，timeout<=0 则 cap=∞）
         且（stall 开启时）now - last_activity > stall 或 绝对到点 → False。
         简化：绝对上限到点直接 False（防真挂死烧额度）。
      3. stall 窗口：stall>0 且（now - last_activity > stall）→ False（判挂死）。
      4. 否则继续等。

    agent_ref_getter: 无参 callable，返回 last_activity_ref（单元素 list[float]）或 None。
    取不到 ref（agent 没挂 / 非 WorkAgent）→ 退化为纯绝对上限（stall 窗口无效）。

    语义（对齐 Claude Code stallMs）：
      · 绝对上限 = STALL_MS_CAP（默认 3600s），**与 timeout 无关** —— timeout 在
        stall 开启时不再当「执行总时长」，它只是回滚路径（stall 关闭时）的固定墙。
      · 只要 agent 最近 STALL_MS 内有产出（ref 持续刷新）就续命，撞 STALL_MS_CAP
        才砍（防真挂死烧额度）。
      · STALL_MS_CAP<=0 → 关闭绝对上限（无界续命，仅 stall 窗口判挂死）。
      · STALL_MS<=0 时本函数不会被调用（调用方走回滚路径）。
    """
    _stall = agent_stall_ms()
    _cap_env = agent_stall_cap()
    _cap = _cap_env  # 绝对上限单一来源 = env；timeout 不参与（stall 开启语义）
    _poll = 1.0  # 每秒轮询一次（stall 窗口秒级，1s 粒度足够；降低 CPU）

    try:
        while True:
            if exec_task.done():
                return True
            _now = time.time()
            _elapsed = _now - start
            # 绝对上限到点 → False（防真挂死烧额度）
            if _cap > 0 and _elapsed >= _cap:
                logger.warning(
                    "Agent [%s] 撞绝对上限 %.0fs（stall=%.0fs / cap=%.0fs）",
                    label, _cap, _stall, _cap_env,
                )
                return False
            # stall 窗口：只持续产出才续命；连续 stall 秒无产出 → 判挂死
            if _stall > 0:
                _ref = None
                try:
                    _ref = agent_ref_getter()
                except Exception:
                    _ref = None
                if _ref is not None and _ref[0] > 0:
                    _idle = time.monotonic() - _ref[0]
                    if _idle > _stall:
                        logger.warning(
                            "Agent [%s] stall 看门狗命中: 连续 %.0fs 无产出（窗口 %.0fs）→ 判挂死",
                            label, _idle, _stall,
                        )
                        return False
            await asyncio.sleep(_poll)
    except asyncio.CancelledError:
        raise
    except Exception:
        # 看门狗自身异常 → 退化为"等任务完成"（不主动砍 agent，保守）
        logger.warning("Agent [%s] stall 看门狗异常（降级为等待完成）", label, exc_info=True)
        try:
            await exec_task
        except Exception:
            pass
        return True


# ── 三分诊断文案（修⑧, 2026-11-04, 对齐 Claude Code 三分诊断）──────────
# 克拉克三分诊断（官方文档 6 次重启全败后）:
#   · agent stalled on all 6 attempts   → 零产出 → 调大 stall 窗口 (XIAOLEI_AGENT_STALL_MS)
#   · agent lost its reply on all 6 attempts → 流静默 → 调 STREAM_IDLE 对应旋钮
#   · agent abandoned after 6 attempts   → 混合 → 按序列出
# 我们的等价三分类 (按死因 exit_reason 归类):
#   · 零产出类 (no_progress / required_file_missing / completion_contract_unmet /
#     撞 wall 但 0 写) → 建议调大 XIAOLEI_AGENT_MIN_PROGRESS_T 或 XIAOLEI_AGENT_STALL_MS,
#     或换更快的 provider (provider 慢 → 节点预算内有效产出机会不足);
#   · 静默类 (llm_timeout / llm_unavailable_suspended / agent_timeout 撞 wall) →
#     建议调大 XIAOLEI_AGENT_STALL_MS / XIAOLEI_AGENT_STALL_MS_CAP, 或查 429 冷却
#     (XIAOLEI_AGENT_429_PAUSE_CAP), 或换 provider;
#   · 验证/契约类 (verification_failed / verification_selftest_failed /
#     verification_html_not_runnable / verification_claim_unbacked /
#     subagent_verification_missing / data_reference_missing)
#     → 建议检查任务要求的验证器/测试是否真跑了, 或任务要求本身不合理 (要求量 >> 预算)。
# 混合类 (多 reason 叠加) → 按序列出, 每条给一个建议。
_CLASSICAL_ZERO = (
    "no_progress", "required_file_missing", "completion_contract_unmet",
)
_CLASSICAL_SILENT = (
    "llm_timeout", "llm_unavailable_suspended", "agent_timeout", "llm_error",
    # 2026-11-15 (P2): 工具预算到点 —— 不是任务失败，重派时加大工具 timeout。
    "tool_timeout",
)
_CLASSICAL_VERIFY = (
    "verification_failed", "verification_selftest_failed",
    "verification_html_not_runnable",
    "verification_claim_unbacked", "subagent_verification_missing",
    "data_reference_missing",
)
_CLASSICAL_ADVICE = {
    "zero": (
        "零产出类死因 — 建议: ① 调大 XIAOLEI_AGENT_MIN_PROGRESS_T (默认 120s) 给慢模型"
        "更多首调余量; ② 调大 XIAOLEI_AGENT_STALL_MS (默认 900s) 防误判全静; "
        "③ 换更快的 provider (provider 慢 → 节点预算内有效产出机会不足)。"
    ),
    "silent": (
        "静默类死因 — 建议: ① 若不是工具超时: 调大 XIAOLEI_AGENT_STALL_MS (默认 900s) / "
        "XIAOLEI_AGENT_STALL_MS_CAP (默认 3600s); ② 若 diagnostic 写着 tool_timeout: "
        "命令是被 timeout 预算砍的, 重派时把该命令的 timeout 调大 (≤600s, 上限不是"
        "预期耗时) 重发, 不是任务失败; ③ 查 429 冷却 "
        "(XIAOLEI_AGENT_429_PAUSE_CAP 默认 90s, 冷却期内盲目重派只会再撞一次); "
        "④ 换 provider 或充值 (欠费拉黑见 provider_billing_dead.json)。"
    ),
    "verify": (
        "验证/契约类死因 — 建议: ① 检查任务要求的验证器/测试是否真跑了 "
        "(证据门要求「改动之后有通过的验证器记录」); ② 任务要求量是否 >> 节点预算 "
        "(要求量预算缺失, 见 P1-3); ③ 换更强的模型 (弱模型难完成多步骤验证链)。"
    ),
}


def _three_way_diagnosis(ar) -> str:
    """修⑧: 按死因序列出三分诊断文案 + 建议调哪个 env。

    纯函数, 只读 ar.exit_reason / ar.error / ar.diagnostic, 永不抛。
    混合类 (多 reason 叠加, 如 min_progress 早判后重派仍撞 stall) → 按序列出。
    无任何已知 reason → 空串 (调用方不附加, 避免噪音)。
    """
    if ar is None:
        return ""
    _reason = str(getattr(ar, "exit_reason", "") or "").strip()
    if not _reason:
        return ""
    _classes = []
    if _reason in _CLASSICAL_ZERO:
        _classes.append("zero")
    if _reason in _CLASSICAL_SILENT:
        _classes.append("silent")
    if _reason in _CLASSICAL_VERIFY:
        _classes.append("verify")
    if not _classes:
        # 未知 reason (如 user_aborted / loop_detected) → 不诊断, 避免噪音
        return ""
    _label_map = {"zero": "零产出", "silent": "静默", "verify": "验证/契约"}
    _lines = [f"三分诊断: {', '.join(_label_map.get(c, c) for c in _classes)}"]
    for c in _classes:
        _advice = _CLASSICAL_ADVICE.get(c, "")
        if _advice:
            _lines.append(f"  · {_advice}")
    return "\n".join(_lines)


def _attach_three_way_diagnosis(ar: "AgentResult") -> "AgentResult":
    """修⑧: 失败且非用户中止 → 附加三分诊断到 diagnostic (成功/用户中止 no-op)。

    红线: 只追加不覆盖 (ar.diagnostic 已有内容保留); 用户中止类 (user_aborted /
    interrupted_by_agent) 不诊断 (用户主动, 不是系统故障)。

    注解必须写成字符串 (2026-11-05): `AgentResult` 定义在本函数**之后** (L465),
    Python ≤3.13 在 def 时立即求值注解 → 模块 import 直接 NameError
    （`python -m pytest` 走 .venv 的 3.13 时整套 52 个文件全红；
    3.14 因 PEP 649 延迟求值才看不出问题）。
    """
    if ar is None:
        return ar
    if ar.success:
        return ar
    _reason = str(getattr(ar, "exit_reason", "") or "")
    if _reason in ("user_aborted", "interrupted_by_agent", "loop_detected"):
        return ar  # 用户意图 / 结构性死循环 → 不诊断
    _diag = _three_way_diagnosis(ar)
    if not _diag:
        return ar
    _existing = str(getattr(ar, "diagnostic", "") or "")
    ar.diagnostic = (_existing + "\n" + _diag) if _existing else _diag
    logger.info("Agent [%s] 三分诊断附加: %s", getattr(ar, "label", ""), _reason)
    return ar


def clamp_agent_timeout(raw: Any, label: str = "") -> float:
    """把任意来源的 agent 超时钳到下限; 非法值回退到下限。"""
    _min = min_agent_timeout()
    try:
        _t = float(raw)
    except (TypeError, ValueError):
        _t = _min if _min > 0 else 300.0
    if _min > 0 and _t < _min:
        logger.warning(
            "Agent [%s] timeout=%s 低于下限 %.0fs (单次 ReAct 至少 1 次 LLM 调用,"
            " 实测 60-150s) → 已钳制", label or "?", raw, _min,
        )
        _t = _min
    return _t



# ── 交付物存在性: 救回"写完了但空转收尾"的节点 ──────────────────────────
# 2026-10-28 真机（⑩ run 1793195749）: design_arch 已经把
# /tmp/pat10/design_arch_design.md 写出来（快照 error 里都列了路径），
# 收尾却是 idle_round_limit（无进展停住）→ success=False →
# $dag 把整条下游（engine / blocks / renderer / index）全判 skipped，
# 最终"1 个 agent: 0 完成 / 1 失败"，产物只剩一个设计文档。
# 语义: 写入行为本身就是完成声明（与 react_core 正向完成信号门同口径）；
# 空转只是"多余的轮次"，不该否定已落盘的交付物。
# 只在"无进展类"收尾上生效 —— missing_deliverable / llm_error / crashed 不救。
_DELIVERABLE_SAVED_REASONS = ("idle_round_limit", "no_progress_8_rounds", "round_limit")
_ARTIFACT_PATH_RE = re.compile(
    r"(?:/|~/)[\w.\-/]+\.(?:md|markdown|html|htm|js|mjs|css|json|py|txt)\b"
)


def _deliverables_saved(prompt: str, since: float, slack: float = 5.0) -> List[str]:
    """从 prompt 里提取产物路径，返回本次执行后已存在且非空的那些。"""
    out: List[str] = []
    for m in _ARTIFACT_PATH_RE.finditer(prompt or ""):
        path = os.path.expanduser(m.group(0))
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_size > 0 and st.st_mtime >= since - slack:
            if path not in out:
                out.append(path)
    return out

@dataclass
class AgentResult:
    """子Agent执行结果"""
    success: bool = False
    output: Any = None
    error: Optional[str] = None       # deprecated: 使用 diagnostic + exit_reason 替代
    diagnostic: Optional[str] = None  # 非致命诊断信息（如空转12轮但已有输出）
    exit_reason: str = ""             # 精确退出原因
    execution_time: float = 0.0
    label: str = ""
    agent_id: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def text(self) -> str:
        output = self.output
        if isinstance(output, str):
            return output
        if isinstance(output, dict):
            for k in (
                "final_answer",
                "answer",
                "output",
                "result",
                "text",
                "summary",
                "report",
            ):
                v = output.get(k)
                if v and isinstance(v, (str, int, float)):
                    return str(v)
            return str(output)
        if isinstance(output, list):
            texts = []
            for item in output:
                if isinstance(item, dict):
                    for k in ("text", "result", "content", "summary"):
                        v = item.get(k)
                        if v:
                            texts.append(str(v)[:300])
            if texts:
                return "\n".join(texts)
            return str(output)[:2000]
        return str(output or "")

    def __bool__(self):
        return self.success


async def agent(
    prompt: str,
    opts: Optional[Dict] = None,
    *,
    subagent_type: Optional[str] = None,
) -> AgentResult:
    """启动一个子 Agent 执行子任务。

    从 AgentPool 借 WorkAgent，执行完归还。

    支持官方风格语法：agent("问题", subagent_type="Explore")

    Args:
        prompt: 子任务描述
        opts:
            label:     显示标签
            timeout:   超时秒数（默认 120）
            schema:    JSON Schema dict
            model:     LLM 模型名
        subagent_type: （关键字参数）Subagent 类型名，如 "Explore", "Plan"

    Returns:
        AgentResult
    """
    opts = opts or {}
    merged_opts = dict(opts)

    # 处理 subagent_type
    if subagent_type is None:
        # 兼容旧的 agentType
        subagent_type = opts.get("agentType") or opts.get("agent_type")

    if subagent_type:
        # 从 SubagentRegistry 分派
        from core.multi_agent_v2.workflow.subagent.registry import (
            get_subagent_registry,
        )

        registry = get_subagent_registry()
        profile = registry.dispatch(subagent_type)
        # 合并 profile 到 opts
        profile_opts = profile.to_opts()
        for key, value in profile_opts.items():
            if key not in merged_opts:
                merged_opts[key] = value
        # 如果有 initial_prompt 或 body，加入 prompt
        if profile.initial_prompt:
            prompt = f"{profile.initial_prompt}\n\n{prompt}"
        if profile.body:
            prompt = f"{profile.body}\n\n{prompt}"
        # 如果没有 label，用 profile name
        if "label" not in merged_opts:
            merged_opts["label"] = profile.name

    label = merged_opts.get("label", prompt[:40])
    # P4: 超时钳到下限 — LLM 生成的脚本/子代理派发都可能传 30s 这种拍脑袋值
    timeout = clamp_agent_timeout(merged_opts.get("timeout", 300), str(label))
    merged_opts["timeout"] = timeout
    ar = await _execute_agent(prompt, label, timeout, merged_opts)
    return ar


def _mechanical_failure_summary(
    session_id: str,
    error: str = "",
    max_chars: int = 1400,
) -> str:
    """编排节点失败时的机械交代 — 零 LLM，只陈述账本里的事实。

    2026-10-27 真机 (`/orchestrate` 受控超时探针, session ex_191cd1df):
    JS 编排路径的 `agent()` 走 `_execute_agent` → WorkAgent → run_react，
    **不经 spawn.py**。超时被 asyncio.wait_for 掐断后 AgentResult 只剩一句
    "超时" / "LLM 调用超时"，output 为空 —— 主代理拿不到任何"它读过什么"的
    线索，只能自己从头再读一遍（用户现场抱怨的正是这个）。spawn.py 里那份
    机械兜底只覆盖 task/orchestrate **工具**路径，管不到这里。

    数据源: 该 agent 会话的 role=tool 行（WorkAgent 用 agent_id 当
    session_id）。C8 起 JSONL-first（`session_rows_any_user`），无账本的
    老会话落 SQLite `StandardSessionDB.get_messages` 兜底。
    从中还原读过/写过哪些文件、跑过哪些命令。没有工具行 → 返回空串（不脑补）。
    """
    if not session_id:
        return ""
    try:
        import re as _re

        from core.memory.conversation_ledger import session_rows_any_user

        # C8: JSONL-first — 子代理会话的工具流水全量在账本（C7），
        # 老会话（无账本条目）才落 SQLite 兜底。行形状同 SQLite row
        # （tool_data.tool_name/success/args），下方还原逻辑零改动。
        rows = session_rows_any_user(session_id, limit=200)
        if not rows:
            from core.memory.session_db_standard import StandardSessionDB

            rows = StandardSessionDB().get_messages(session_id, limit=200)
    except Exception:
        return ""
    tools = [r for r in rows if str(r.get("role") or "") == "tool"]
    if not tools:
        return ""

    _READ_TOOLS = {"read_file", "read_files", "search_files", "grep", "execute_shell"}
    _WRITE_TOOLS = {"write_file", "edit_file", "apply_patch"}

    reads: List[str] = []
    writes: List[str] = []
    ok_n = fail_n = 0
    last_ok = ""
    for r in tools:
        td = r.get("tool_data")
        if not isinstance(td, dict):
            td = {}
        name = str(td.get("tool_name") or "")
        if not name:
            _m = _re.match(r"\[([A-Za-z_]+)\]", str(r.get("content") or ""))
            name = _m.group(1) if _m else "?"
        if td.get("success"):
            ok_n += 1
        else:
            fail_n += 1
        _args = td.get("args")
        _blob = _args if isinstance(_args, str) else json.dumps(_args or {}, ensure_ascii=False)
        # 从参数里抓绝对路径（read_file 的 path / execute_shell 的 command 里的文件）
        _paths = [p for p in _re.findall(r"(/[^\s'\"()<>|;]+)", _blob)
                  if "/" in p and not p.startswith("/dev/")]
        if name in _READ_TOOLS:
            for p in _paths[:2]:
                if p not in reads:
                    reads.append(p)
        elif name in _WRITE_TOOLS:
            for p in _paths[:2]:
                if p not in writes:
                    writes.append(p)
        if td.get("success") and name:
            _snip = str(r.get("content") or "").replace("\n", " ").strip()
            if _snip:
                last_ok = f"{name}: {_snip[:160]}"

    lines = [
        "## 该节点失败前的执行痕迹（机械汇总，不是模型结论）",
        f"- 失败原因: {str(error or '未知')[:160]}",
        f"- 工具调用 {len(tools)} 次（成功 {ok_n} / 失败 {fail_n}）",
    ]
    if reads:
        lines.append("- 已读取/查看: " + ", ".join(reads[:8])[:700])
    if writes:
        lines.append("- 已写入: " + ", ".join(writes[:8])[:500])
    if last_ok:
        lines.append("- 最后成功的操作: " + last_ok)
    lines.append(
        "注：以上是机械记录。下游节点可 query_peers 查上述操作、followup_task 定点补缺口"
        "（对等直连, 主 agent 不经中转述）；需完整结论就重跑该节点，不要从头重读。"
    )
    out = "\n".join(lines)
    return out[:max_chars]


def _attach_mechanical_summary(ar: AgentResult, fallback_sid: str = "") -> AgentResult:
    """失败且无 output 时挂上机械交代（success 保持 False，不假完成）。"""
    try:
        if ar.success or str(ar.output or "").strip():
            return ar
        _sid = str(getattr(ar, "agent_id", "") or "") or fallback_sid
        _mech = _mechanical_failure_summary(_sid, ar.error or "")
        if not _mech:
            return ar
        ar.output = _mech
        _md = dict(ar.metadata or {})
        _md["mechanical_fallback"] = True
        ar.metadata = _md
        logger.warning(
            "编排节点 [%s] 失败无输出 → 机械交代兜底 (%d 字符, 会话 %s)",
            getattr(ar, "label", "") or "?", len(_mech), _sid,
        )
    except Exception:
        pass
    return ar


# ── min_progress 早判（修④, 2026-11-04, P1-1）────────────────────────
# 弱模型「假活」现场 (P1-1): stallMs 看门狗只判「连续 N 秒无任何产出」——
# 弱模型 15min 里跑了 2 次工具、写了 0 个必需文件，**看起来是活的**，拖满
# 900s/3600s 才死于契约门（18:48 国际象棋 run: 游戏对象节点 18:48:21 跑 2 次
# 工具后空 4m6s，最后 completion_contract_unmet）。
#
# 修法 (克拉克口径: 工具在飞 = 非空闲 defer): 在 stall 轮询里加「空闲且零产出」
# 早判 —— 节点起跑 T 秒内 idle > T 且 0 个必需文件落盘 → no_progress 提前止损,
# 不拖满 900s/3600s。T 仅对「必需文件类」任务 (extract_expected_write_paths 非空)
# 生效; 非必需文件类 (分析/纯文本) 维持 900s stall 窗口, 零产出合法不误杀。
# 活动戳只在「工具批成功 / LLM 成功」时刷新 (react_core._touch_agent_activity),
# 38min 持续写单文件的场景每 40~128s 刷一次 → idle 恒 < T, 永不命中早判。
# no_progress ∈ 修①契约白名单 → 定向重派 (独立预算 + 同失败早停)。
#
# 三个 env (全部 0 = 关回滚):
#   · XIAOLEI_AGENT_MIN_PROGRESS_T      空闲/零写盘窗口秒数, 默认 240。<=0 关 min_progress。
#   · XIAOLEI_AGENT_MIN_PROGRESS_GRACE  起跑豁免秒数, 默认 45 (= 该 provider 实测
#     首调 LLM ~127.7s 的保守地板, 起跑 45s 内 idle 不判死, 给首调 LLM 留余量)。
#   · XIAOLEI_AGENT_MIN_PROGRESS_CAP     早判最大存活秒数, 默认 600 (= 旧 900s stall
#     的 ~2/3 止损线)。即使 T 调很大, 节点也最多多拖 CAP 秒就止损, 不会无限延后。
# 三者同时 > 0 才启用 (缺一个 = 回滚旧行为, 宁漏勿误杀)。
#
# 2026-11-05 (批 4 修⑩): 判据补上「真的写盘了吗」。
#   现场 run 1793803589: chess_render 49s 写好 renderer.js (22261 字符)、
#   chess_sound 24s 写好 sounds.js, 两个都在 121s 被判「必需文件类 0 写」掐断 ——
#   因为旧判定只有 `idle > T`，签名里根本没有写入计数/时间戳，「0 写」只是注释口径。
#   现在: `write_age_s` (None = 起跑后从未写盘) 与 idle 联合判定, 并在 CAP 上也用
#   同一判据 —— 持续写盘的长任务不再被 600s 硬砍 (对齐 stallMs 的「有产出就续命」)。
#   T 默认 120 → 240: 本机 LLM p95 ≈70s, 节点首次写盘前通常要 2-3 次调用,
#   120s 只够 1.5 次。
_DEFAULT_MIN_PROGRESS_T = 240.0
_DEFAULT_MIN_PROGRESS_GRACE = 45.0
_DEFAULT_MIN_PROGRESS_CAP = 600.0


def min_progress_t() -> float:
    """min_progress 空闲窗口（秒）。<=0 关闭 min_progress 早判（回滚旧行为）。"""
    try:
        return float(os.environ.get("XIAOLEI_AGENT_MIN_PROGRESS_T",
                                   str(_DEFAULT_MIN_PROGRESS_T)))
    except (TypeError, ValueError):
        return _DEFAULT_MIN_PROGRESS_T


def min_progress_grace() -> float:
    """min_progress 起跑豁免（秒）。起跑前 GRACE 秒内 idle 不判死（给首调 LLM 留余量）。"""
    try:
        return float(os.environ.get("XIAOLEI_AGENT_MIN_PROGRESS_GRACE",
                                   str(_DEFAULT_MIN_PROGRESS_GRACE)))
    except (TypeError, ValueError):
        return _DEFAULT_MIN_PROGRESS_GRACE


def min_progress_cap() -> float:
    """min_progress 早判最大存活（秒）。节点最多多拖 CAP 秒就止损，即使 T 调很大。"""
    try:
        return float(os.environ.get("XIAOLEI_AGENT_MIN_PROGRESS_CAP",
                                   str(_DEFAULT_MIN_PROGRESS_CAP)))
    except (TypeError, ValueError):
        return _DEFAULT_MIN_PROGRESS_CAP


def _min_progress_watchdog_kill(
    idle_s: float,
    elapsed: float,
    t: float,
    grace: float,
    cap: float,
    is_required: bool,
    write_age_s: "float | None" = None,
) -> bool:
    """min_progress 早判纯函数 — 给定运行时指标, 返回 True = 应立即判死 (no_progress)。

    判定 (克拉克口径: 工具在飞 = 非空闲 defer, idle 已排除在飞; 活动戳只在
    工具批成功/LLM 成功时刷, 弱模型 40~128s 间隔的「偶有活动」不会续命):
      1. 全部旋钮 > 0 (T / GRACE / CAP 都开), 否则回滚 (return False);
      2. 必需文件类任务 (is_required), 非必需文件类 (分析/纯文本) 不判;
      3. 起跑豁免: elapsed < GRACE → 不判 (给首调 LLM 留余量, 首调 ~127.7s 期间
         活动戳停在起跑点, idle 恒 = elapsed, 不豁免会起跑 45s 就误判);
      4. 最大存活: elapsed >= CAP **且 CAP 窗口内零写盘** → 判死
         (2026-11-05 修⑩: 旧实现无条件砍, 会把「持续写盘的长任务」在 600s 砍死);
      5. 空闲窗口: idle_s > T **且** 距上次写盘 > T (或从未写盘) → 判死。

    `write_age_s` 语义 (2026-11-05 批 4 修⑩):
      · None / 缺省 = 起跑后**从未**写过盘 (WorkAgent.last_write_ref 仍是 [0.0]);
      · 数值 = 距最后一次成功 write_file/edit_file 的秒数。
    为什么必须加这一维: `idle` 只看「有没有动静」, 读文件也算动静 ——
    现场 run 1793803589 里两个节点**已经写盘成功**仍被判「0 写」掐断, 反过来
    「一直读文件假装干活」的节点永远不会被判死 (正是本判据想治的场景)。

    与 stallMs 的关系: 本函数只看「必需文件类 + 空闲且零写盘」, 与 stallMs 的
    「全静 N 秒」互补 (stall=全静 900s, min_progress=假活 T=240s 提前止损);
    两者都走 _stall_watchdog_wait_min_progress 的 False 出口, 但 min_progress
    命中时调用方翻判 exit_reason = no_progress (进①白名单定向重派), 撞
    stall/cap 则维持 agent_timeout (LLM 类重派路)。
    """
    if t <= 0 or grace < 0 or cap <= 0:
        return False  # 任一旋钮关 → 回滚旧行为 (宁漏勿误杀)
    if not is_required:
        return False  # 非必需文件类 → 零产出合法 (分析/纯文本答复任务)
    if elapsed < grace:
        return False  # 起跑豁免: 首调 LLM 还没回, idle 不算
    _no_recent_write = write_age_s is None or write_age_s > t
    if elapsed >= cap and (write_age_s is None or write_age_s >= cap):
        return True  # CAP 窗口内零写盘 → 止损 (持续写盘的长任务续命)
    if idle_s > t and _no_recent_write:
        return True  # T 秒内既没动静也没写盘 → 止损
    return False


def make_min_progress_check(task_desc: str) -> bool:
    """计算「任务正文是否可提取必需文件」(min_progress 早判的 is_required 标志)。

    与契约层同源 (extract_expected_write_paths, 含脚手架剥离), 非必需文件类
    (分析/纯文本) 返回 False → min_progress 不生效 (零产出合法不误杀)。
    数据源异常 → 返回 False (保守, 不判死)。
    """
    try:
        from core.multi_agent_v2.agents.completion_contract import (
            extract_expected_write_paths,
        )
        _required = extract_expected_write_paths(task_desc or "")
    except Exception:
        _required = []
    return bool(_required)


async def _stall_watchdog_wait_min_progress(
    exec_task,
    start: float,
    timeout: float,
    label: str,
    agent_ref_getter,
    _mp_check: bool,
    write_ref_getter=None,
) -> "bool | tuple[bool, str]":
    """stall 看门狗 + min_progress 早判 二合一轮询。

    每 POLL 秒轮询一次, 同时评估:
      · min_progress 早判 (必需文件类 0 写 + 空闲超 T / 超 CAP) → False;
      · stall 窗口 (连续 STALL_MS 无产出) → False;
      · 绝对上限 (now - start > cap) → False;
      · exec_task.done() → True (正常完成)。

    min_progress_check: bool, 任务正文是否可提取必需文件 (make_min_progress_check
      首跑算一次)。False 时 min_progress 不生效, 只走 stallMs/cap。
          (False, reason) = 撞墙, reason ∈ {"no_progress", "stall", "cap", "agent_timeout"}。
    调用方按 reason 翻判 exit_reason: no_progress → 进①契约白名单定向重派;
    stall/cap → 维持 agent_timeout (LLM 类重派路, 撞墙 ×2 墙)。
    """
    _stall = agent_stall_ms()
    _cap_env = agent_stall_cap()
    _cap = _cap_env  # 绝对上限单一来源 = env (stall 开启语义)
    _mp_t = min_progress_t()
    _mp_grace = min_progress_grace()
    _mp_cap = min_progress_cap()
    _poll = 1.0

    try:
        while True:
            if exec_task.done():
                return True, ""
            _now = time.time()
            _elapsed = _now - start
            # ── min_progress 早判 (必需文件类: 空闲 + 零写盘) ──
            if _mp_t > 0 and _mp_check:
                _mp_idle = _idle_since_last_activity(agent_ref_getter, start)
                _mp_wage = (_idle_since_last_write(write_ref_getter)
                            if write_ref_getter is not None else None)
                if _min_progress_watchdog_kill(
                    _mp_idle, _elapsed, _mp_t, _mp_grace, _mp_cap,
                    _mp_check, _mp_wage,
                ):
                    logger.warning(
                        "Agent [%s] min_progress 早判命中: 必需文件类空闲且零写盘, "
                        "idle=%.0fs write_age=%s elapsed=%.0fs "
                        "(T=%.0f GRACE=%.0f CAP=%.0f) → no_progress 提前止损",
                        label, _mp_idle,
                        ("never" if _mp_wage is None else f"{_mp_wage:.0f}s"),
                        _elapsed, _mp_t, _mp_grace, _mp_cap,
                    )
                    print(
                        f"    \033[33m⚠️ {label} min_progress 早判: 空闲且零写盘 "
                        f"(idle {_mp_idle:.0f}s, "
                        f"{'从未写盘' if _mp_wage is None else f'{_mp_wage:.0f}s 未写盘'})"
                        f" → no_progress\033[0m",
                        flush=True,
                    )
                    return False, "no_progress"
            # ── stall 窗口 (连续 STALL_MS 无产出) ──
            if _stall > 0:
                _ref = None
                try:
                    _ref = agent_ref_getter()
                except Exception:
                    _ref = None
                if _ref is not None and _ref[0] > 0:
                    _idle = time.monotonic() - _ref[0]
                    if _idle > _stall:
                        logger.warning(
                            "Agent [%s] stall 看门狗命中: 连续 %.0fs 无产出"
                            "（窗口 %.0fs）→ 判挂死",
                            label, _idle, _stall,
                        )
                        return False, "stall"
            # ── 绝对上限 (now - start > cap) ──
            if _cap > 0 and _elapsed >= _cap:
                logger.warning(
                    "Agent [%s] 撞绝对上限 %.0fs（stall=%.0fs / cap=%.0fs）",
                    label, _cap, _stall, _cap_env,
                )
                return False, "cap"
            await asyncio.sleep(_poll)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Agent [%s] 看门狗异常（降级为等待完成）", label, exc_info=True)
        try:
            await exec_task
        except Exception:
            pass
        return True, ""


def _idle_since_last_activity(agent_ref_getter, start: float) -> float:
    """算 agent 距最近一次产出的空闲秒数 (min_progress 早判用)。

    活动戳数据源 = agent.last_activity_ref[0] (react_core._touch_agent_activity
    在工具批成功 / LLM 成功回复时刷, 单调递增 time.monotonic())。
    没挂 ref (非编排场景 / fake agent) → 退化为「从起跑到现在」的全程 idle
    (最保守: 整段都算空闲, min_progress 必然在 T 到点判死 — 这是 fake agent
    的已知限制, 测试里 fake agent 要么挂 ref 要么把 MIN_PROGRESS_T=0 关早判)。
    """
    _ref = None
    try:
        _ref = agent_ref_getter()
    except Exception:
        _ref = None
    if _ref is not None and _ref[0] > 0:
        return time.monotonic() - _ref[0]
    # 没 ref: 退化为全程 idle (保守, 必判死)
    return time.time() - start


def _idle_since_last_write(write_ref_getter) -> "float | None":
    """算距最近一次**真写盘** (write_file/edit_file 成功) 的秒数 (2026-11-05 批 4 修⑩)。

    返回 None = 起跑后从未写过盘 (WorkAgent.execute 置 last_write_ref=[0.0],
    react_core._touch_agent_write 写成功才赋值); 另外 getter 缺失/异常也返回
    None (保守按「没写过」判, 与修⑩之前的行为一致, 不会因为数据源坏掉而多杀)。
    """
    if write_ref_getter is None:
        return None
    _ref = None
    try:
        _ref = write_ref_getter()
    except Exception:
        _ref = None
    if _ref is not None and _ref[0] > 0:
        return time.monotonic() - _ref[0]
    return None


# ── 契约/验证类重派白名单（修①, 2026-11-04, P0-1）──
# 根因: 这些「可修复类」exit_reason 旧实现不在重派白名单（白名单只认
# llm_*/agent_timeout）→ 单节点「没落盘 / 验证没过 / 零产出」不重派，直接拖垮整条
# DAG（11-03 chess_architext 现场）。修法: 进一次性定向重派（注入
# _with_retry_directive），独立预算不与 LLM 3 次共享。
# 对照 Claude Code: 它没有等价完成门（stall 自动重启 5 次 + 三分诊断），契约类重派
# 语义是自定的 —— 必须带定向指令、永不裸重派（裸重派循环撞同一堵墙）。
_CONTRACT_FAILOVER_REASONS = (
    "completion_contract_unmet",
    "verification_failed",
    "verification_selftest_failed",
    "verification_html_not_runnable",
    "verification_claim_unbacked",
    "subagent_verification_missing",
    "data_reference_missing",
    "required_file_missing",
    "no_progress",
    # 2026-11-15 (P2): 工具预算到点（execute_shell/execute_python 被 timeout 砍）→
    # 重派一次，但带「加大 timeout 重发同一条命令」的定向指令（不换写法重做）。
    "tool_timeout",
    # 2026-11-20: 交付验收（AI 质检）3 次预算耗尽 → 定向重派一次，判词随
    # ar.error（"质检未通过: {判词}"）带进新会话 prompt（_with_retry_directive）。
    # 根因: 旧实现质检失败既不在本白名单也不在 LLM 白名单 → failover 循环
    # `if not (_reason_is_llm or _reason_is_contract): break` 立即退出，判词
    # 只落在账本一行，执行侧（新会话）盲跑 —— 与会内 _quality_last_feedback
    # 死变量同根（超级玛丽「游戏对象」三连 FAIL 现场）。
    "quality_check_failed",
    # 2026-11-30 T2: 不变量自检违例 — 交付网格违背 agent 自己声明的不变量
    # (反例坐标在 message)。重派带定向指令「按违例坐标实质修改」, 同质检回炉链。
    "invariant_violation",
)
# 永不重派（不进上述两个白名单, 天然排除）: user_aborted / interrupted_by_agent /
# loop_detected（用户意图 / 结构性死循环）/ production_gate_no_deliverable（主代理
# 语义）/ verification_stale（软门, 非终局）。

# ── 第三期③: 失败分类 + 重派策略绑定（2026-11-17）──
# 旧 checker_fail 钩子只带 exit_reason, 状态机二分类(NEEDS_REWORK/FAILED)回答不了
# 「哪类失败、该用什么策略」。这里把 exit_reason 映射成结构化 failure_class +
# strategy, 落到回炉单供调度/审计读取; 核心重派仍走既有老路径（零行为变化）。
_FAILURE_CLASS_BY_REASON = {
    "completion_contract_unmet": "contract_mismatch",
    "no_progress": "contract_mismatch",
    "data_reference_missing": "dependency_missing",
    "required_file_missing": "dependency_missing",
    "subagent_verification_missing": "dependency_missing",
    "tool_timeout": "timeout_lost",
    "agent_timeout": "timeout_lost",
    "verification_failed": "artifact_verification_failed",
    "verification_selftest_failed": "artifact_verification_failed",
    "verification_html_not_runnable": "artifact_verification_failed",
    "verification_claim_unbacked": "artifact_verification_failed",
    # 2026-11-20: 交付验收（AI 质检）失败同属「产物没过关」→ 回炉，
    # 不是 fail_fast（否则第三期③ 台账会把质检失败记成"直接失败"）。
    "quality_check_failed": "artifact_verification_failed",
    # 2026-11-30 T2: 不变量自检违例同属「产物没过关」→ 回炉（同质检回炉链）。
    "invariant_violation": "artifact_verification_failed",
}
_STRATEGY_BY_CLASS = {
    "contract_mismatch": "rework",
    "dependency_missing": "wait_dependency",
    "timeout_lost": "rework",
    "artifact_verification_failed": "rework",
    "arbitration_dispute": "escalate_arbitration",
    "other_hard_failure": "fail_fast",
}


def classify_failure(ar: Any) -> Dict[str, str]:
    """把一次失败的 AgentResult 归类成 {failure_class, strategy}（第三期③）。

    仲裁类 metadata 优先: 主席已就本次失败下过裁决（chair_arbitration.decision
    非 noop）→ 归 arbitration_dispute / escalate_arbitration, 而不是按表面 exit_reason。
    未知/空 exit_reason → other_hard_failure / fail_fast（保守: 不盲目回炉）。
    """
    meta = getattr(ar, "metadata", None) or {}
    if isinstance(meta, dict):
        _arb = meta.get("chair_arbitration")
        if isinstance(_arb, dict):
            _dec = str(_arb.get("decision") or "").strip().lower()
            if _dec and _dec != "noop":
                return {"failure_class": "arbitration_dispute",
                        "strategy": "escalate_arbitration"}
    _reason = str(getattr(ar, "exit_reason", "") or "").strip()
    _fc = _FAILURE_CLASS_BY_REASON.get(_reason, "other_hard_failure")
    return {"failure_class": _fc,
            "strategy": _STRATEGY_BY_CLASS.get(_fc, "fail_fast")}


_RETRY_DIRECTIVES = {
    "completion_contract_unmet": (
        "上一轮未满足完成契约（必需产物没落盘 / 缺字段）。先逐项核对任务描述里的"
        "「写入 …」要求，用 write_file 把每个必需文件写到全路径，再重跑任务要求的"
        "测试/验证并贴最后一次的通过输出。"
    ),
    "verification_failed": (
        "上一轮验证器（verify.sh / pytest / npm test …）未通过。定位失败点，修复后"
        "重跑验证器，贴出最后修改之后的通过输出；不许跳过验证步骤直接收尾。"
    ),
    "verification_selftest_failed": (
        "上一轮交付物的 __main__ 自测入口没运行 / 自测失败。运行该交付物自带的自测"
        "（执行脚本、让全部用例通过），贴出输出，再声明完成。"
    ),
    "verification_html_not_runnable": (
        "上一轮可运行 HTML 交付物入口/引用对不上（写得出但跑不起来）。先对齐三处："
        "① JS 里各模块末尾暴露的全局名（global./window./self. 赋值）与 HTML 启动"
        "脚本探测的名字（window.X）取交集，探测名全部落空就改用真实暴露名或补上赋值；"
        "② JS 里 getElementById('X') 的目标 X 必须与 HTML 里的 id/class 一致，对不上"
        "就改 HTML 的元素 id 或在 JS 里加 querySelector 兜底；③ HTML <script src> 引用的"
        "每个 JS 都要已写进同一目录。改完在浏览器实际打开确认可运行再声明完成。"
    ),
    "verification_claim_unbacked": (
        "上一轮交付声称「验证通过 / 测试通过」但没有改动之后真实运行验证器的通过记录。"
        "真正重跑验证器并贴出通过输出，不许用文字声称代替。"
    ),
    "subagent_verification_missing": (
        "上一轮子代理交付缺失 / 验证记录缺失。让子代理真实补做 write_file / 验证步骤，"
        "核对交付物并贴出证据。"
    ),
    "data_reference_missing": (
        "上一轮实抓到了具体条目，但交付物零引用。把实抓到的具体条目（数值 / 名称 / "
        "URL，逐条）写进交付物，让数据可被追溯。"
    ),
    "required_file_missing": (
        "上一轮必需的交付文件没落盘。先用 write_file 把每个必需文件写到全路径（逐项"
        "核对任务描述里的「写入 …」要求），再重跑任务要求的验证并贴出通过输出。"
    ),
    "no_progress": (
        "上一轮零产出。先定位任务描述里哪些必需文件还没写，逐个用 write_file 补齐，"
        "再跑验证；不要从头重做整个任务，不要重读全部文件。"
    ),
    "tool_timeout": (
        "上一轮有命令/脚本因 timeout 预算到点被中断（不是命令本身失败，输出已保留）。"
        "把同一条命令的 timeout 加大（调大，≤600s；超时是上限不是预期耗时，"
        "命令早完成会立刻返回）重发；或把长命令拆成几段分别执行。"
        "若下方出现【已自动转后台】块，其中列出的命令**不要重发**（进程还在跑，"
        "重发 = 双开同一份活），按块内说明改用 wait_shell 拉结果。"
        "不要换个写法重跑同一件事，也不要因为「超时」就判定任务失败。"
    ),
    "quality_check_failed": (
        "上一轮交付未通过验收质检（连续催改仍不过）。先弄清下方质检判词指出的"
        "具体问题，针对判词实质修改交付物/正文（不许换措辞重复旧内容）；"
        "若问题在已写文件里，先 read_file 核对文件内容再修，修完重述交付。"
    ),
    "invariant_violation": (
        "上一轮交付违背了你自己声明的不变量（完成门逐格求值出反例坐标）。"
        "按下方反例坐标定位实质修改交付网格，使该不变量全格成立，再 self_check "
        "确认通过、重述交付；不许换谓词迁就旧答案。"
    ),
}


def _failure_sig(ar) -> str:
    """失败签名: 同 reason + 同 diagnostic → 重派也必撞同一堵墙（早停判定）。

    2026-12-03 Phase1: 判词带结构化根因标签时, 签名优先用
    `reason|根因类别|违反规格`, 使"判词措辞不同但根因相同"也能早停（治
    "每次换句话重交、同根因反复烧预算"）。无标签时退回原 reason+diagnostic,
    既有同签名早停语义逐字不变。
    """
    _reason = ar.exit_reason or ""
    _diag = getattr(ar, "diagnostic", None) or ar.error or ""
    if _reason == "quality_check_failed":
        try:
            from core.multi_agent_v2.agents.middleware import parse_qc_verdict
            _verdict = str(_diag)[len("质检未通过:"):].strip() if str(_diag).startswith("质检未通过:") else str(_diag)
            _v = parse_qc_verdict(_verdict)
            if _v.get("root_cause_category"):
                # 含原始判词指纹: 根因相同但判词不同 → 签名仍不同（既有守卫语义）;
                # 根因 + 违反规格相同且判词措辞也相同 → 早停（与旧行为一致）。
                _diag_fp = hashlib.md5(str(_diag).encode("utf-8", "replace")).hexdigest()[:6]
                _blob = "|".join([
                    _reason, _v["root_cause_category"],
                    _v.get("violated_spec_item", ""), _diag_fp,
                ])
                return hashlib.md5(_blob.encode("utf-8", "replace")).hexdigest()[:8]
        except Exception:
            pass
    _blob = _reason + "|" + str(_diag)
    return hashlib.md5(_blob.encode("utf-8", "replace")).hexdigest()[:8]


def _extract_rework_facts(output_text: str, cap: int = 6) -> str:
    """T1b (2026-11-30): 从上一轮结果正文里抽「已确认事实」清单 (多行, 空 = 无)。

    数据源 = AgentResult.output (节点交付/结论正文)。复用 text_utils 的
    extract_fact_anchors (坐标结构行 + 结论行, 宁缺勿误杀) — 回炉/重派时把这
    张「事实卡片」递给 agent: 上轮已确认的结论不用重推, 只针对判词修。
    抽不到 → 返回 "" (调用方不带卡片, 不造假)。
    """
    try:
        from core.multi_agent_v2.agents.text_utils import extract_fact_anchors
        _anchors = extract_fact_anchors(str(output_text or ""))[:cap]
        return "\n".join(_anchors)
    except Exception:
        return ""


def _with_retry_directive(base_prompt: str, ar, facts: str = "") -> str:
    """契约/验证类重派: 在基础 prompt 后追加定向指令（不从头重做，只补缺失/失败部分）。

    未知 reason（含 LLM 类）原样返回 base_prompt，无副作用。
    T1b: facts 非空时附「已确认事实」卡片 — 重派的新会话拿到上轮结论, 不盲跑。
    """
    _directives = _RETRY_DIRECTIVES.get(ar.exit_reason or "")
    if not _directives:
        return base_prompt
    # 2026-11-20: 质检判词随重派带进新会话 —— 会话内 3 次质检预算耗尽后，判词
    # 只落在 ctx.last_error（"质检未通过: {判词}" → ar.error/diagnostic）。不带过去
    # 新会话又是盲跑（与会内 _quality_last_feedback 死变量同根，超级玛丽现场）。
    # 判词缺失（旧路径/异常）时只保留通用指令，不造假。
    _qc_line = ""
    if ar.exit_reason == "quality_check_failed":
        # 判词载体: run_react 出口 "error"/"diagnostic" 同源 ctx.last_error
        # （"质检未通过: {判词}", react_core:6956）→ ActionResult → ar。
        # diagnostic 优先（error 已标 deprecated），两者都空则只给通用指令。
        _err = str(getattr(ar, "diagnostic", "") or getattr(ar, "error", "") or "").strip()
        _verdict = _err[len("质检未通过:"):].strip() if _err.startswith("质检未通过:") else ""
        if _verdict:
            _qc_line = f"\n上轮质检判词: {_verdict[:200]}"
    _facts_line = ""
    if facts:
        _facts_line = (
            "\n【已确认事实 — 上轮结论, 直接引用不重推】\n"
            f"{facts}\n"
            "只针对判词指出的问题实质修改, 上述事实已确认, 不必重新验证。"
        )
    # 2026-12-20 P0: tool_timeout 里若有「已自动转后台」的命令 → 附上具体 task_id,
    # 让新会话知道该 wait_shell 拉（进程没死、别重发）而不是加大 timeout 重发。
    _bg_line = ""
    if ar.exit_reason == "tool_timeout":
        _ar_meta = getattr(ar, "metadata", None)
        _touts = _ar_meta.get("tool_timeouts") if isinstance(_ar_meta, dict) else None
        if isinstance(_touts, list):
            _bg = [t for t in _touts if isinstance(t, dict) and t.get("auto_backgrounded")]
            if _bg:
                _rows = []
                for _t in _bg[:3]:
                    _tid = str(_t.get("background_task") or "")
                    _sp = str(_t.get("spill") or "")
                    _cm = str(_t.get("command") or "")[:40]
                    _rows.append(
                        f"  - task_id=\"{_tid}\" · 命令 {_cm}"
                        + (f" · spill=<{_sp}>" if _sp else "")
                        + f" → wait_shell(task_id=\"{_tid}\"[, timeout=N])"
                    )
                _bg_line = (
                    f"\n【已自动转后台的命令 — 别重发，用 wait_shell 拉（进程还在跑）】\n"
                    + "\n".join(_rows)
                    + "\n（上方「加大 timeout 重发」只针对普通超时；下列命令的进程仍在跑、"
                    "输出在持续写 spill，改用 wait_shell(task_id=…, timeout=N) 拉结果，"
                    "或 read_file 按段看 spill 进度。）"
                )
    return (
        f"{base_prompt}\n\n"
        f"【重派指令 — 上一轮以 {ar.exit_reason} 结束】\n"
        f"{_directives}{_qc_line}{_facts_line}{_bg_line}\n"
        "约束：不要从头重做原任务、不要重读全部文件；"
        "先基于上一轮已完成的成果干活，只补没完成 / 没通过的部分。"
    )


def _no_progress_gate(ar, task_desc: str):
    """修② (2026-11-04, P0-2): 零产出禁放行 — 「必需文件类」编排节点不许纯文本放行。

    弱模型现场: 任务明确要写文件, 但 end-of-text 纯文本答复 + 申报完成, 全程 0 次
    write_file → success=True 而必需文件从未落盘 → 假成功拖垮下游。react_core 完成门
    保留 soft 语义 (主代理纯文本答复合法), 硬判放在编排层 (子代理侧)。

    判死条件 (全部满足才翻判, 否则 no-op — 宁漏勿误杀):
      1. ar.success == True (纯文本 success; 失败路径归①白名单既有语义);
      2. env XIAOLEI_AGENT_NO_PROGRESS_GATE != "0" (默认开, 0 = 回滚老行为);
      3. ar.metadata 带证据两键 (did_write_paths + verification_pass, 由
         react_core 出口经 WorkAgent 透传; 旧路径/fake 无证据 → 跳过);
      4. 有验证器通过记录 → 豁免放行;
      5. 任务正文可提取必需文件 (extract_expected_write_paths, 与契约层同源,
         含脚手架剥离) 且全部未被 _required_file_present 覆盖。
    判死: success 翻 False;
      - 0 个写成功 (did_write_paths 空) → required_file_missing;
      - 写过别的文件但必需文件仍缺 → no_progress。
      两者均∈①契约白名单 → 定向重派 (独立预算 + 同失败早停)。
    """
    if ar is None or not getattr(ar, "success", False):
        return ar
    if os.environ.get("XIAOLEI_AGENT_NO_PROGRESS_GATE", "1") == "0":
        return ar
    meta = getattr(ar, "metadata", None)
    if not isinstance(meta, dict):
        return ar
    if "did_write_paths" not in meta or "verification_pass" not in meta:
        return ar  # 无证据键 (旧路径/fake agent) → 跳过
    if meta.get("verification_pass"):
        return ar  # 验证器通过记录 → 豁免
    try:
        from core.multi_agent_v2.agents.completion_contract import (
            _dirs_mentioned_in,
            _required_file_present,
            extract_expected_write_paths,
        )
    except Exception:
        return ar
    required = extract_expected_write_paths(task_desc or "")
    if not required:
        return ar  # 非必需文件类 (分析/纯文本答复任务) → 零产出合法
    written = [str(p).strip() for p in (meta.get("did_write_paths") or [])
               if str(p or "").strip()]
    missing = [
        p for p in required
        if not _required_file_present(p, written, _dirs_mentioned_in(task_desc or ""))
    ]
    if not missing:
        return ar
    reason = "required_file_missing" if not written else "no_progress"
    ar.success = False
    ar.exit_reason = reason
    ar.error = (
        f"零产出禁放行门: {len(missing)} 个必需文件未落盘 "
        f"({', '.join(os.path.basename(p) for p in missing[:3])})"
        f"{' 且零次写成功' if not written else ''}，无验证器通过记录"
    )
    ar.diagnostic = f"{reason}: {len(missing)}/{len(required)} 个必需文件缺失"
    logger.warning(
        f"Agent [{getattr(ar, 'label', '')}] 零产出禁放行门: {reason} "
        f"({len(missing)}/{len(required)}) → 进契约类重派白名单"
    )
    print(
        f"    \033[33m⚠️ {getattr(ar, 'label', '')} 零产出禁放行门: "
        f"{reason} ({len(missing)}/{len(required)})\033[0m",
        flush=True,
    )
    return ar


# 可被「工具预算到点」翻判的 exit_reason（2026-11-15 P2）。
# 只翻"泛泛失败/零产出"这类没有更精确死因的; 验证类 / LLM 类 / 用户意图类保持原判
# —— 它们各自有更精确的重派指令, 翻成 tool_timeout 反而把真原因盖掉。
_FLIPPABLE_BY_TOOL_TIMEOUT = (
    "", "error", "unknown", "no_progress", "required_file_missing",
    "completion_contract_unmet", "round_limit", "max_rounds",
    "subagent_result_incomplete", "agent_declared_complete",
)


def _tool_timeout_gate(ar):
    """2026-11-15 (P2): 「这个节点是被工具预算砍的」结局分级。

    背景: P0 已让 `execute_shell` / `execute_python` 超时返回**部分输出** +
    exit 124 + `timed_out=True`（不再是一句「❌ 执行超时」）。但编排层只读
    `exit_reason`, 看不到这个事实 → 节点落成泛泛的 error/no_progress, 重派时
    给的是「把交付物写完」, 模型于是换写法重做, 撞同一堵墙（用户现场:
    「执行超时就判定任务错误」）。

    判据（全部满足才翻判, 宁漏勿误杀）:
      1. `ar.metadata["tool_timeouts"]` 非空（react_core 出口证据, 单一来源）;
      2. `ar.success == False`（成功且交付物到手 = 命令超时但活干完了, 不动）;
      3. `ar.exit_reason` ∈ 可翻判集合（验证类 / LLM 类保持原判）。
    动作: `exit_reason = "tool_timeout"`（∈ 契约白名单 → 定向重派一次,
    指令是「加大 timeout 重发同一条命令」）, diagnostic 追加次数。
    env `XIAOLEI_AGENT_TOOL_TIMEOUT_GATE=0` 关（回滚）。
    """
    if ar is None or getattr(ar, "success", False):
        return ar
    if os.environ.get("XIAOLEI_AGENT_TOOL_TIMEOUT_GATE", "1") == "0":
        return ar
    meta = getattr(ar, "metadata", None)
    if not isinstance(meta, dict):
        return ar
    touts = meta.get("tool_timeouts")
    if not isinstance(touts, (list, tuple)) or not touts:
        return ar
    if (ar.exit_reason or "") not in _FLIPPABLE_BY_TOOL_TIMEOUT:
        return ar
    _cmds = [
        str((t or {}).get("command") or "")[:40]
        for t in touts if isinstance(t, dict)
    ]
    # 2026-12-20 P0: 其中「已自动转后台」的条数 → 重派指令改成「wait_shell 拉、别重发」
    # （进程没死、还在跑），只有剩下的普通超时才「加大 timeout 重发」。
    _bg_n = sum(1 for t in touts if isinstance(t, dict) and t.get("auto_backgrounded"))
    ar.exit_reason = "tool_timeout"
    ar.diagnostic = (
        f"tool_timeout: {len(touts)} 次工具预算到点"
        f"{(' (' + ', '.join(c for c in _cmds if c)[:120] + ')') if any(_cmds) else ''}"
        + (f"（其中 {_bg_n} 条已自动转后台, 进程未死、输出在写 spill, 重派用 wait_shell 拉）"
           if _bg_n else "")
    )
    if not ar.error:
        ar.error = f"工具预算到点 {len(touts)} 次（不是任务本身失败）"
    if _bg_n:
        _adv = "转后台命令 wait_shell 拉 / 普通超时加大 timeout 重派"
    else:
        _adv = "加大 timeout 重派"
    logger.warning(
        "Agent [%s] 工具预算到点 %d 次（转后台 %d）→ 结局分级 tool_timeout（%s）",
        getattr(ar, "label", ""), len(touts), _bg_n, _adv,
    )
    print(
        f"    \033[33m⏱️ {getattr(ar, 'label', '')} 工具预算到点 {len(touts)} 次 "
        f"（转后台 {_bg_n}）→ 重派时{_adv}\033[0m",
        flush=True,
    )
    return ar


async def _execute_agent(
        prompt: str,
        label: str,
        timeout: int,
        opts: Dict,
    ) -> AgentResult:
    """核心：从池借 Agent → 执行 → 归还"""
    from core.multi_agent_v2.agents.base.models import Task
    from core.multi_agent_v2.agents.base.work_agent import WorkAgent as _WA

    # P4 (2026-10-27): 兜底再钳一次 — 直接调 _execute_agent 的调用方 (旧代码/
    # 测试) 绕过 agent() 时也不会拿到 30s 这种必死超时。
    timeout = clamp_agent_timeout(timeout, str(label))

    pool_agent = await _agent_pool.acquire(label)
    agent_id = f"ex_{uuid.uuid4().hex[:8]}"
    pool_agent.agent_id = agent_id
    pool_agent.agent_name = label
    pool_agent._agent_label = label  # 存储标签用于日志前缀
    # T1 (2026-11-05) 遗留接通: 账本归因标记 — 只有编排节点 agent 带这个标记,
    # react_core 才把 agent_id/node_label/role 写进 RunContext, 工具成功路径才会
    # 入 SharedBus 操作账本 (B4 的 targeted 切片数据源)。非编排会话无此标记。
    pool_agent._ledger_node_label = label

    model = opts.get("model", "")
    if model:
        pool_agent._model_override = model

    # 角色/个性注入
    personality = opts.get("personality", "")
    role = opts.get("role", "")
    if personality:
        pool_agent.personality = personality
    if role:
        pool_agent.role = role
    pool_agent._ledger_role = role  # T1 账本归因 (见上)

    # B7: 状态机钩子统一用 DAG 节点名，不是 agent 展示 label。
    # JS $dag 用中文节点名建图（"总体设计"/"引擎模块"/"集成"），opts.label
    # 却是英文（designer/engine/...）。复用 roster alias 表解析一次，
    # 让 start/done/failed/checker/verified/arbitrated 等钩子命中同一节点；
    # 无匹配时原样返回，兼容非 DAG 场景的自注册老行为。解析失败也回退原值。
    try:
        from core.multi_agent_v2.orchestration.roster import (
            get_active_dag as _sm_get_active_dag,
            resolve_label as _sm_resolve_label,
        )
        _dag_node_label = _sm_resolve_label(_sm_get_active_dag(), label) or label
    except Exception:
        _dag_node_label = label

    # B4 (2026-11-05): 逐步通信指令 — 节点声明了 communicates_with 就做
    # targeted query_ledger 切片 (只取这些 peer 的操作条目), 否则保持 B3 花名册。
    # 单节点 / 无对局的 run → 都不注入 (不刷 token)。
    try:
        from core.multi_agent_v2.orchestration.comm_directive import (
            build_comm_slice as _build_comm_slice,
        )
        from core.multi_agent_v2.orchestration.roster import (
            get_active_dag as _roster_get_active_dag,
        )
        from core.multi_agent_v2.orchestration.roster import (
            roster_slice as _roster_slice,
        )

        _active_dag = _roster_get_active_dag()
        if _active_dag is not None:
            _comm_text = _build_comm_slice(_active_dag, label)
            if _comm_text:
                prompt = f"{prompt}\n\n{_comm_text}"  # 声明 → targeted 切片
            else:
                _roster_text = _roster_slice(_active_dag, label)
                if _roster_text:
                    prompt = f"{prompt}\n\n{_roster_text}"  # 未声明 → B3 花名册
    except Exception:
        pass  # 通信/花名册注入失败不得阻断节点起跑

    max_rounds = opts.get("max_rounds", 0)

    # Schema处理：注入格式提示
    schema = opts.get("schema")
    effective_prompt = prompt
    if schema:
        from core.multi_agent_v2.tools.schema_validator import SchemaValidator

        validator = SchemaValidator()
        schema_hint = validator.build_prompt_hint(schema)
        effective_prompt = f"{prompt}\n\n【输出要求】\n{schema_hint}"

    # 构建 task context，注入工具约束
    task_context = {}
    if model:
        task_context["model"] = model
    if max_rounds:
        task_context["max_rounds"] = max_rounds
    # 注入 Agent 类型的工具约束
    allowed_tools = opts.get("allowed_tools")
    disallowed_tools = opts.get("disallowed_tools")
    if allowed_tools:
        task_context["allowed_tools"] = allowed_tools
    if disallowed_tools:
        task_context["disallowed_tools"] = disallowed_tools

    task = Task(
        task_id=f"task_{uuid.uuid4().hex[:8]}",
        type="general",
        description=effective_prompt,
        context=task_context,
    )

    async def _failover_retry(ar: AgentResult) -> AgentResult:
        """P1/P4: LLM 类失败 / 撞墙 → 重派 (撞墙时墙 ×2, 封顶 600s)。

        两条路径共用: ① 正常返回的 LLM 类失败 (llm_timeout /
        llm_unavailable_suspended / llm_error); ② 外层整墙超时 (agent_timeout)
        —— 旧实现把 ② 直接 return 掉, 最该重派的撞墙路径反而没重派。
        """
        # P1 (2026-10-27 治放大器): agent llm_timeout / llm_unavailable_suspended
        # 自动 failover 重派 1 次 — 对齐 2026-10-20 W1 挂起语义 ("慢/全挂" 时
        # 子代理首调撞超时墙 → 挂起可重派, 而非直接判死拖垮整条 DAG)。
        # 实测 (2026-10-27 17:09): 超级马里奥 DAG 的 mario_arch 节点撞 180s 墙
        # exit_reason=llm_timeout → DAG 全 skip → 整条编排"无结果"。
        # 治法: LLM 类失败 (非工具失败/非 schema 失败) 重派 1 次, 带 _attempt 标记
        # 避免无限重试; 重派仍失败才返回给 DAG。
        # env XIAOLEI_AGENT_FAILOVER_MAX 可调重试次数 (默认 3, 0=关)。
        # P4 (2026-10-27): agent_timeout 也是可重试的 LLM 类失败 (撞墙的往往是
        # "provider 慢/排队", 重派一次可能刚好赶上空档), 但重派必须给更大的墙
        # —— 同样的 timeout 再撞一次毫无意义。
        # 2026-11-02: 默认 1→3 —— 4 个 JS 编排 agent 并发时 provider 侧 429
        # 退避窗口互相掐，单 agent 只重派 1 次大概率还落在退避窗口内。
        # 撞墙重派墙 ×2 递增（封顶 600s）: W=300s 场景序列 300→600→600→600，
        # 给 3 个额外窗口，429 退避 4.4s/12s/42s/… 第 4 轮通常已在窗口内恢复。
        _failover_reasons = (
            "llm_timeout", "llm_unavailable_suspended", "llm_error", "agent_timeout",
        )
        _failover_max = int(os.environ.get("XIAOLEI_AGENT_FAILOVER_MAX", "3"))
        # 契约/验证类重派 (修①): 独立预算, 不与 LLM 3 次共享。
        # 默认 1 = 定向重派一次; 0 = 关（回滚老行为）。
        _contract_failover_max = int(os.environ.get("XIAOLEI_AGENT_CONTRACT_FAILOVER_MAX", "1"))
        _failover_done = 0
        _contract_failover_done = 0
        _prev_fail_sig = None
        # 判定看 exit_reason 字段 (精确), 不匹配 error 文本 (LLM 类失败的 error 文本
        # 可能是"LLM 调用超时"等中文, 不含 reason 字面量, 直接匹配会漏判)
        while not ar.success:
            _reason_is_llm = ar.exit_reason in _failover_reasons
            _reason_is_contract = ar.exit_reason in _CONTRACT_FAILOVER_REASONS
            if not (_reason_is_llm or _reason_is_contract):
                break
            if _reason_is_llm and _failover_done >= _failover_max:
                break
            if _reason_is_contract and _contract_failover_done >= _contract_failover_max:
                break
            # 同失败早停 (仅契约类): 本轮失败签名 == 上一次触发重派的那次失败签名
            # → 重派也没产生新进展, 提前停, 不烧满预算 (对齐「死因不变别再撞墙」)
            if _reason_is_contract:
                _cur_fail_sig = _failure_sig(ar)
                if _cur_fail_sig == _prev_fail_sig:
                    logger.info(
                        f"Agent [{label}] 契约类 failover 重派无进展 "
                        f"(同失败签名 {_cur_fail_sig}) → 早停"
                    )
                    print(
                        f"    \033[33m⏹ {label} 契约类重派无进展 → 早停\033[0m",
                        flush=True,
                    )
                    break
                _prev_fail_sig = _cur_fail_sig
            if _reason_is_llm:
                _failover_done += 1
                _budget_n, _budget_max, _kind = _failover_done, _failover_max, "LLM 类"
            else:
                _contract_failover_done += 1
                _budget_n, _budget_max, _kind = (
                    _contract_failover_done, _contract_failover_max, "契约/验证类",
                )
            logger.info(
                f"Agent [{label}] {_kind}失败 failover 重派 "
                f"({_budget_n}/{_budget_max}): {(ar.error or '')[:60]}"
            )
            print(f"    \033[36m♻️ {label} {_kind}失败 → failover 重派 ({_budget_n}/{_budget_max})\033[0m", flush=True)
            # P4: 撞墙类失败重派时放宽墙; 其它 LLM 失败沿用原墙。
            # 递增放宽: 每次 ×2, 封顶 600s（与历史 P4 单步语义一致, 只是从
            # "固定 timeout×2" 改成 "随重派次数递增"，对齐 429 退避窗口越等越久
            # 的实际规律）。env XIAOLEI_AGENT_FAILOVER_WALL_CAP 可覆盖 600s 封顶。
            _wall_cap = float(os.environ.get("XIAOLEI_AGENT_FAILOVER_WALL_CAP", "600"))
            _retry_timeout = timeout
            if ar.exit_reason == "agent_timeout":
                # 只做 ×2 + 封顶, 不再额外抬到 120 —— 入口已经钳过下限,
                # 这里再抬 120 会让小墙测试/自定小墙凭空多等两分钟。
                _retry_timeout = min(max(timeout * 2, timeout), _wall_cap)
                logger.info(
                    f"Agent [{label}] 超时失败, failover 重派墙放宽 "
                    f"{timeout:.0f}s → {_retry_timeout:.0f}s"
                )
            # ── 429 限流暂停（2026-11-02, 对齐 Claude Code workflow 的 run-pause 语义）──
            # 当 exit_reason 是 LLM 类失败时，先查 429 冷却窗口是否仍在
            # （global_429_cooldown_until 在 429 退避时会被抬高，窗口内
            # 立即重派只会再撞一次 429）。对齐做法：等冷却窗口走完（上限
            # XIAOLEI_AGENT_429_PAUSE_CAP 默认 90s）再重派；超时则走 fail-open，
            # 宁可再撞一次 429 也不要让整条编排被无限冻结。
            if ar.exit_reason in ("llm_error", "llm_unavailable_suspended", "llm_timeout"):
                _pause = _429_pause_seconds()
                if _pause > 0:
                    logger.info(
                        f"Agent [{label}] 429 冷却 {_pause:.1f}s → failover 前等待"
                    )
                    print(
                        f"    [35m⏸ {label} 429 冷却 {_pause:.0f}s → 等待后重派[0m",
                        flush=True,
                    )
                    await asyncio.sleep(_pause)
            # 重派: 重新从池借 agent (不消耗外层 attempt 预算)。
            # LLM 类失败执行同 prompt (对齐 Claude restart from same prompt 语义);
            # 契约/验证类失败注入定向重派指令 (不从头重做, 先补缺失/失败部分),
            # 走新 Task, 不污染共享的 task 对象。
            # 2026-11-20 (方案动作 3, L1): 质检 (可回炉) 契约失败 → **原地自修** —
            # 复用原实例 + 原 ex_sid + 原会话账本 (不 reset、不换 sid), 只把
            # 「质检判词 + 不要从头重做」指令随 prompt 交还给同一个 agent 自己修。
            # 门控无关: 这是 run 内行为 (XIAOLEI_AGENT_STANDBY 只决定 run 结束后
            # 实例留不留架, 不影响 run 内的原地自修)。
            _inplace = _reason_is_contract and ar.exit_reason in _REWORK_STANDBY_REASONS
            if _inplace:
                _retry_agent = pool_agent
                logger.info(
                    f"Agent [{label}] 质检 failover → 原地自修 "
                    f"(原实例 {_retry_agent.agent_id}, 会话账本续接)"
                )
                print(
                    f"    \033[36m🔧 {label} 质检回炉 → 原地自修（原会话续跑）\033[0m",
                    flush=True,
                )
            else:
                _retry_agent = await _agent_pool.acquire(label)
                _retry_agent.agent_id = f"ex_{uuid.uuid4().hex[:8]}"
                _retry_agent.agent_name = label
                _retry_agent._agent_label = label
            # T1b (2026-11-30): 质检回炉重派 — 上轮结论里已确认的事实 (坐标/结论行)
            # 随重派带进新会话, 新 agent 直接引用不重推 (其它 reason 不改变行为)。
            _retry_facts = (
                _extract_rework_facts(str(getattr(ar, "output", "") or ""))
                if _reason_is_contract and ar.exit_reason == "quality_check_failed"
                else ""
            )
            _retry_desc = (_with_retry_directive(task.description, ar, facts=_retry_facts)
                           if _reason_is_contract else task.description)
            _retry_task_obj = (Task(
                task_id=task.task_id,
                type=task.type,
                description=_retry_desc,
                context=task.context,
            ) if _reason_is_contract else task)
            try:
                _start = time.time()
                _retry_task = asyncio.ensure_future(_retry_agent.execute(_retry_task_obj))
                _retry_result = await asyncio.wait_for(_retry_task, timeout=_retry_timeout)
                ar = AgentResult(
                    success=_retry_result.success,
                    output=_retry_result.output,
                    error=_retry_result.error,
                    diagnostic=getattr(_retry_result, "diagnostic", None) or _retry_result.error,
                    exit_reason=getattr(_retry_result, "exit_reason", ""),
                    execution_time=time.time() - _start,
                    label=label,
                    agent_id=_retry_agent.agent_id,
                    metadata=_retry_result.metadata or {},
                )
            except asyncio.TimeoutError:
                # 重派本身撞墙 — 保留 llm_timeout 语义 (不要退化成外层笼统的"超时",
                # 否则 DAG/上层判不出是 LLM 类失败, 也丢了精确 exit_reason)
                ar = AgentResult(
                    success=False,
                    error=f"执行超时 (failover 重派 {_failover_done}/{_failover_max}, "
                          f"{_retry_timeout:.0f}s 内未完成)",
                    diagnostic=f"failover retry exceeded {_retry_timeout:.0f}s",
                    # P4: 用统一的 agent_timeout 语义 — 与首跑超时分支一致,
                    # 上层/DAG 才能用同一个 reason 判"撞墙"而不是"LLM 不可用"。
                    exit_reason="agent_timeout",
                    execution_time=time.time() - _start,
                    label=label,
                    agent_id=_retry_agent.agent_id,
                )
            except Exception as _retry_exc:
                # 重派阶段任意异常同样不该冒到外层 (外层会返回"超时"/通用错误,
                # 丢掉 failover 剩余预算与精确原因)
                logger.warning(
                    f"Agent [{label}] failover 重派异常: {traceback.format_exc()}"
                )
                ar = AgentResult(
                    success=False,
                    error=f"{type(_retry_exc).__name__}: {str(_retry_exc)[:120]}",
                    exit_reason="llm_error",
                    execution_time=time.time() - _start,
                    label=label,
                    agent_id=_retry_agent.agent_id,
                )
            finally:
                if _inplace:
                    # 2026-11-20 (方案动作 3): 原地自修不 reset、不归还池 —
                    # 实例全程留在外层手里, 最终 standby/reset 决策由外层 finally
                    # 按最终 ar 做 (自修后仍质检失败 → 可回炉, 留在架等 run 末
                    # sweep; 成功 → 留架; 其它失败 → 旧 reset+归还)。
                    pass
                else:
                    # 修复 #019 同类: reset 抛异常也要把 agent 归还池里,
                    # 否则池会随每次 failover 泄漏一个 agent
                    try:
                        _retry_agent.reset()
                    except Exception:
                        logger.warning(f"Agent [{label}] failover 重派 reset 失败: {traceback.format_exc()}")
                    try:
                        _agent_pool.release(_retry_agent)
                    except Exception:
                        logger.warning(f"Agent [{label}] failover 重派 release 失败: {traceback.format_exc()}")
            # 修② (P0-2): 重派结果同样过 gate — 「重派后仍零产出纯文本 success」
            # 翻回契约类失败, 回到循环头走同失败早停 / 预算判定, 不放行假成功。
            # 2026-11-15 (P2): 工具预算到点分级同样适用（重派又被 timeout 砍也会翻判）。
            ar = _tool_timeout_gate(ar)
            ar = _no_progress_gate(ar, prompt)
            if ar.success:
                logger.info(f"Agent [{label}] failover 重派成功")
                break

        # ── B6 主 Agent 降主席: 卡死 LLM 仲裁（chair.llm_arbitrate_stuck, 单一接线点）──
        # failover/契约预算耗尽仍失败（或同失败早停）才升级仲裁 —— 平时不插手消息。
        # LLM 可用时按 LLM 决策可能加做**一次**定向重派（decision=redispatch 且
        # source=llm）; LLM 不可用 / 开关 off → 机械兜底 decision=continue,
        # 只记 metadata, 行为零变化（hermetic 绿基线不动）。仲裁自身异常吞掉,
        # 加值路径绝不阻塞 DAG。
        if not ar.success and (
            ar.exit_reason in _failover_reasons
            or ar.exit_reason in _CONTRACT_FAILOVER_REASONS
        ):
            try:
                # 2026-11-16 功能②: 仲裁期把节点标成"等决议→仲裁中", 结束后复位执行者。
                # 角色是正交维度(不算状态迁移), 门控关/无机时 hook_set_role 无副作用。
                from . import state_machine as _sm_role
                from .chair import llm_arbitrate_stuck
                # 角色钩子传运行时 label，由 state_machine.hook_set_role 内部
                # 统一解析别名 → DAG 节点名（中文），无需在调用点二次解析。
                _sm_role.hook_set_role(label, _sm_role.ROLE_AWAIT_DECISION)
                _sm_role.hook_set_role(label, _sm_role.ROLE_ARBITRATING)
                try:
                    _verdict = await llm_arbitrate_stuck({
                        "label": label,
                        "exit_reason": ar.exit_reason,
                        "error": str(ar.error or "")[:200],
                        "attempts": _failover_done + _contract_failover_done,
                    })
                finally:
                    _sm_role.hook_set_role(label, _sm_role.ROLE_EXECUTOR)
                _md = dict(ar.metadata or {})
                _md["chair_arbitration"] = _verdict
                ar.metadata = _md
                # 第三期⑤: 把裁决回写成状态机显式台账（纯记录, 不翻生命周期态）。
                # 门控关/无机 → False 无副作用, 不阻断仲裁后续动作。
                try:
                    _sm_role.hook_arbitrated(_dag_node_label, _verdict)
                except Exception:
                    logger.warning(
                        f"Agent [{label}] 仲裁回写状态机异常 (不影响仲裁): "
                        f"{traceback.format_exc()}"
                    )
                logger.info(
                    f"Agent [{label}] B6 主席卡死仲裁: {_verdict.get('decision')} "
                    f"(source={_verdict.get('source')})"
                )
                if _verdict.get("decision") == "redispatch" and _verdict.get("source") == "llm":
                    # LLM 主动判重派 → 给一次定向重派机会（原墙, 不消耗 failover 预算）
                    _ch_agent = await _agent_pool.acquire(label)
                    _ch_agent.agent_id = f"ch_{uuid.uuid4().hex[:8]}"
                    _ch_agent.agent_name = label
                    _ch_agent._agent_label = label
                    try:
                        _ch_start = time.time()
                        _ch_task = asyncio.ensure_future(_ch_agent.execute(task))
                        _ch_res = await asyncio.wait_for(_ch_task, timeout=timeout)
                        ar = AgentResult(
                            success=_ch_res.success,
                            output=_ch_res.output,
                            error=_ch_res.error,
                            diagnostic=getattr(_ch_res, "diagnostic", None) or _ch_res.error,
                            exit_reason=getattr(_ch_res, "exit_reason", ""),
                            execution_time=time.time() - _ch_start,
                            label=label,
                            agent_id=_ch_agent.agent_id,
                            metadata={**(_ch_res.metadata or {}), "chair_arbitration": _verdict},
                        )
                        logger.info(f"Agent [{label}] 主席仲裁重派 success={ar.success}")
                    except asyncio.TimeoutError:
                        ar = AgentResult(
                            success=False,
                            error=f"主席仲裁重派超时 ({timeout:.0f}s)",
                            exit_reason="agent_timeout",
                            execution_time=time.time() - _ch_start,
                            label=label,
                            agent_id=_ch_agent.agent_id,
                            metadata={"chair_arbitration": _verdict},
                        )
                    except Exception as _ch_exc:
                        logger.warning(
                            f"Agent [{label}] 主席仲裁重派异常 (保留原失败结果): {_ch_exc}"
                        )
                    finally:
                        try:
                            _ch_agent.reset()
                        except Exception:
                            logger.warning(f"Agent [{label}] 主席重派 reset 失败")
                        try:
                            _agent_pool.release(_ch_agent)
                        except Exception:
                            logger.warning(f"Agent [{label}] 主席重派 release 失败")
            except Exception:
                logger.warning(
                    f"Agent [{label}] B6 主席卡死仲裁异常 (退化为原行为): "
                    f"{traceback.format_exc()}"
                )

        return ar

    try:
        start = time.time()
        # ponytail: heartbeat — 长时间 agent 执行时每 30s 显示进度，避免用户以为卡死
        _hb_interval = 30
        _hb_task = None  # 修复 #020: 提前声明，确保 finally 块能访问
        _ar_success = False  # T5: 最终任务成功旗标 (节点结束 standby 决策用, finally 可读)
        _ar_exit_reason = ""  # 2026-11-20: 最终 exit_reason 镜像 (可回炉失败也进架, finally 可读)
        async def _heartbeat():
            while True:
                await asyncio.sleep(_hb_interval)
                logger.info(f"Agent [{label}] 执行中... ({time.time()-start:.0f}s / timeout={timeout}s)")
        _hb_task = asyncio.create_task(_heartbeat())
        # 修复 #020: 把整个 retry 循环 + cleanup 包到 try/finally 保证心跳必取消
        from .exec_context import exec_source as _exec_source
        with _exec_source("workflow"):
            try:
                max_retries = opts.get("schema_max_retries", 3)
                result = None
                last_error = None
                ar = None
                _prev_error_hash = None

                for retry in range(max_retries):
                    try:
                        # B7: 节点起跑 → RUNNING，让监控页能实时看到「运行中」。
                        # 门控关/无机时 hook_node_start 无副作用（返回 None）。
                        # 非 JS 编排路径（agent()/parallel()/pipeline() 直调）：
                        #   若无活动状态机但门控开，先为单节点建极简机，避免监控页为空。
                        # 标签匹配：运行时 label 可能与 $dag 节点 key 不同（如 key "arch"
                        #   对应 label "架构设计"），先经 DAG 别名表解析，避免状态机
                        #   自注册重复节点导致监控页出现重复/错位节点。
                        try:
                            from . import state_machine as _sm
                            if (
                                _sm.get_dag_state_machine() is None
                                and _sm.dag_state_machine_enabled()
                            ):
                                _sm.build_and_arm(
                                    {
                                        "nodes": [{"label": _dag_node_label, "role": "executor"}],
                                        "edges": [],
                                    }
                                )
                            _sm.hook_node_start(_dag_node_label)
                            # 节点起跑后立即落盘，让监控页实时看到「运行中」，
                            # 而不是等到节点终态才首次出现（2026-11-24 DAG 监控空→跳变现场）。
                            _save_dag_sm_snapshot_if_enabled(_dag_node_label)
                        except Exception:
                            pass
                        # 创建任务以便超时时可以取消
                        exec_task = asyncio.ensure_future(pool_agent.execute(task))
                        # ── stallMs 看门狗（2026-11-02）+ min_progress 早判（修④, 2026-11-04）──
                        # 对齐 Claude Code workflow stallMs 语义：agent 持续产出（工具调用
                        # 成功 / LLM 成功回复）就续命，只有连续 STALL_MS 秒无任何产出才
                        # 判挂死。config.agent_timeout 降级为「绝对上限之一」（与
                        # STALL_MS_CAP 取较小），不再是「执行总时长」。
                        # STALL_MS<=0 时退化回旧的固定墙 wait_for(timeout) 行为（回滚路径）。
                        # 修④ (P1-1): 弱模型「假活」现场 —— stallMs 只看「全静 N 秒」,
                        # 弱模型 15min 里跑 2 次工具、写 0 文件**看起来是活的**, 拖满
                        # 900s/3600s 才死于契约门。min_progress 早判在 stall 轮询里加
                        # 「空闲且零产出」(必需文件类): idle > T (默认 120s) 且 0 写
                        # → no_progress 提前止损, 不拖满 900s/3600s。T 仅对必需文件
                        # 类任务生效 (extract_expected_write_paths 非空), 非必需文件类
                        # (分析/纯文本) 维持 900s stall 窗口, 零产出合法不误杀。
                        # 三个 env (全部 >0 才启用, 缺一个回滚):
                        #   XIAOLEI_AGENT_MIN_PROGRESS_T (默认 120s),
                        #   XIAOLEI_AGENT_MIN_PROGRESS_GRACE (默认 45s, 起跑豁免),
                        #   XIAOLEI_AGENT_MIN_PROGRESS_CAP (默认 600s, 最大存活)。
                        if agent_stall_ms() > 0:
                            # min_progress 判定: 任务正文是否可提取必需文件 (与契约层同源)
                            _mp_check = make_min_progress_check(task.description)
                            _wd_ok, _wd_reason = await _stall_watchdog_wait_min_progress(
                                exec_task,
                                start,
                                timeout,
                                label,
                                lambda: getattr(pool_agent, "last_activity_ref", None),
                                _mp_check,
                                lambda: getattr(pool_agent, "last_write_ref", None),
                            )
                            if _wd_ok:
                                result = await exec_task
                            else:
                                # 撞 min_progress/stall/cap → 取消任务, 按原因翻判 exit_reason
                                exec_task.cancel()
                                try:
                                    await exec_task
                                except asyncio.CancelledError:
                                    pass
                                if _wd_reason == "no_progress":
                                    # 修④: 必需文件类 0 写 + 空闲超 T → no_progress
                                    # (∈ ①契约白名单 → 定向重派, 不烧 LLM 预算)
                                    _mp_ar = AgentResult(
                                        success=False,
                                        error="min_progress 早判: 必需文件类任务 0 写, 空闲超 T",
                                        diagnostic="no_progress: 必需文件类任务在 min_progress 窗口内 0 写成功",
                                        exit_reason="no_progress",
                                        execution_time=time.time() - start,
                                        label=label,
                                        agent_id=agent_id,
                                    )
                                    # min_progress 命中 → 不 raise TimeoutError, 直接走
                                    # ①契约白名单定向重派 (no_progress ∈ _CONTRACT_FAILOVER_REASONS,
                                    # 独立预算, 不烧 LLM 3 次重派预算)
                                    ar = await _failover_retry(_mp_ar)
                                    ar = _attach_mechanical_summary(ar, agent_id)
                                    icon = "⚠️"
                                    detail = f"({_mp_ar.execution_time:.1f}s)"
                                    print(f"    \033[33m{icon} {label} {detail} no_progress\033[0m")
                                    return ar
                                # 撞 stall/cap → 维持 agent_timeout (LLM 类重派路)
                                raise asyncio.TimeoutError()
                        else:
                            # 回滚路径：stall 看门狗关闭 → 旧的固定墙行为
                            result = await asyncio.wait_for(exec_task, timeout=timeout)
                        elapsed = time.time() - start

                        ar = AgentResult(
                            success=result.success,
                            output=result.output,
                            error=result.error,
                            diagnostic=result.diagnostic if hasattr(result, 'diagnostic') else result.error,
                            exit_reason=result.exit_reason if hasattr(result, 'exit_reason') else "",
                            execution_time=elapsed,
                            label=label,
                            agent_id=agent_id,
                            metadata=result.metadata or {},
                        )

                        # Schema校验+重试
                        if schema and result.success:
                            # 当 schema 存在时，尝试将字符串输出解析为 JSON
                            if isinstance(result.output, str) and schema:
                                try:
                                    result.output = json.loads(result.output)
                                except (json.JSONDecodeError, TypeError):
                                    pass
                            valid, errors = _validate_schema_with_status(result.output, schema)
                            if valid:
                                ar.output = result.output
                                break
                            else:
                                last_error = "; ".join(errors)
                                if retry < max_retries - 1:
                                    # 注入错误反馈，让LLM修正
                                    retry_prompt = f"{effective_prompt}\n\n【上次输出格式错误】\n{last_error}\n请严格按照要求输出！"
                                    task = Task(
                                        task_id=f"task_{uuid.uuid4().hex[:8]}",
                                        type="general",
                                        description=retry_prompt,
                                        context=task.context,
                                    )
                                    logger.info(
                                        f"Schema校验失败，第{retry+1}次重试: {last_error}"
                                    )
                                else:
                                    # 最后一次尝试，返回带_error的结果
                                    ar.output = {
                                        "_error": last_error,
                                        **(
                                            result.output
                                            if isinstance(result.output, dict)
                                            else {}
                                        ),
                                    }
                                    break
                        else:
                            # 无schema或失败，直接返回
                            break
                    except Exception as e:
                        last_error = str(e) or repr(e)
                        # 2026-10-17: 超时类错误不触发"同一错误连续出现"循环检测 —
                        # 沙盒复合命令 (mkdir&&ls&&for) 在权限网关+并发 agent 场景下
                        # 反复撞 TOOL_TIMEOUTS["execute_shell"] 上限, 连续两次超时 hash
                        # 一致 → 旧逻辑直接判"循环"杀掉 agent (国际象棋实跑 3/6 agent 因此误杀)。
                        # 超时可重试 (换写法/拆命令), 不应等价于"死循环"。
                        # 2026-10-27: wait_for 的 TimeoutError str() 为空串, 字符串匹配失效
                        # → 按异常类型判断 (3.11+ asyncio.TimeoutError 即内置 TimeoutError)。
                        _is_timeout_err = isinstance(e, (asyncio.TimeoutError, TimeoutError)) \
                            or "执行超时" in last_error or "TimeoutError" in last_error
                        if _is_timeout_err:
                            # P4 (2026-10-27): 整墙超时不再走 schema 重试, 直接抛给外层。
                            # schema 重试的语义是"格式不对再试一次", 与撞墙无关;
                            # 旧行为 3×W 连续白等 (W=300s 时最坏 15 分钟)。"重派"有专门
                            # 出口: 外层 agent_timeout → P1 failover 用 2× 墙重跑一次。
                            raise
                        # 非超时错误: 按文案 hash 做"同一错误连续出现"循环检测。
                        # (超时已在上方 raise, 不参与循环检测, 这正是超时豁免的实现)
                        _err_hash = hashlib.md5(last_error.encode()).hexdigest()[:8]
                        if _err_hash == _prev_error_hash:
                            logger.warning(f"循环检测命中: 同一错误连续出现: {last_error[:80]}")
                            ar = AgentResult(success=False, error=f"循环检测命中: {last_error[:80]}", label=label)
                            break
                        _prev_error_hash = _err_hash
                        if retry == max_retries - 1:
                            raise
                        continue
            finally:
                # 修复 #020: 用 try/finally 显式 cancel 心跳
                # 原 bug: _hb_task 启动后永不取消，即使主任务已 cancel，心跳继续打印"执行中"
                if _hb_task and not _hb_task.done():
                    _hb_task.cancel()
                    try:
                        await _hb_task
                    except (asyncio.CancelledError, Exception):
                        pass

            if ar is None:
                ar = AgentResult(success=False, error=last_error or "未知错误", label=label)

            # 交付物已落盘 → 空转收尾不判死（见 _deliverables_saved 的事故说明）。
            # 放在 failover 之前: 已经写完了的节点不该被整条重派（白烧一倍额度）。
            if (not ar.success) and ar.exit_reason in _DELIVERABLE_SAVED_REASONS:
                _saved = _deliverables_saved(effective_prompt, start)
                if _saved:
                    logger.warning(
                        "Agent [%s] 收尾=%s 但交付物已落盘 %s → 改判 deliverable_complete",
                        label, ar.exit_reason, ", ".join(_saved[:3]),
                    )
                    ar.success = True
                    ar.exit_reason = "deliverable_complete"
                    ar.error = ""
                    ar.diagnostic = (ar.diagnostic or "") + f" [deliverable_saved: {', '.join(_saved[:3])}]"

            # 修② (P0-2, 2026-11-04): 零产出禁放行门 — 「必需文件类」节点申报 success
            # 但必需文件 0 落盘且无验证器通过记录 → 翻判契约类失败, 随后走①白名单
            # 定向重派 (独立预算 + 同失败早停)。门自身 env XIAOLEI_AGENT_NO_PROGRESS_GATE
            # 门控 (默认开, 0=关回滚老行为), 非必需文件类/无证据键/已豁免全部 no-op。
            # 2026-11-15 (P2): 先做「工具预算到点」结局分级 —— 命令被 timeout 砍的
            # 节点翻成 tool_timeout（重派时给「加大 timeout 重发同一条命令」的定向
            # 指令）, 再进零产出门（后者只认必需文件, 与本判据互补）。
            ar = _tool_timeout_gate(ar)
            ar = _no_progress_gate(ar, prompt)

            ar = await _failover_retry(ar)
            # 修⑧ (2026-11-04): 三分诊断 — 按死因 exit_reason 归类 (零产出/静默/
            # 验证契约), 序列出 + 建议调哪个 env (对齐 Claude Code 三分诊断)。
            # 必须在 _failover_retry **之后** 附加 — 早停签名 (_failure_sig) 算的是
            # gate 翻判后的 diagnostic, 若在 failover 前就追加三分诊断文本, sig 会
            # 与重派轮不一致 → 早停失效, 烧满预算。
            ar = _attach_three_way_diagnosis(ar)
            ar = _attach_mechanical_summary(ar, agent_id)

            icon = "✅" if ar.success else "⚠️"
            detail = f"({ar.execution_time:.1f}s)"
            if not ar.success and ar.error:
                detail += f" {ar.error[:60]}"
            print(f"    \033[32m{icon} {label} {detail}\033[0m")
            _ar_success = ar.success
            _ar_exit_reason = getattr(ar, "exit_reason", "") or ""

            # B7 状态机钩子 (docs/TECH_SPEC_sharedbus_comm.md 板块 B7): 节点终局处
            # 把事件喂给本 run 的 DAGStateMachine —— 成功 → node_done; 契约/验证类
            # 失败 → checker_fail (定点回炉, 只回炉当事节点); 其余硬失败 → node_failed
            # (+ 下游级联 SKIPPED)。默认 env XIAOLEI_DAG_STATE_MACHINE 关 → hook 全
            # 返回 None, 走上面既有 _failover_retry/_no_progress_gate 老路径, 行为零
            # 变化 (负向对照)。状态机自身异常吞掉, 绝不阻断节点返回。
            try:
                from . import state_machine as _sm
                if ar.success:
                    _done = _sm.hook_node_done(_dag_node_label)
                    # 2026-11-16: 验收分离 —— 验证器证据门通过(ar.metadata.verification_pass)
                    # 才把节点从 DONE 升到 VERIFIED；未验证仍停在 DONE(做完≠验过)。
                    _meta = getattr(ar, "metadata", None)
                    if (_done is not None and isinstance(_meta, dict)
                            and _meta.get("verification_pass") is True):
                        _sm.hook_verified(_dag_node_label, {"verification_pass": True})
                elif ar.exit_reason in _CONTRACT_FAILOVER_REASONS:
                    _sm.hook_checker_fail(
                        _dag_node_label, {"exit_reason": ar.exit_reason, **classify_failure(ar)}
                    )
                else:
                    _sm.hook_node_failed(_dag_node_label)
            except Exception:
                logger.warning(
                    f"Agent [{label}] B7 状态机钩子异常 (不影响节点返回): "
                    f"{traceback.format_exc()}"
                )

            # 2026-11-19: 快照默认落盘（编排结束强制保存终态）。
            # 门控改为默认开：XIAOLEI_DAG_SM_SNAPSHOT=0/false/off/no 可关闭。
            _save_dag_sm_snapshot_if_enabled(_dag_node_label)

            return ar

    except asyncio.TimeoutError:
        print(f"    \033[33m⏰ {label} (超时 {timeout:.0f}s)\033[0m")
        # P4 (2026-10-27): 超时也给出精确 exit_reason + 超时值。
        # 旧实现只有 error='超时' (diagnostic/exit_reason 全空), 两个后果:
        #   1. P1 failover 判不出这是可重试的 LLM 类失败;
        #   2. JS 桥的 error 映射取 diagnostic → null → 用户只看到
        #      'agent failed', 复盘得去翻 runs/<sid>/notes.md。
        _to_ar = AgentResult(
            success=False,
            error=f"执行超时 ({timeout:.0f}s 内未完成)",
            diagnostic=f"agent_timeout: {timeout:.0f}s",
            exit_reason="agent_timeout",
            label=label,
            agent_id=agent_id,
        )
        # P4: 撞墙同样走 failover (墙 ×2 重派一次), 而不是直接判死拖垮 DAG
        _to_ar = await _failover_retry(_to_ar)
        # 修⑧: 撞墙 (agent_timeout) 也走三分诊断 (静默类)
        _to_ar = _attach_three_way_diagnosis(_to_ar)
        # C2: 超时路径也喂状态机 + 落快照，监控页能看到节点终态（超时不在契约白名单，
        # 通常判 node_failed；若 failover 重派成功则判 node_done）。
        try:
            from . import state_machine as _sm_t
            if _to_ar.success:
                _sm_t.hook_node_done(_dag_node_label)
            else:
                _sm_t.hook_node_failed(_dag_node_label)
        except Exception:
            logger.warning(f"Agent [{label}] 超时路径状态机钩子异常: {traceback.format_exc()}")
        _save_dag_sm_snapshot_if_enabled(_dag_node_label)
        return _attach_mechanical_summary(_to_ar, agent_id)
    except Exception as e:
        print(f"    \033[31m❌ {label}: {str(e)[:80]}\033[0m")
        logger.warning(f"Agent [{label}] 异常: {traceback.format_exc()}")
        # C2: 异常路径也喂状态机 + 落快照
        try:
            from . import state_machine as _sm_e
            _sm_e.hook_node_failed(_dag_node_label)
        except Exception:
            logger.warning(f"Agent [{label}] 异常路径状态机钩子异常: {traceback.format_exc()}")
        _save_dag_sm_snapshot_if_enabled(_dag_node_label)
        return _attach_mechanical_summary(
            AgentResult(success=False, error=str(e), label=label, agent_id=agent_id),
            agent_id,
        )
    finally:
        _hb_task.cancel()
        # T5 (2026-11-05): 节点不死 standby — 门控 XIAOLEI_AGENT_STANDBY (默认 on, 2026-11-20):
        # 任务成功 **或 可回炉失败 (exit_reason ∈ _REWORK_STANDBY_REASONS)** → 不 reset、
        # 不打回通用池、mailbox 不终态释放, 进 standby 架 (run 结束+宽限后才回收)。
        # 唤醒复用 wait_mailbox_update/followup_task / repair_peer → claim_standby 拿回同一实例续跑。
        # 门控关 (0/off/auto 回滚) / 其它失败 → 完全走下面旧回收语义, 池回收一行不破坏。
        if _standby_release_decided(_ar_success, _ar_exit_reason):
            # C2: 进入 standby 前喂 AWAITING_PEER（守护：NEEDS_REWORK/FAILED 态会抛
            # ValueError，已在 except 内吞掉，保留节点原终态）。
            try:
                from . import state_machine as _sm_f
                _sm_f.hook_await_peers(_dag_node_label)
            except Exception:
                logger.warning(
                    f"Agent [{label}] standby await_peers 钩子异常: {traceback.format_exc()}"
                )
            _save_dag_sm_snapshot_if_enabled(_dag_node_label)
            try:
                _agent_pool.release(pool_agent, standby=True, label=label)
            except Exception:
                logger.warning(f"Agent [{label}] standby release 失败: {traceback.format_exc()}")
        else:
            # 修复 #019 同类 (2026-10-27 复核补): reset() 抛异常不能跳过 release,
            # 更不能让 finally 的异常冒泡覆盖 return 的 AgentResult —— 旧实现
            # `pool_agent.reset(); _agent_pool.release(pool_agent)` 两行裸调,
            # reset 一炸就永久泄漏一个池 agent。
            try:
                pool_agent.reset()
            except Exception:
                logger.warning(f"Agent [{label}] reset 失败 (仍归还池): {traceback.format_exc()}")
            try:
                _agent_pool.release(pool_agent)
            except Exception:
                logger.warning(f"Agent [{label}] release 失败: {traceback.format_exc()}")


def _validate_schema_with_status(output: Any, schema: Dict) -> tuple[bool, list[str]]:
    """代理 SchemaValidator 进行校验，返回 (valid, errors)。

    修复 #021: 原报告怀疑"未导入"是错的 — 本函数定义在 orchestrator.py:448，
    上方 line 372 直接调用（同文件内），不需要 import。
    """
    if not isinstance(schema, dict):
        return False, ["schema不是dict"]
    if not isinstance(output, dict):
        return False, ["输出不是dict"]
    from core.multi_agent_v2.tools.schema_validator import SchemaValidator

    validator = SchemaValidator()
    return validator.validate(output, schema)


def _validate_schema(output: Any, schema: Dict) -> Optional[Any]:
    """代理 SchemaValidator 进行校验"""
    if not isinstance(schema, dict):
        return None
    if not isinstance(output, dict):
        return None
    from core.multi_agent_v2.tools.schema_validator import SchemaValidator

    validator = SchemaValidator()
    valid, errors = validator.validate(output, schema)
    if not valid:
        return {"_error": "; ".join(errors), **output}
    return output


def reset() -> None:
    """重置全局状态"""
    pass


async def parallel(
    tasks: List[Dict[str, Any]],
    timeout: int = 120,
    on_agent_fail: Optional[Callable[[Dict, str], Any]] = None,
) -> List[AgentResult]:
    """并行执行多个子任务。

    Args:
        tasks: 任务列表，每个任务是 dict:
            {
                "prompt": str,           # 任务描述
                "label": str,            # 显示标签 (可选)
                "subagent_type": str,    # 子代理类型 (可选)
                "model": str,            # 指定模型 (可选)
                "timeout": int,          # 单任务超时 (可选)
            }
        timeout: 整体超时秒数
        on_agent_fail: 可选回调，某个子任务失败时调用
                       签名: on_agent_fail(task_dict, error_message)

    Returns:
        List[AgentResult] — 与 tasks 顺序对应的结果列表

    Example:
        results = await parallel([
            {"prompt": "搜索腾讯财报数据", "label": "财务分析"},
            {"prompt": "搜索腾讯负面新闻", "label": "舆情分析"},
            {"prompt": "搜索行业趋势", "label": "行业分析"},
        ])
    """
    # P4 (2026-10-27): 整体墙同样是"会被脚本写小"的一处 —— 默认 120s 比单
    # agent 的合法耗时还短, 一个人慢就整组 timeout 全灭 (且丢掉已完成的部分)。
    # 两条约束: ① 不低于下限 (300s); ② 不小于组内最大单任务墙, 否则单任务
    # 预算形同虚设。
    try:
        _per_task_max = max(
            float(t.get("timeout") or 0) for t in (tasks or [])) if tasks else 0.0
    except (TypeError, ValueError):
        _per_task_max = 0.0
    timeout = max(clamp_agent_timeout(timeout, "parallel"), _per_task_max)

    async def _run_one(task: Dict[str, Any]) -> AgentResult:
        prompt = task.get("prompt", "")
        label = task.get("label", prompt[:40])
        opts = {}
        if "model" in task:
            opts["model"] = task["model"]
        if "subagent_type" in task:
            opts["agentType"] = task["subagent_type"]
        if "timeout" in task:
            opts["timeout"] = task["timeout"]
        result = await agent(prompt, opts)
        if not result.success and on_agent_fail:
            try:
                if asyncio.iscoroutinefunction(on_agent_fail):
                    await on_agent_fail(task, result.error or "unknown")
                else:
                    on_agent_fail(task, result.error or "unknown")
            except Exception as cb_err:
                logger.warning(f"on_agent_fail 回调异常: {cb_err}")
        return result

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*[_run_one(t) for t in tasks], return_exceptions=True),
            timeout=timeout,
        )
        # Convert exceptions to AgentResult
        final = []
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                final.append(AgentResult(
                    success=False,
                    error=str(r),
                    label=tasks[i].get("label", tasks[i].get("prompt", "")[:40]),
                ))
            else:
                final.append(r)
        return final
    except asyncio.TimeoutError:
        return [
            AgentResult(success=False, error="并行执行超时", label=t.get("label", ""))
            for t in tasks
        ]


async def pipeline(
    steps: List[Dict[str, Any]],
    timeout_per_step: int = 120,
) -> AgentResult:
    """流水线执行：前一步的输出作为后一步的输入。
    
    自动检测步骤依赖关系：无 `{prev_output}` 引用的独立步骤会并行执行。
    ponytail: 从纯串行改为按依赖层级并行，缩短串行链耗时。

    Args:
        steps: 步骤列表，每个步骤是 dict:
            {
                "prompt": str,           # 任务描述模板 (可用 {prev_output} 引用上一步结果)
                "label": str,            # 显示标签 (可选)
                "subagent_type": str,    # 子代理类型 (可选)
            }
        timeout_per_step: 每步超时秒数

    Returns:
        AgentResult — 最后一步的结果

    Example:
        result = await pipeline([
            {"prompt": "搜索百度热搜数据", "label": "获取数据"},
            {"prompt": "分析以下数据并生成报告:\n{prev_output}", "label": "分析报告"},
        ])
    """
    if not steps:
        return AgentResult(success=True, output="", error=None, execution_time=0.0)

    # ponytail: 按依赖分层 — 使用 {prev_output} 的步骤必须等前一步
    levels = []
    current_level = []
    for step in steps:
        prompt_template = step.get("prompt", "")
        if "{prev_output}" in prompt_template:
            if current_level:
                levels.append(current_level)
                current_level = []
            current_level = [step]
            levels.append(current_level)
            current_level = []
        else:
            current_level.append(step)
    if current_level:
        levels.append(current_level)

    prev_output = ""
    for level in levels:
        if len(level) == 1:
            step = level[0]
            prompt_template = step.get("prompt", "")
            label = step.get("label", "步骤")
            prompt = prompt_template.replace("{prev_output}", prev_output[:3000])
            opts = {"timeout": timeout_per_step}
            if "subagent_type" in step:
                opts["agentType"] = step["subagent_type"]
            result = await agent(prompt, opts)
            if not result.success:
                result.error = f"流水线在步骤 [{label}] 失败: {result.error}"
                return result
            prev_output = str(result.output) if result.output else ""
        else:
            # 独立步骤并发执行
            async def _run_one(step):
                label = step.get("label", "步骤")
                opts = {"timeout": timeout_per_step}
                if "subagent_type" in step:
                    opts["agentType"] = step["subagent_type"]
                r = await agent(step.get("prompt", ""), opts)
                if not r.success:
                    r.error = f"流水线在步骤 [{label}] 失败: {r.error}"
                return r
            results = await asyncio.gather(*[_run_one(s) for s in level], return_exceptions=True)
            for i, r in enumerate(results):
                if isinstance(r, Exception):
                    return AgentResult(success=False, error=f"流水线步骤 [{level[i].get('label','?')}] 异常: {r}", label=level[i].get('label',''))
                if not r.success:
                    return r
            prev_output = str(results[-1].output) if results and results[-1].output else ""

    return result


__all__ = [
    "agent",
    "parallel",
    "pipeline",
    "AgentResult",
    "AgentPool",
    "reset",
]