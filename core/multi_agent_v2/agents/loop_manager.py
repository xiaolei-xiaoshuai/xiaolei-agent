"""外层循环管理器（Outer Loop）。

对标「ReAct 内层循环」之上的外层：每轮为每个 pending 任务启动一次内层
ReAct（通过传入的 `run_react_fn` 驱动），轮末检查全部验收条件，全部任务
done 且全部条件 satisfied 才结束；否则进入下一轮，直至 `max_iterations` 或
用户 `/goal stop`。

持久化：把每轮状态写入 `kind="outer_loop"` 的 JSONL 账本条目
（`core.memory.conversation_ledger.append_entry`），供续接与审计。

验证判据：条件的 `satisfied` 标志由调用方（如 `loop_handler`）基于
`core.multi_agent_v2.agents.verify_claim` 的验证器证据门（`verification_issue` /
`verification_verdict`）设定；本层仅聚合各条件的 satisfied 状态并做完成门
判定，不重复造一套证据逻辑。
"""

from __future__ import annotations

import inspect
import os
import re
import uuid
from typing import Any, Callable, Dict, List, Optional

from core.memory.conversation_ledger import append_entry

# run_react_fn(task_desc: str) -> dict  —— 内层 ReAct 返回 {success, ...}
RunReactFn = Callable[[str], Dict[str, Any]]

# 完成门判定所用的 exit_reason
_EXIT_ALL_DONE = "all_done"
_EXIT_MAX_ITERATIONS = "max_iterations_reached"
# 新增（F6）：同一任务连续失败判卡死 / 外层循环墙钟触顶
_EXIT_TASK_STUCK = "task_stuck"
_EXIT_WALL_CAP = "wall_cap_reached"
# 2026-11-29：内层以「等用户操作/确认」交接收尾 —— 暂停（非失败），不计卡死
_EXIT_WAITING_USER = "waiting_for_user"


def _strict_waiting_enabled() -> bool:
    """waiting_source 权威判定开关；默认 1，0/off 回滚旧前缀判定。

    实时读取 env（与项目其它 XIAOLEI_ 开关惯例一致），便于测试与运行时回滚。
    """
    raw = os.environ.get("XIAOLEI_LOOP_WAITING_SOURCE_STRICT", "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


_FORCED_STOP_REASONS = frozenset(
    {
        "idle_round_limit",
        "no_write_file_fallback",
        "no_progress_8_rounds",
        "round_limit",
        "wall_cap_reached",
        "loop_detected",
    }
)


def _is_forced_stop_reason(reason: Any) -> bool:
    """是否为强制终止类 exit_reason（含 middleware_kill_* 全族）。

    2026-12-13: 现场 40f145cc —— plan_check 循环检测强杀走的是
    "middleware_kill_plan"，不在精确集合里，导致被误判 waiting_for_user。
    react_core._result_success 也用 startswith("middleware_kill") 口径，此处对齐。
    """
    r = str(reason or "")
    return r in _FORCED_STOP_REASONS or r.startswith("middleware_kill")


def _is_waiting_handoff(result: Any) -> bool:
    """2026-11-29: 内层结果是否为「等待用户」交接（区别于失败）。

    2026-12-13 修复: 以 waiting_source 为权威判定：
      - "user_clarification" → True（真·澄清中间件中断，等用户 resume）
      - "forced_stop" / "system_error" 等非用户来源 → False（强制终止/系统错误
        被收尾兜底补成"需要您的确认"前缀时，不再被误判为等待用户）
      - None（旧调用/未打来源标记）→ 回退旧前缀判定，保持向后兼容
    success=False 且命中任一交接信号：
      ① result 带非空 clarification_options；
      ② answer 以「需要您的确认」开头。

    等待不是失败：不许进卡死计数（现场 0d47ab51 —— 合法交接被算成 3 连败，
    task_stuck 把循环拉闸）。
    """
    if not isinstance(result, dict) or result.get("success"):
        return False
    src = result.get("waiting_source")
    if _strict_waiting_enabled() and src is not None:
        if src == "user_clarification":
            return True
        # 显式非用户来源（forced_stop/system_error/...）→ 不是等待
        return False
    # 回退旧判定（src is None 或开关关闭）。先排除强制终止类失败 reason：
    # 它们即使被兜底补了"需要您的确认"前缀也不是真等待。
    if _strict_waiting_enabled() and _is_forced_stop_reason(
        result.get("exit_reason", "")
    ):
        return False
    if result.get("clarification_options"):
        return True
    return str(result.get("answer", "") or "").startswith("需要您的确认")


# ---------------------------------------------------------------------------
# 2026-11-29: 「过程许可」类验收条件过滤（现场 0d47ab51 实测报告 §3「死结」）
# ---------------------------------------------------------------------------
# 条件文案里的「等用户接管 / 需要您确认 / 停下来等…」是**过程约束**（怎么做），
# 不是验收条件（做成什么样）：证据门永远产不出「用户已接管」证据，0/N 永不满
# → 循环必死（「需要停下来/不好操作的地方等用户接管」被登记成条件，3 轮全不满）。
# 修法：条件按句（[；;。] 切）拆，命中过程许可语义的短句 → 摘出登记进
# process_constraints 并附注到首个任务 desc（内层仍看得见「哪里该停手等人」），
# 验收条件只留真条件。真条件（「确认输出与预期一致」「测试通过」「文件含 API Key」）
# 不命中 —— 句级 + ≤40 字 + 动词后跟人称/用户，宁可漏摘不误杀。
# 门控：XIAOLEI_LOOP_PROCESS_PERMISSION=0/off → 原样登记（回滚旧行为）。


def _process_permission_gate() -> bool:
    raw = (os.environ.get("XIAOLEI_LOOP_PROCESS_PERMISSION") or "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


# 保守口径：人称（我/您/你/用户/使用者）紧跟 等/需要/请 之后，或「需要停下来」
# 等自述句式。不含「您完成后」这类易误杀真条件的模式。
_PROCESS_PERMISSION_CLAUSE_RE = re.compile(
    r"(等|需要|需|请|麻烦)(我|您|你|用户|使用者)(接管|确认|操作|参与|输入|回复|完成|审批)"
    r"|需要?停下来"
    r"|让我(接管|操作|完成|输入|处理)"
    r"|由我(接管|操作|完成|输入|处理)"
    r"|我来(接管|操作|完成|处理|输入)"
    r"|人工(接管|操作|确认)"
    r"|需要(您|我|你|用户|使用者)(动手|亲自|亲手)"
)


def _split_process_permission(text: str) -> tuple:
    """拆一条条件文案：(kept_text, dropped_clauses)。

    门控关 / 整句非许可 → (原文, [])。kept 为空（整条都是过程许可）→ ("", dropped)。
    """
    text = (text or "").strip()
    if not text or not _process_permission_gate():
        return text, []
    clauses = [c.strip() for c in re.split(r"[；;。]", text) if c.strip()]
    if not clauses:
        return text, []
    kept, dropped = [], []
    for c in clauses:
        if len(c) <= 40 and _PROCESS_PERMISSION_CLAUSE_RE.search(c):
            dropped.append(c)
        else:
            kept.append(c)
    if not kept:
        return "", dropped
    return "；".join(kept), dropped


# ---------------------------------------------------------------------------
# XIAOLEI_LOOP_* 三道 env 门控闸的单一读法（默认实现修复但每条可单独关闭）
# 全部集中于此，loop_handler 复用，避免多处解析 env 造成口径漂移。
# ---------------------------------------------------------------------------

def _loop_stuck_max() -> int:
    """卡死检测阈值 N：某任务连续 N 轮 success=False → 提前停（task_stuck）。

    默认 3（修复默认开）；"0"/"off" = 关（回滚旧行为，照烧 max_iterations）。
    """
    raw = (os.environ.get("XIAOLEI_LOOP_STUCK_MAX") or "3").strip().lower()
    if raw in ("0", "off"):
        return 0
    try:
        v = int(raw)
    except ValueError:
        return 3
    return v if v > 0 else 0


def _loop_wall_cap_s() -> float:
    """外层循环墙钟上限（秒）：elapsed > cap → 提前停（wall_cap_reached）。

    默认 0 = 关（不设不启用）；设正数才启用。
    """
    raw = (os.environ.get("XIAOLEI_LOOP_WALL_CAP_S") or "0").strip().lower()
    if raw in ("", "0", "off"):
        return 0.0
    try:
        v = float(raw)
    except ValueError:
        return 0.0
    return v if v > 0 else 0.0


def _loop_budget_cap() -> int:
    """/goal add 扩预算的迭代上限：扩预算时 min(cap, max(当前, iteration+10))。

    默认 50；"0"/"off" = 不封顶（回滚旧无界行为）。
    """
    raw = (os.environ.get("XIAOLEI_LOOP_BUDGET_CAP") or "50").strip().lower()
    if raw in ("0", "off"):
        return 0
    try:
        v = int(raw)
    except ValueError:
        return 50
    return v if v > 0 else 0


# 与 loop_handler._extract_written_files 口径一致的文件路径提取正则，
# 供 loop_manager 自用（避免跨模块循环导入）。
_WRITE_PATH_RE_INTERNAL = re.compile(r"✅ 已写入文件:\s*(\S+)")
_EDIT_PATH_RE_INTERNAL = re.compile(r"✅ 编辑完成:\s*(\S+)")


class LoopManager:
    """外层循环状态机与驱动。"""

    def __init__(self, user_id: str, session_id: str):
        """初始化外层循环管理器。

        实例创建后尚未关联具体循环，必须先调用 `start_loop` 才能追加任务 /
        条件或运行迭代。
        """
        self.user_id = user_id
        self.session_id = session_id

        # 当前循环标识；None 表示尚未 start_loop
        self.loop_id: Optional[str] = None
        self.iteration = 0
        self.max_iterations = 10

        # tasks: [{"desc": str, "done": bool}]
        self.tasks: List[Dict[str, Any]] = []
        # conditions: [{"desc": str, "satisfied": bool}]
        self.conditions: List[Dict[str, Any]] = []

        self.exit_reason: Optional[str] = None
        self.done = False

        # 卡死计数（F6）：按任务**下标**持久跟踪连续失败次数。
        # 不随 t["done"] 翻转清零，也不随验收失败的全量重置（done→False）清零 ——
        # 同一任务连续 N 轮没过就算，穿透修复机制。成功一次即清零该任务计数。
        self._stuck: Dict[int, int] = {}

        # 2026-12-03 Phase2: 每任务最近一次看到的规格进展 ratio（统一进展信号）。
        # 成功清零/失败累加的 _stuck 外，再加一条：ratio 真涨了（哪怕本轮 success
        # =False）就算"有进展"→ 清零卡死计数；不涨则照旧累加。治"反复验收/未完成/
        # 接续"里"每套计数器各算各的、不看距完整交付还差几项"。
        self._spec_progress_seen: Dict[int, float] = {}

        # 事件触发型循环标记（/loop 注册的循环为 True，/goal 一次性自检为 False）。
        # 跨会话续接时由账本 meta.watch 还原。
        self.watch: bool = False

        # 2026-11-29: 从验收条件里摘出的「过程约束」短句（「等用户接管」类）——
        # 不计验收、随首任务 desc 附注下发内层，账本 meta.process_constraints 持久化。
        self.process_constraints: List[str] = []

        # 2026-11-29 (D 组第 5 坑, 现场 cf934e6e 轮 4/5/6 振荡): 最近一次重驱时
        # 用户输入里带的「回复正文」。旧行为 D 通道输入只用来识别重驱哪个循环，
        # 正文被丢弃 → 内层看不到用户的确认/答复，在同一交接点反复追问、循环
        # 永远停在 waiting_for_user。现在随任务 desc 附注下发（run_iteration
        # 拼块），账本 meta.latest_user_reply 持久化；每次重驱覆盖为最新正文。
        self.latest_user_reply: str = ""

        # 2026-12-03 (数据引用门自复核, 发现⑧): 跨任务/跨轮累积的门拒收/自复核放行
        # 事件（各任务 result["gate_events"] 汇入, 带上限 50）→ persist 落 meta,
        # /goal status + Hermes 报告「质检门修改记录与统计」消费。旧账本无此键,
        # restore 用 .get 默认 [] 不破坏既有条目。
        self._gate_events: List[Dict[str, Any]] = []

        # ---------- 阶段分配（Stage allocation） ----------
        # 当前执行阶段（1-based）。外层循环按阶段推进：同一阶段内全部任务 done
        # 后自动进入下一阶段，并把上一阶段产出回填到下一阶段的系统提示词里。
        self.current_stage: int = 1
        # 已完成的阶段编号列表（1-based）。
        self.completed_stages: List[int] = []
        # 每阶段累积产出：{stage: {"tasks": [...], "written_files": [...], "final_answer": ""}}
        self.stage_results: Dict[int, Dict[str, Any]] = {}

    def start_loop(self, tasks: List[str], conditions: List[str],
                   max_iterations: int = 10) -> str:
        """启动新外层循环，返回 loop_id。

        会重置本次循环的全部状态（迭代次、任务、条件、完成标记）。
        """
        self.loop_id = str(uuid.uuid4())
        self.iteration = 0
        self.max_iterations = int(max_iterations)
        self.tasks = [
            {"desc": t, "done": False, "_original_desc": t, "stage": 1,
             "depends_on": [], "result": None}
            for t in tasks
        ]
        # 阶段分配：重置当前阶段与已完成阶段/阶段产出
        self.current_stage = 1
        self.completed_stages = []
        self.stage_results = {}
        # 2026-11-29: 条件先过「过程许可」过滤 —— 摘出的短句进 process_constraints
        # 并附注到首个任务 desc（内层仍看得见「哪里该停手等人」），验收条件只留真条件。
        self.process_constraints = []
        _kept: List[str] = []
        for c in conditions:
            kept, dropped = _split_process_permission(c)
            if kept:
                _kept.append(kept)
            if dropped:
                self.process_constraints.extend(dropped)
        if self.process_constraints and self.tasks:
            _note = "；".join(dict.fromkeys(self.process_constraints))
            self.tasks[0]["desc"] = (
                f"{self.tasks[0]['desc']}（过程约束，不计验收条件：{_note}）"
            )
        self.conditions = [{"desc": c, "satisfied": False} for c in _kept]
        self.exit_reason = None
        self.done = False
        self._stuck = {}
        self._spec_progress_seen = {}
        return self.loop_id

    def add_task(self, task_desc: str, stage: Optional[int] = None,
                 depends_on: Optional[List[int]] = None) -> None:
        """向当前循环追加任务。

        stage：任务所属阶段（1-based）。不传则默认当前阶段 `current_stage`；
        depends_on：本任务依赖完成的阶段编号列表，全部完成后方可执行。
        """
        if self.loop_id is None:
            raise RuntimeError("未启动循环，请先调用 start_loop")
        if stage is None:
            stage = self.current_stage
        self.tasks.append({
            "desc": task_desc, "done": False,
            "stage": int(stage),
            "depends_on": list(depends_on or []),
            "result": None,
        })

    def add_condition(self, condition_desc: str) -> None:
        """向当前循环追加验收条件。

        2026-11-29: 先过「过程许可」过滤（同 start_loop）：摘出的短句进
        process_constraints 并附注到首个未完成任务 desc，不进入验收条件。
        """
        if self.loop_id is None:
            raise RuntimeError("未启动循环，请先调用 start_loop")
        kept, dropped = _split_process_permission(condition_desc)
        if kept:
            self.conditions.append({"desc": kept, "satisfied": False})
        if dropped:
            self.process_constraints.extend(dropped)
            _note = "；".join(dropped)
            target = next((t for t in self.tasks if not t.get("done")), None)
            if target is not None and _note not in target["desc"]:
                target["desc"] = f"{target['desc']}（过程约束，不计验收条件：{_note}）"

    # ------------------------------------------------------------------
    # 阶段分配辅助（Stage allocation）
    # ------------------------------------------------------------------

    def _total_stages(self) -> int:
        """所有任务中最大的阶段编号；无任务时返回 1。"""
        if not self.tasks:
            return 1
        return max(1, max(int(t.get("stage", 1)) for t in self.tasks))

    async def _run_react_with_anchor(
        self,
        run_react_fn: Any,
        task_desc_full: str,
        task: Dict[str, Any],
        is_coroutine: bool,
    ) -> dict:
        """跑一轮内层 run_react, goal_anchor 传**原始任务**而非脚手架拼接体。

        2026-12-19 (0fa9f012 根因③): task_desc_full 里带【本阶段任务】/
        【用户最新回复】/阶段回填块, 若整段进 goal_anchor → spec_snapshot
        冻结源被上一阶段产出/回复里的实体污染, 规格对账门把「本阶段根本没
        要求的实体」判成任务书点名硬缺项, 驳回 complete。原始任务 =
        task["_original_desc"] (无该键时退 task["desc"]), 即用户真正点名的需求。
        run_react_fn 无 goal_anchor 参数时 (旧签名) 退回不传, 行为不变。
        """
        _anchor = str(task.get("_original_desc") or task.get("desc") or "").strip()
        import inspect as _inspect

        try:
            _params = _inspect.signature(run_react_fn).parameters
        except (TypeError, ValueError):
            _params = {}
        if "goal_anchor" in _params and _anchor:
            if is_coroutine:
                return await run_react_fn(
                    task_desc_full, goal_anchor=_anchor
                )  # type: ignore[misc]
            return run_react_fn(task_desc_full, goal_anchor=_anchor)
        if is_coroutine:
            return await run_react_fn(task_desc_full)  # type: ignore[misc]
        return run_react_fn(task_desc_full)


    def _stage_runnable(self, task: Dict[str, Any]) -> bool:
        """判断任务是否可执行：属于当前阶段且其依赖阶段均已完成。"""
        if int(task.get("stage", 1)) != self.current_stage:
            return False
        for dep in task.get("depends_on") or []:
            if int(dep) not in self.completed_stages:
                return False
        return True

    def _advance_stage_if_ready(self) -> None:
        """若当前阶段全部任务已 done，则推进到下一阶段。

        幂等：当前阶段无任务、或仍有未 done 任务时不推进；会越过空阶段。
        上限不超过 _total_stages()，避免在全部阶段完成后 current_stage
        无限递增（死循环）。
        """
        total = self._total_stages()
        while self.current_stage <= total:
            stage_tasks = [t for t in self.tasks if int(t.get("stage", 1)) == self.current_stage]
            if not stage_tasks:
                # 空阶段：越过，但已达总阶段上限则停
                if self.current_stage >= total:
                    break
                self.current_stage += 1
                continue
            if all(t.get("done") for t in stage_tasks):
                if self.current_stage not in self.completed_stages:
                    self.completed_stages.append(self.current_stage)
                if self.current_stage >= total:
                    break
                self.current_stage += 1
                continue
            break
        # 防御性上钳：永不超过总阶段数
        if self.current_stage > total:
            self.current_stage = total

    def _accumulate_stage_result(self, task: Dict[str, Any], result: Optional[dict]) -> None:
        """把单个任务的执行结果累积到其所属阶段的 stage_results，供回填。"""
        if result is None:
            return
        stage = int(task.get("stage", 1))
        sr = self.stage_results.setdefault(
            stage, {"tasks": [], "written_files": [], "final_answer": ""})
        task_record = {
            "desc": task.get("desc", ""),
            "stage": stage,
            "done": bool(task.get("done")),
            "answer": str(result.get("answer", "") or ""),
            "success": bool(result.get("success", False)),
        }
        sr["tasks"].append(task_record)
        # 提取写入/编辑的文件路径（与 loop_handler._extract_written_files 口径一致）
        paths: List[str] = []
        for r in (result.get("tool_results") or []):
            if not isinstance(r, dict):
                continue
            if not r.get("success") and not r.get("ok"):
                continue
            res = r.get("result")
            data = (res.get("data", "") if isinstance(res, dict) else r.get("data", "")) or ""
            for m in list(_WRITE_PATH_RE_INTERNAL.finditer(data)) + \
                     list(_EDIT_PATH_RE_INTERNAL.finditer(data)):
                p = m.group(1)
                if p not in paths:
                    paths.append(p)
        for p in paths:
            if p not in sr["written_files"]:
                sr["written_files"].append(p)
        # 以最后一个成功任务的 answer 作为该阶段最终答复
        if result.get("success"):
            ans = str(result.get("answer", "") or "").strip()
            if ans:
                sr["final_answer"] = ans

    def _build_stage_context_block(self) -> str:
        """构造喂给下一阶段任务的系统提示词回填块。

        第一阶段且无已完成阶段/上一阶段产出时返回 ""，保持提示词原貌。
        其余情况包含：当前阶段/总阶段、已完成阶段（前面的整体状态）、上一阶段产出
        （写入文件、最终答复、各任务结果简览）。用户反馈（latest_user_reply）
        由 run_iteration 的 _reply_block 另行拼接，此处不重复。
        """
        if self.current_stage <= 1 and not self.completed_stages:
            return ""
        lines: List[str] = []
        total = self._total_stages()
        lines.append("【阶段上下文（系统提示词回填）】")
        lines.append(f"当前阶段：{self.current_stage} / {total}")
        if self.completed_stages:
            lines.append(f"已完成阶段：{', '.join(str(s) for s in self.completed_stages)}")
        prev_stage = self.current_stage - 1
        if prev_stage >= 1 and prev_stage in self.stage_results:
            sr = self.stage_results[prev_stage]
            lines.append(f"\n上一阶段（第 {prev_stage} 阶段）产出：")
            wf = sr.get("written_files") or []
            if wf:
                lines.append("  写入文件：")
                for p in wf:
                    lines.append(f"    - {p}")
            fa = (sr.get("final_answer") or "").strip()
            if fa:
                # 2026-12-13 现场 dd4371a3: 上一阶段长答复(含"Temporal 实现..."等)截断后
                # 直接黏上下一阶段任务描述, agent 误以为"任务描述被截断"而停下问用户。
                # 收窄到 200 字并明确标注这是"上一阶段答复"(背景), 不是你的任务。
                lines.append(f"  上一阶段最终答复（仅供参考，非你的任务）：{fa[:200]}")
            tasks = sr.get("tasks") or []
            if tasks:
                lines.append("  各任务结果（简览）：")
                for t in tasks:
                    ans = str(t.get("answer", "") or "").strip()
                    # 同样收窄，避免长答复淹没真正的当前任务
                    lines.append(
                        f"    - [{t.get('stage')}] {t.get('desc','')[:60]}: "
                        f"{'成功' if t.get('success') else '失败'} "
                        f"{ans[:100]}")
        return "\n".join(lines)

    def get_status(self) -> dict:
        """返回 {loop_id, iteration, tasks, conditions, exit_reason, done, max_iterations}。"""
        return {
            "loop_id": self.loop_id,
            "iteration": self.iteration,
            "tasks": [dict(t) for t in self.tasks],
            "conditions": [dict(c) for c in self.conditions],
            "exit_reason": self.exit_reason,
            "done": self.done,
            "max_iterations": self.max_iterations,
            "process_constraints": list(getattr(self, "process_constraints", [])),
            # 阶段信息（新增）
            "current_stage": self.current_stage,
            "completed_stages": list(self.completed_stages),
            "total_stages": self._total_stages(),
        }

    def stop_loop(self) -> str:
        """强制终止，设置 exit_reason="user_stopped"，返回 exit_reason。"""
        self.exit_reason = "user_stopped"
        self.done = True
        return self.exit_reason

    def check_all_conditions(self) -> bool:
        """判断所有验收条件是否满足。

        条件列表为空时按空集判定返回 True；否则要求每条条件的
        `satisfied` 均为 True。各条件的 satisfied 标志应由调用方基于
        verify_claim 的证据门（verification_issue / verification_verdict）
        设定，本层仅做聚合判定。
        """
        if not self.conditions:
            return True
        return all(c.get("satisfied") is True for c in self.conditions)

    async def run_iteration(self, run_react_fn: RunReactFn) -> dict:
        """运行一轮外层循环（阶段感知版）。

        对每个 pending（未 done）且属于当前阶段、依赖阶段均已完成的任务
        调用 `run_react_fn(task_desc)`，依据返回值中的 `success` 标记
        done/failed。任务完成后把结果累积到所属阶段的 `stage_results`；
        本阶段全部任务 done 后自动推进到下一阶段（`_advance_stage_if_ready`）。
        轮末检查全部验收条件；全部任务 done 且全部条件 satisfied 则循环结束
        （exit_reason="all_done"）；达到 max_iterations 则结束
        （exit_reason="max_iterations_reached"）。

        系统提示词回填：`_build_stage_context_block()` 将「前面的整体状态」
        （当前/总阶段、已完成阶段）与「上一阶段产出」（写入文件、最终答复、
        各任务结果）拼入下一阶段任务的提示词前；用户反馈（latest_user_reply）
        通过 _reply_block 另行拼接。

        返回 {tasks_done, tasks_total, conditions_satisfied, conditions_total,
        all_done, exit_reason, stuck_task, stuck_count, waiting, waiting_task,
        current_stage, completed_stages, total_stages}。

        新增 exit_reason="task_stuck"（F6）：XIAOLEI_LOOP_STUCK_MAX 开（默认 3）
        时，某任务连续 N 轮 success=False（计数按下标持久、穿透验收全量重置）
        → 轮末定标 task_stuck 并 done=True，提前停（不烧满 max_iterations）。
        stuck_task/stuck_count 回传卡死任务的下标描述与连续失败次数，供调用方
        print_warning。关闸（=0）时该分支永不命中，回旧 max_iterations_reached 行为。

        新增 exit_reason="waiting_for_user"（2026-11-29）：某任务内层以「等用户
        操作/确认」收尾（_is_waiting_handoff 命中）→ 定标 waiting_for_user，
        **done 保持 False（暂停 ≠ 结束）**：等待不计卡死（该任务计数清零），
        优先于 task_stuck 判定（人在环上时先停手等人，卡死事实留持下次续驱动
        重新累积）。调用方（loop_handler）见此 exit_reason 打印交接指引并停驱动，
        循环保持可续接（list_pending_loops 认 done==False，-c / 事件 tick /
        /goal add 都能重新驱动）。
        """
        self.iteration += 1
        is_coroutine = inspect.iscoroutinefunction(run_react_fn)

        # 阶段推进：若当前阶段已全部完成，自动进入下一阶段（幂等，越过空阶段）。
        self._advance_stage_if_ready()

        # 系统提示词回填块：前面的整体状态 + 上一阶段产出（下一阶段会消费）。
        _stage_block = self._build_stage_context_block()

        # 2026-11-29 (D 组第 5 坑): 最近一次重驱带来的用户回复正文随任务 desc
        # 附注下发内层 —— 内层上一轮问的问题若回复已答复，直接按回复结论行动，
        # 不再重问、不再重新探测已确认的事项。无回复时（新循环 / 事件 tick
        # 重驱）_reply_block 为空，行为与旧版完全一致。
        _reply = str(getattr(self, "latest_user_reply", "") or "").strip()
        _reply_block = ""
        if _reply:
            _reply_block = (
                f"\n\n【用户最新回复】{_reply[:4000]}"
                "\n（这是用户对你上一轮所提问题的答复、或确认用户侧操作已完成——"
                "直接按回复的结论行动，不要重复追问同一个问题、"
                "也不要重新探测已确认过的事项。）"
            )

        # 循环体前的空绑定: 全任务已 done 的再驱动轮次 (外层循环「继续」通道
        # 直接命中) 循环体 0 执行, 尾部返回 dict 的 result.get 不能炸
        # UnboundLocalError (b4cfc2e0 加 waiting_source 透传时引入)。
        result: Optional[dict] = None
        _last_inner_exit = ""  # 2026-12-13: 本轮最后一个失败任务的内层 exit_reason
        for i, task in enumerate(self.tasks):
            if task["done"]:
                continue
            # 阶段分配：只执行当前阶段且其依赖阶段均已完成的任务；
            # 其它阶段任务留给后续轮次（阶段推进后）再执行。
            if not self._stage_runnable(task):
                continue
            # 2026-12-13 现场 dd4371a3: 回填块末尾的上一阶段答复若直接黏在任务描述前,
            # agent 会把"…Temporal 实现"误读成任务描述被截断、停下来问用户。
            # 用明确边界隔开, 并把"本阶段任务"放最前且加标签, 让 agent 一眼分清任务 vs 背景。
            _task_desc = (task.get("_original_desc") or task["desc"])
            if _stage_block:
                _parts = ["【本阶段任务】" + _task_desc]
                if _reply_block:
                    _parts.append(_reply_block.strip())
                _parts.append(_stage_block)
                _td = "\n\n".join(_parts)
                # 2026-12-19 (0fa9f012 根因③): 给 run_react 的 goal_anchor 传
                # **原始任务**(_original_desc), 不让【本阶段任务】/【用户最新回复】/
                # 阶段回填块的脚手架文字进 spec_snapshot 冻结源 —— 否则上一阶段
                # 产出/回复里的实体(如 task_queue.py) 会被规格对账门当成「任务书
                # 点名」硬缺项, 本阶段没碰它也驳回 complete (宁缺勿误杀)。
                result = await self._run_react_with_anchor(
                    run_react_fn, _td, _task_desc, is_coroutine
                )
            else:
                _td = _task_desc + _reply_block
                # goal_anchor = 原始任务(desc 或 _original_desc), 同样不带脚手架。
                result = await self._run_react_with_anchor(
                    run_react_fn, _td, _task_desc, is_coroutine
                )
            ok = bool((result or {}).get("success", False))
            task["done"] = ok
            # 累积本阶段产出（供下一阶段系统提示词回填）
            self._accumulate_stage_result(task, result)
            # 2026-11-29: 「等待用户」交接 — 不是失败：done 保持 False、打
            # waiting 标记、卡死计数清零（等待期不累积，续驱动后再算）。
            waiting = _is_waiting_handoff(result or {})
            task["waiting"] = waiting
            # 2026-12-13: 记下本轮最后一个失败任务的内层 exit_reason，
            # 用于强制终止时如实对外暴露真因（而非伪装成 waiting_for_user）。
            if not ok and not waiting:
                _last_inner_exit = str((result or {}).get("exit_reason", "") or "")
            # 卡死计数：成功 / 等待 → 清零；否则失败累加。
            self._stuck[i] = (
                0 if (ok or waiting)
                else self._stuck.get(i, 0) + 1
            )

            # 2026-12-03 (发现⑧): 累积各任务数据引用门的拒收/自复核放行事件
            # （result["gate_events"] 经 react_core _collect_output_evidence 透传）,
            # 带上限 50 防无限增长；末次快照由门侧保证, 这里只 append。
            _gev = (result or {}).get("gate_events")
            if _gev:
                self._gate_events.extend(_gev)
                if len(self._gate_events) > 50:
                    del self._gate_events[:len(self._gate_events) - 50]

        # 幂等收尾推进：本轮若把当前（且为最后一）阶段的全部任务做完，
        # 也要把该阶段标进 completed_stages（否则 all_done 先触发、循环结束，
        # 最后一阶段会漏标）。与轮首推进语义相同、可安全重复。
        self._advance_stage_if_ready()

        tasks_done = sum(1 for t in self.tasks if t["done"])
        tasks_total = len(self.tasks)
        conditions_satisfied = self.check_all_conditions()
        conditions_total = len(self.conditions)

        all_done = (tasks_done == tasks_total) and conditions_satisfied
        exit_reason: Optional[str] = None
        stuck_hit: Optional[tuple] = None
        waiting_hit: Optional[int] = None
        if all_done:
            exit_reason = _EXIT_ALL_DONE
            self.done = True
        else:
            # 2026-11-29: 等待用户优先于卡死判定 —— 人在环上时先停手等人；
            # 卡死事实保留（计数已清零，续驱动时重新累积），不在此拉闸。
            for i, t in enumerate(self.tasks):
                if t.get("waiting"):
                    waiting_hit = i
                    break
            n = _loop_stuck_max()
            if n > 0:
                for i, cnt in self._stuck.items():
                    if cnt >= n:
                        stuck_hit = (i, cnt)
                        break
            if waiting_hit is not None:
                # done 保持 False：暂停 ≠ 结束，循环仍可在等待结束后续驱动
                exit_reason = _EXIT_WAITING_USER
            elif (
                _strict_waiting_enabled()
                and _is_forced_stop_reason(_last_inner_exit)
            ):
                # 2026-12-13: 内层被强制终止（stall/预算/收尾兜底）→ 如实暴露真因，
                # 不伪装成 waiting_for_user，也不当 task_stuck 拉闸。done 保持 False
                # 可续接。这样摘要显示真实失败原因，而非"球在你这边"的假象。
                exit_reason = _last_inner_exit
            elif stuck_hit is not None:
                exit_reason = _EXIT_TASK_STUCK
                self.done = True
            elif self.iteration >= self.max_iterations:
                exit_reason = _EXIT_MAX_ITERATIONS
                self.done = True
            else:
                exit_reason = None
        self.exit_reason = exit_reason

        return {
            "tasks_done": tasks_done,
            "tasks_total": tasks_total,
            "conditions_satisfied": conditions_satisfied,
            "conditions_total": conditions_total,
            "all_done": all_done,
            "exit_reason": self.exit_reason,
            "current_stage": self.current_stage,
            "completed_stages": list(self.completed_stages),
            "total_stages": self._total_stages(),
            "stuck_task": (self.tasks[stuck_hit[0]]["desc"] if stuck_hit else None),
            "stuck_count": (stuck_hit[1] if stuck_hit else 0),
            "waiting": waiting_hit is not None,
            "waiting_task": (
                self.tasks[waiting_hit]["desc"] if waiting_hit is not None else None
            ),
            # 2026-11-30: 等待来源透传 — user_clarification / system_error，
            # driver 层据此决定"等待并 resume"还是"报告/重试"
            # (result 可能为空: 全 done 再驱动轮次循环体未执行 → 空 dict 兜底)
            "waiting_source": (result or {}).get("waiting_source"),
        }

    def persist(self) -> None:
        """写入 kind="outer_loop" 的 JSONL 账本条目。

        条目携带 loop_id / iteration / tasks / conditions / exit_reason，
        以及 _stuck（卡死计数）与 watch（事件触发型标记），供跨会话续接与
        审计。账本写入失败不影响主流程（append_entry 自身会静默吞异常）。
        """
        if self.loop_id is None:
            return
        meta: Dict[str, Any] = {
            "loop_id": self.loop_id,
            "iteration": self.iteration,
            "tasks": [dict(t) for t in self.tasks],
            "conditions": [dict(c) for c in self.conditions],
            # 2026-11-29 (D 组): 空 reason 存 "" 而非 null —— 读侧
            # str(meta.get("exit_reason", "")) 会把 null 变回 "None" 字符串
            "exit_reason": self.exit_reason or "",
            "done": bool(self.done),
            "max_iterations": self.max_iterations,
            # JSON 键必须是 str；还原时转回 int（见 loop_continuation._stuck_from_json）
            "_stuck": {str(k): int(v) for k, v in self._stuck.items()},
            # 2026-12-03 Phase2: 每任务规格进展 baseline 落账，续接后对比判"有进展"
            "_spec_progress_seen": {str(k): float(v) for k, v in self._spec_progress_seen.items()},
            "watch": bool(getattr(self, "watch", False)),
            # 2026-11-29: 过程约束随状态落账（跨会话续接后仍附注内层）
            "process_constraints": list(getattr(self, "process_constraints", [])),
            # 2026-11-29 (D 组第 5 坑): 最近一次重驱的用户回复正文随状态落账
            "latest_user_reply": str(getattr(self, "latest_user_reply", "") or ""),
            # 2026-12-03 (发现⑧): 数据引用门拒收/自复核放行事件随状态落账
            # （旧账本无此键, restore 用 .get 默认 [] 不破坏既有条目）
            "gate_events": list(getattr(self, "_gate_events", [])),
            # 阶段信息（新增）：current_stage / completed_stages / stage_results
            "current_stage": int(getattr(self, "current_stage", 1)),
            "completed_stages": list(getattr(self, "completed_stages", [])),
            "stage_results": dict(getattr(self, "stage_results", {})),
        }
        content = (
            f"外层循环状态: loop_id={self.loop_id}, iteration={self.iteration}, "
            f"tasks={len(self.tasks)}, conditions={len(self.conditions)}, "
            f"exit_reason={self.exit_reason}"
        )
        append_entry(
            self.user_id,
            self.session_id,
            role="system",
            content=content,
            task=self.loop_id,
            kind="outer_loop",
            meta=meta,
        )

    def restore_from_state(self, state: Dict[str, Any]) -> None:
        """从账本状态字典集中还原全部字段（含 _stuck / watch）。

        供跨会话续接与事件触发重建共用，杜绝"重建丢 _stuck"。state 来自
        loop_continuation.resume_loop() 或 load_loop_state()；_stuck 的键
        可能是 JSON 字符串，这里统一转回 int。缺失字段保持当前值（防御旧账本）。
        """
        if not isinstance(state, dict):
            return
        if state.get("loop_id") is not None:
            self.loop_id = str(state["loop_id"]) or None
        if state.get("session_id") is not None:
            self.session_id = str(state["session_id"])
        if state.get("iteration") is not None:
            self.iteration = int(state["iteration"] or 0)
        if state.get("max_iterations"):
            self.max_iterations = int(state["max_iterations"])
        if state.get("tasks") is not None:
            self.tasks = [dict(t) for t in (state["tasks"] or [])]
            # _original_desc 保存原始干净任务，run_iteration 优先用它。旧账本缺此键时
            # 以 desc 兜底。
            for _t in self.tasks:
                if "_original_desc" not in _t:
                    _t["_original_desc"] = _t.get("desc", "")
        if state.get("conditions") is not None:
            self.conditions = [dict(c) for c in (state["conditions"] or [])]
        if state.get("exit_reason") is not None:
            self.exit_reason = str(state["exit_reason"]) or None
        if state.get("done") is not None:
            self.done = bool(state["done"])
        # 卡死计数：键 str/int 都兼容
        stuck = state.get("_stuck", state.get("stuck"))
        if stuck is not None:
            self._stuck = {}
            for k, v in dict(stuck).items():
                try:
                    self._stuck[int(k)] = int(v)
                except (TypeError, ValueError):
                    continue
        if state.get("watch") is not None:
            self.watch = bool(state["watch"])
        # 2026-11-29: 过程约束（缺失保持当前值，防御旧账本）
        _pc = state.get("process_constraints")
        if _pc is not None:
            self.process_constraints = [str(x) for x in _pc]
        # 2026-11-29 (D 组第 5 坑): 最近回复正文（新账本恒带键——persist 写 ""
        # 即清；旧账本缺键 → 保持当前值，防御性）
        _lur = state.get("latest_user_reply")
        if _lur is not None:
            self.latest_user_reply = str(_lur or "")
        # 2026-12-03 (发现⑧): 数据引用门事件（旧账本无键 → 保持 [] 不炸）
        _gev = state.get("gate_events")
        if _gev is not None:
            self._gate_events = [dict(e) for e in (_gev or [])]
        # 2026-12-03 Phase2: 每任务规格进展 baseline（旧账本无键 → 保持 {} 不炸）
        _sps = state.get("_spec_progress_seen")
        if _sps is not None:
            self._spec_progress_seen = {}
            for k, v in dict(_sps).items():
                try:
                    self._spec_progress_seen[int(k)] = float(v)
                except (TypeError, ValueError):
                    continue
        # 阶段信息还原（新增；旧账本无此键则保持默认值，不破既有续接）
        _cs = state.get("current_stage")
        if _cs is not None:
            try:
                self.current_stage = int(_cs)
            except (TypeError, ValueError):
                pass
        _cst = state.get("completed_stages")
        if _cst is not None:
            self.completed_stages = [int(s) for s in (_cst or [])]
        _sr = state.get("stage_results")
        if _sr is not None:
            self.stage_results = {int(k): dict(v) for k, v in dict(_sr).items()}
        # 2026-11-29 存量补救：旧账本把过程许可句（「等我/需要您确认」类）登记成
        # 验收条件 → 证据门永不满 → 重驱必死结。restore 时对存量条件再过一遍
        # 同一门控切分：摘出句进 process_constraints（去重）并附注到首个未完成
        # 任务 desc，整句被摘的条件退役（空验收集合 = 只看任务完成）；
        # 真条件不动。门控 XIAOLEI_LOOP_PROCESS_PERMISSION=0 时切分器原样返回，
        # 存量循环保持旧行为（可回滚）。
        _new_conds = []
        for _c in self.conditions:
            _desc = str(_c.get("desc", ""))
            _kept, _dropped = _split_process_permission(_desc)
            if _dropped:
                for _d in _dropped:
                    if _d not in self.process_constraints:
                        self.process_constraints.append(_d)
                _note = "；".join(_dropped)
                _target = next((t for t in self.tasks if not t.get("done")), None)
                if _target is not None and _note not in _target["desc"]:
                    _target["desc"] = (
                        f"{_target['desc']}（过程约束，不计验收条件：{_note}）"
                    )
            if _kept:
                _c["desc"] = _kept
                _new_conds.append(_c)
        self.conditions = _new_conds
