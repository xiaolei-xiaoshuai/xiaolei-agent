"""
Compaction Checkpoint 分节机制 — 对标 OpenCode packages/core/src/session/compaction.ts

核心思想：
- 对话按任务边界切分为 Checkpoint 数组
- 每个 Checkpoint 存：summary + 关键工具流水 + 状态
- 压缩时只压历史段，当前活跃段硬保护（原文保留）
- 恢复时按段拼装：[旧段摘要...] + [当前段原文]
- 压缩后注入三条行为规范，绝不提"我压缩了上下文"
"""

import time
import hashlib
import logging
from dataclasses import dataclass, field
from typing import Any, Optional
from copy import deepcopy

logger = logging.getLogger(__name__)


@dataclass
class ToolCallRecord:
    """压缩检查点里保存的工具调用记录（只存产出型）"""
    name: str
    arguments: dict
    result_summary: str  # 简化的结果摘要，如 "✓ 写入 /path/file.py (1024 bytes)"
    success: bool
    timestamp: float


@dataclass
class FileSnapshot:
    """单次写/改前的文件快照（用于回滚/断点续跑）"""
    path: str                    # 文件路径（展开后的绝对路径）
    sha256: str                  # 改后内容的 sha256（内容完整性校验）
    size: int                    # 改后内容字节数
    mtime: float                 # 改后文件的 mtime（回滚时的时间参考）
    saved_at: float              # 快照记录时间
    patch_path: Optional[str] = None  # core.patches 落盘的 .patch 文件路径（可选）


@dataclass
class SessionState:
    """当前会话状态快照"""
    phase: str                    # "planning" | "coding" | "testing" | "debugging" | "complete"
    next_action: str              # 下一步计划做什么
    key_files: list[str] = field(default_factory=list)  # 关键文件路径
    key_variables: dict = field(default_factory=dict)   # 关键变量/坐标/结论
    # 2026-12-15 P0①: 从 list[str] 升级为 list[dict]（每项 {content, status, reason?}，
    # 兼容 ctx.active_todos 的 dict 形态）。add_todo/complete_todo 仍走字符串便捷接口
    # （内部包成 dict），现有 list[str] 形态的旧调用不破。
    active_todos: list[dict] = field(default_factory=list)  # 进行中/已完成的 todo（三段式）
    # 2026-12-15 P0②: 本段累积的文件快照（write_file/edit_file 成功后追加）
    file_snapshots: list[FileSnapshot] = field(default_factory=list)
    # 2026-12-15 P0②: 子进程/子代理引用（供 /resume 定位可续跑的子任务）
    process_refs: list[dict] = field(default_factory=list)
    # 2026-12-15 P0②: 环境配置快照（变量、工作目录、模型等，供回滚后复原现场）
    env_snapshot: dict = field(default_factory=dict)
    # 2026-12-15 P0②: 对话账本读取偏移（续跑时从该偏移继续重放）
    ledger_offset: int = 0


@dataclass
class CompactionCheckpoint:
    """单个压缩检查点：对应一个任务阶段/边界"""
    summary: str                          # LLM 生成的阶段总结（1-2 句）
    tool_calls: list[ToolCallRecord]      # 关键产出型工具流水
    state: SessionState                   # 该阶段结束时的状态
    timestamp: float                      # 创建时间
    token_estimate: int                   # 预估 token 数
    checkpoint_id: str = ""               # 唯一标识
    # 2026-12-15 P0②: 该阶段的文件快照（副本，便于直接从 checkpoint 读取而不必进 state）
    file_snapshots: list[FileSnapshot] = field(default_factory=list)
    # 2026-12-15 P0②: 子进程/子代理引用（供 /resume 定位可续跑的子任务）
    process_refs: list[dict] = field(default_factory=list)
    # 2026-12-15 P0②: 环境配置快照（变量、工作目录、模型等，供回滚后复原现场）
    env_snapshot: dict = field(default_factory=dict)
    # 2026-12-15 P0②: 对话账本读取偏移（续跑时从该偏移继续重放）
    ledger_offset: int = 0

    def __post_init__(self):
        if not self.checkpoint_id:
            self.checkpoint_id = f"cp_{int(self.timestamp * 1000)}"


@dataclass
class CompactionSegment:
    """压缩后的段：summary / full / active"""
    seg_type: str          # "summary" | "full" | "active"
    content: Any           # CompactionCheckpoint 或 str (summary)
    token_estimate: int = 0


@dataclass
class CompressedSession:
    """压缩后的会话：段列表"""
    segments: list[CompactionSegment]

    def render_for_prompt(self) -> str:
        """渲染为给 LLM 看的文本"""
        lines = []
        for seg in self.segments:
            if seg.seg_type == "summary":
                lines.append(f"- 摘要：{seg.content}")
            elif seg.seg_type == "full":
                cp: CompactionCheckpoint = seg.content
                lines.append(f"- 完整段：{cp.summary}")
                for tc in cp.tool_calls:
                    lines.append(f"  • {tc.result_summary}")
                lines.append(f"  状态：{cp.state.phase} → {cp.state.next_action}")
            elif seg.seg_type == "active":
                cp: CompactionCheckpoint = seg.content
                lines.append(f"[当前段原文]")
                lines.append(f"  阶段：{cp.summary}")
                for tc in cp.tool_calls:
                    lines.append(f"  • {tc.result_summary}")
                lines.append(f"  状态：{cp.state.phase} → {cp.state.next_action}")
                if cp.state.key_files:
                    lines.append(f"  关键文件：{', '.join(cp.state.key_files)}")
                # 2026-12-15 P0①: active 段 todos 走三段式渲染（✅已完成/⏳进行中/📋待执行），
                # 空段省略；兼容旧 list[str] 形态（render 内统一 normalize）。
                _todos_block = self._render_todos_block(cp.state.active_todos)
                if _todos_block:
                    lines.append(_todos_block)
        return "\n".join(lines)

    @staticmethod
    def _normalize_todo_items(todos) -> list[dict]:
        """统一 todo 形态为 [{content, status, reason?}]（兼容旧 list[str] 与 dict 混入）。"""
        norm: list[dict] = []
        for t in (todos or []):
            if isinstance(t, dict):
                item = {
                    "content": str(t.get("content") or "").strip(),
                    "status": str(t.get("status") or "pending").strip() or "pending",
                }
                _reason = str(t.get("reason") or "").strip()
                if _reason:
                    item["reason"] = _reason
                norm.append(item)
            elif isinstance(t, (list, tuple)) and len(t) >= 2:
                norm.append({
                    "content": str(t[0] or "").strip(),
                    "status": str(t[1] or "pending").strip() or "pending",
                })
            else:
                # 旧 list[str] 形态：裸串 = pending
                norm.append({"content": str(t or "").strip(), "status": "pending"})
        return [n for n in norm if n["content"]]

    def _render_todos_block(self, todos) -> str:
        """三段式渲染 todo（✅ completed / ⏳ in_progress / 📋 pending），空段省略。

        旧 list[str] 形态统一按 pending 归入 📋 段。完成口径：completed/done 算完成。
        """
        from core.multi_agent_v2.tools.todo_store import todo_is_done
        norm = self._normalize_todo_items(todos)
        completed, in_prog, pending = [], [], []
        for item in norm:
            st = str(item.get("status") or "pending").strip().lower()
            if todo_is_done(st):
                completed.append(item)
            elif st in ("in_progress", "running"):
                in_prog.append(item)
            else:
                pending.append(item)
        if not (completed or in_prog or pending):
            return ""
        _def_line = lambda glyph, items: "\n".join(
            f"  {glyph} {it['content']}（{it['reason']}）" if it.get("reason")
            else f"  {glyph} {it['content']}"
            for it in items
        )
        lines = []
        if completed:
            lines.append("  Todos:  ✅ 已完成")
            lines.append(_def_line("    -", completed))
        if in_prog:
            lines.append("  Todos:  ⏳ 进行中")
            lines.append(_def_line("    -", in_prog))
        if pending:
            lines.append("  Todos:  📋 待执行")
            lines.append(_def_line("    -", pending))
        return "\n".join(lines)


class CompactionManager:
    """
    分节压缩管理器

    对标 OpenCode compaction.ts：
    - checkpoints: 历史检查点数组（已完成的阶段）
    - current_segment: 当前活跃段（不压缩，原文保留）
    - max_tokens: 压缩触发阈值
    """

    # 产出型工具：只记录这类工具到 checkpoint
    PRODUCTIVE_TOOLS = frozenset({
        "write_file", "edit_file", "execute_shell", "execute_python",
        "fetch_url", "read_file", "web_search", "websearch", "webfetch",
        "git", "task", "orchestrate", "followup_task"
    })

    # 阶段关键词映射
    PHASE_KEYWORDS = {
        "planning": ["计划", "规划", "设计", "架构", "方案", "plan", "design"],
        "coding": ["写", "创建", "实现", "编码", "开发", "write", "create", "implement", "code"],
        "testing": ["测试", "验证", "跑", "检查", "test", "verify", "run"],
        "debugging": ["修", "调试", "排查", "修复", "fix", "debug", "troubleshoot"],
        "complete": ["完成", "交付", "结束", "done", "complete", "deliver"],
    }

    def __init__(
        self,
        max_tokens: int = 50000,
        force_checkpoint_every_n_turns: int = 10,
        llm_summarizer: Optional[Any] = None,
    ):
        self.checkpoints: list[CompactionCheckpoint] = []
        self.current_segment: Optional[CompactionCheckpoint] = None
        self.max_tokens = max_tokens
        self.force_checkpoint_every_n_turns = force_checkpoint_every_n_turns
        self.llm_summarizer = llm_summarizer

        # 统计
        self._turns_since_last_checkpoint = 0
        self._total_checkpoints_created = 0

        # 当前段累积的工具调用（用于生成 checkpoint）
        self._pending_tool_calls: list[ToolCallRecord] = []
        self._pending_state = SessionState(
            phase="planning",
            next_action="等待任务开始"
        )

    # ------------------------------------------------------------------
    # 检查点创建
    # ------------------------------------------------------------------

    def maybe_create_checkpoint(
        self,
        trigger: str,
        task_description: str = "",
        user_message: str = "",
    ) -> Optional[CompactionCheckpoint]:
        """
        尝试创建检查点

        触发条件：
        1. 用户新输入 (user_message 非空)
        2. 阶段完成 (trigger="phase_complete")
        3. 需求变更 (trigger="requirement_change")
        4. 轮次阈值 (trigger="turn_threshold")
        5. 显式调用 (trigger="manual")

        返回创建的 checkpoint，未创建返回 None
        """
        # 如果当前段为空（还没积累工具调用），不创建
        if not self._pending_tool_calls and self._pending_state.next_action == "等待任务开始":
            return None

        # 生成 summary
        summary = self._generate_summary(
            trigger=trigger,
            task_description=task_description,
            user_message=user_message,
        )

        # 估算 token
        token_est = self._estimate_tokens(summary) + sum(
            self._estimate_tokens(tc.result_summary) for tc in self._pending_tool_calls
        )

        # 创建 checkpoint
        checkpoint = CompactionCheckpoint(
            summary=summary,
            tool_calls=deepcopy(self._pending_tool_calls),
            state=deepcopy(self._pending_state),
            timestamp=time.time(),
            token_estimate=token_est,
            file_snapshots=deepcopy(self._pending_state.file_snapshots),
            process_refs=deepcopy(self._pending_state.process_refs),
            env_snapshot=deepcopy(self._pending_state.env_snapshot),
            ledger_offset=self._pending_state.ledger_offset,
        )

        # 加入历史数组
        self.checkpoints.append(checkpoint)
        self._total_checkpoints_created += 1

        # 重置当前段
        self._pending_tool_calls = []
        self._pending_state = SessionState(
            phase=self._infer_phase_from_trigger(trigger),
            next_action="等待下一步"
        )
        self._turns_since_last_checkpoint = 0

        logger.info(f"Compaction: 创建检查点 #{self._total_checkpoints_created} [{trigger}] {summary[:60]}")

        return checkpoint

    def _generate_summary(
        self,
        trigger: str,
        task_description: str,
        user_message: str,
    ) -> str:
        """生成阶段总结（优先用 LLM，回退模板）"""
        if self.llm_summarizer:
            try:
                return self.llm_summarizer(
                    trigger=trigger,
                    task_description=task_description,
                    user_message=user_message,
                    tool_calls=self._pending_tool_calls,
                    state=self._pending_state,
                )
            except Exception as e:
                logger.warning(f"LLM summary 失败: {e}，回退模板")

        # 模板回退
        return self._template_summary(trigger, task_description, user_message)

    def _template_summary(
        self,
        trigger: str,
        task_description: str,
        user_message: str,
    ) -> str:
        """模板式总结"""
        parts = []

        if trigger == "user_input" and user_message:
            parts.append(f"用户追加：{user_message[:80]}")
        elif trigger == "phase_complete":
            parts.append(f"阶段完成：{self._pending_state.phase}")
        elif trigger == "requirement_change":
            parts.append(f"需求变更")
        elif trigger == "turn_threshold":
            parts.append(f"轮次阈值触发")
        else:
            parts.append(f"检查点：{trigger}")

        # 工具统计
        if self._pending_tool_calls:
            tool_names = list(dict.fromkeys(tc.name for tc in self._pending_tool_calls))
            success = sum(1 for tc in self._pending_tool_calls if tc.success)
            parts.append(f"工具 {len(self._pending_tool_calls)} 次 ({', '.join(tool_names[:4])}) ✅{success}")

        # 关键文件
        if self._pending_state.key_files:
            parts.append(f"文件：{', '.join(self._pending_state.key_files[:3])}")

        return "；".join(parts)

    def _infer_phase_from_trigger(self, trigger: str) -> str:
        """从触发类型推断下一阶段"""
        if trigger in ("user_input", "requirement_change"):
            return "planning"
        elif trigger == "phase_complete":
            return "coding"
        return "coding"

    # ------------------------------------------------------------------
    # 记录工具调用（供当前段积累）
    # ------------------------------------------------------------------

    def record_tool_call(
        self,
        name: str,
        arguments: dict,
        result: Any,
        success: bool,
    ) -> None:
        """记录工具调用到当前段（只记录产出型工具）"""
        if name not in self.PRODUCTIVE_TOOLS:
            return

        # 生成结果摘要
        result_summary = self._make_result_summary(name, arguments, result, success)

        tc = ToolCallRecord(
            name=name,
            arguments=arguments,
            result_summary=result_summary,
            success=success,
            timestamp=time.time(),
        )
        self._pending_tool_calls.append(tc)

        # 更新状态
        self._update_state_from_tool(name, arguments, result, success)

        self._turns_since_last_checkpoint += 1

        # 轮次阈值触发
        if self._turns_since_last_checkpoint >= self.force_checkpoint_every_n_turns:
            self.maybe_create_checkpoint("turn_threshold")

    def record_file_snapshot(
        self,
        path: str,
        old_content: str,
        new_content: str,
        patch_path: Optional[str] = None,
    ) -> None:
        """记录一次文件写/改的快照到当前段（旁路，异常吞掉，绝不阻断写入）。

        快照包含改后内容的 sha256/大小/mtime，以及 core.patches 落盘的 .patch 路径，
        供后续回滚或断点续跑时精确还原文件状态。
        """
        try:
            from pathlib import Path
            p = Path(path)
            sha = hashlib.sha256(new_content.encode("utf-8")).hexdigest()
            size = len(new_content.encode("utf-8"))
            mtime = p.stat().st_mtime if p.exists() else time.time()
            snap = FileSnapshot(
                path=str(path),
                sha256=sha,
                size=size,
                mtime=mtime,
                saved_at=time.time(),
                patch_path=patch_path,
            )
            self._pending_state.file_snapshots.append(snap)
        except Exception as e:  # noqa: BLE001 — 旁路，永不外抛
            logger.debug(f"record_file_snapshot 旁路失败: {e}")

    def _make_result_summary(self, name: str, arguments: dict, result: Any, success: bool) -> str:
        """生成工具结果摘要"""
        status = "✓" if success else "✗"

        if name in ("write_file", "edit_file"):
            path = arguments.get("path", "")
            if isinstance(result, dict):
                bytes_written = result.get("bytes_written", 0)
                return f"{status} {name} {path} ({bytes_written} bytes)"
            return f"{status} {name} {path}"

        elif name in ("execute_shell", "execute_python"):
            cmd = arguments.get("command", "") or arguments.get("code", "")
            return f"{status} {name}: {cmd[:60]}"

        elif name in ("fetch_url", "read_file", "web_search", "websearch", "webfetch"):
            target = arguments.get("url", "") or arguments.get("path", "") or arguments.get("query", "")
            return f"{status} {name}: {target[:60]}"

        elif name in ("task", "orchestrate", "followup_task"):
            desc = arguments.get("description", "") or arguments.get("task", "")
            return f"{status} {name}: {desc[:60]}"

        elif name == "git":
            subcmd = arguments.get("subcommand", "")
            return f"{status} git {subcmd}"

        return f"{status} {name}"

    def _update_state_from_tool(self, name: str, arguments: dict, result: Any, success: bool) -> None:
        """从工具调用更新状态"""
        if not success:
            self._pending_state.phase = "debugging"
            self._pending_state.next_action = f"修复 {name} 失败"
            return

        # 文件操作 → 记录关键文件
        if name in ("write_file", "edit_file"):
            path = arguments.get("path", "")
            if path and path not in self._pending_state.key_files:
                self._pending_state.key_files.append(path)

        # 阶段推断：只有写类工具能把 debugging/planning 推到 coding
        # execute_shell/execute_python 是验证/调试动作，不应改变 phase
        if name in ("write_file", "edit_file"):
            if self._pending_state.phase in ("planning", "debugging"):
                self._pending_state.phase = "coding"
                self._pending_state.next_action = "继续实现"

        elif name in ("task", "orchestrate", "followup_task"):
            self._pending_state.phase = "coding"
            self._pending_state.next_action = "子任务执行中"

        elif name in ("web_search", "fetch_url", "read_file"):
            if self._pending_state.phase == "planning":
                self._pending_state.phase = "coding"
                self._pending_state.next_action = "基于调研继续实现"

    # ------------------------------------------------------------------
    # 状态手动更新
    # ------------------------------------------------------------------

    def update_state(self, **kwargs) -> None:
        """手动更新当前段状态"""
        for key, value in kwargs.items():
            if hasattr(self._pending_state, key):
                setattr(self._pending_state, key, value)

    def set_next_action(self, action: str) -> None:
        self._pending_state.next_action = action

    def set_phase(self, phase: str) -> None:
        self._pending_state.phase = phase

    def add_key_file(self, path: str) -> None:
        if path not in self._pending_state.key_files:
            self._pending_state.key_files.append(path)

    def add_todo(self, todo: str) -> None:
        if todo not in self._pending_state.active_todos:
            self._pending_state.active_todos.append(todo)

    def complete_todo(self, todo: str) -> None:
        if todo in self._pending_state.active_todos:
            self._pending_state.active_todos.remove(todo)

    def sync_todos(self, todos: list[dict]) -> None:
        """把外部传入的 todos（如 ctx.active_todos）同步到当前段状态。

        归一化走 todo_store.normalize_todos，兼容 dict/tuple/str 混合形态。
        旁路：异常吞掉，绝不阻断 write_todos 主流程。
        """
        from core.multi_agent_v2.tools.todo_store import normalize_todos
        try:
            norm = normalize_todos(todos)
            self._pending_state.active_todos = norm
        except Exception as e:  # noqa: BLE001 — 旁路，永不外抛
            logger.debug(f"sync_todos 旁路失败: {e}")

    # ------------------------------------------------------------------
    # 压缩核心：只压历史段，当前段硬保护
    # ------------------------------------------------------------------

    def compact(self) -> CompressedSession:
        """
        压缩会话：历史段按 token 预算从旧到新压缩，当前段原文保留

        对标 OpenCode: checkpoints.slice(0, -1) 只压历史，最后一个是当前段
        """
        compressed_segments = []
        tokens_used = 0

        # 历史检查点：从旧到新
        for cp in self.checkpoints[:-1]:  # 关键：不含当前段（当前段在 current_segment 或 checkpoints[-1]）
            tokens_used += cp.token_estimate
            if tokens_used > self.max_tokens:
                # 超预算：只存 summary
                compressed_segments.append(CompactionSegment(
                    seg_type="summary",
                    content=cp.summary,
                    token_estimate=self._estimate_tokens(cp.summary),
                ))
            else:
                # 预算内：全存
                compressed_segments.append(CompactionSegment(
                    seg_type="full",
                    content=cp,
                    token_estimate=cp.token_estimate,
                ))

        # 当前活跃段：原文保留（type="active"）
        current = self.current_segment or (self.checkpoints[-1] if self.checkpoints else None)
        if current:
            compressed_segments.append(CompactionSegment(
                seg_type="active",
                content=current,
                token_estimate=current.token_estimate,
            ))
        elif self._pending_tool_calls or self._pending_state.next_action != "等待任务开始":
            # 当前段还没存成 checkpoint，直接用 pending 数据构建
            active_cp = CompactionCheckpoint(
                summary=self._template_summary("active", "", ""),
                tool_calls=deepcopy(self._pending_tool_calls),
                state=deepcopy(self._pending_state),
                timestamp=time.time(),
                token_estimate=self._estimate_pending_tokens(),
                file_snapshots=deepcopy(self._pending_state.file_snapshots),
                process_refs=deepcopy(self._pending_state.process_refs),
                env_snapshot=deepcopy(self._pending_state.env_snapshot),
                ledger_offset=self._pending_state.ledger_offset,
            )
            compressed_segments.append(CompactionSegment(
                seg_type="active",
                content=active_cp,
                token_estimate=active_cp.token_estimate,
            ))

        return CompressedSession(segments=compressed_segments)

    def _estimate_pending_tokens(self) -> int:
        total = 0
        for tc in self._pending_tool_calls:
            total += self._estimate_tokens(tc.result_summary)
        total += self._estimate_tokens(self._pending_state.next_action)
        return total

    def _estimate_tokens(self, text: str) -> int:
        if not text:
            return 0
        return int(len(text) / 3.5)

    # ------------------------------------------------------------------
    # 同步 checkpoint 到 current_segment（供 compact 使用）
    # ------------------------------------------------------------------

    def finalize_current_segment(self) -> None:
        """将当前积累的 pending 数据固化为 current_segment"""
        if not self._pending_tool_calls and self._pending_state.next_action == "等待任务开始":
            return

        summary = self._template_summary("active", "", "")
        token_est = self._estimate_pending_tokens()

        self.current_segment = CompactionCheckpoint(
            summary=summary,
            tool_calls=deepcopy(self._pending_tool_calls),
            state=deepcopy(self._pending_state),
            timestamp=time.time(),
            token_estimate=token_est,
            file_snapshots=deepcopy(self._pending_state.file_snapshots),
            process_refs=deepcopy(self._pending_state.process_refs),
            env_snapshot=deepcopy(self._pending_state.env_snapshot),
            ledger_offset=self._pending_state.ledger_offset,
        )
        self._turns_since_last_checkpoint = 0

    # ------------------------------------------------------------------
    # 三条行为规范（压缩后注入）
    # ------------------------------------------------------------------

    COMPACTION_RULES = """【上下文压缩后行为规范】
1. 不从头重做：已完成的工作（摘要里的）不用重复，直接基于当前状态继续
2. 重查重读素材是正常行为：需要再看一遍文件/日志是正常的，不是"无进展"
3. 无需向用户提及上下文被压缩过：对用户透明，正常对话即可"""

    def get_compaction_rules(self) -> str:
        return self.COMPACTION_RULES

    # ------------------------------------------------------------------
    # 统计/调试
    # ------------------------------------------------------------------

    def get_stats(self) -> dict:
        return {
            "total_checkpoints": len(self.checkpoints),
            "total_created": self._total_checkpoints_created,
            "current_segment_tokens": self.current_segment.token_estimate if self.current_segment else 0,
            "pending_tool_calls": len(self._pending_tool_calls),
            "pending_state": {
                "phase": self._pending_state.phase,
                "next_action": self._pending_state.next_action,
                "key_files": len(self._pending_state.key_files),
                "active_todos": len(self._pending_state.active_todos),
                "file_snapshots": len(self._pending_state.file_snapshots),
            },
            "max_tokens": self.max_tokens,
        }


# 全局单例
_compaction_manager: CompactionManager | None = None


def get_compaction_manager(
    max_tokens: int = 50000,
    force_checkpoint_every_n_turns: int = 10,
    llm_summarizer: Optional[Any] = None,
) -> CompactionManager:
    global _compaction_manager
    if _compaction_manager is None:
        _compaction_manager = CompactionManager(
            max_tokens=max_tokens,
            force_checkpoint_every_n_turns=force_checkpoint_every_n_turns,
            llm_summarizer=llm_summarizer,
        )
    return _compaction_manager


def reset_compaction_manager() -> None:
    global _compaction_manager
    _compaction_manager = None