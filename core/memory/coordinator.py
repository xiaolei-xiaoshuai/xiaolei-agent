"""MemoryCoordinator — 统一协调三层记忆存储

职责：
  1. 单入口：MemoryMiddleware 只调 coordinator，不直接调三层
  2. 交叉引用：STM←→Session←→Vector 互相感知
  3. 去重：同一数据不写多次
"""

import logging
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_TRIVIAL_TOOLS = {"read_file", "write_todos", "search_files", "grep", "execute_shell"}

# V1-F1: STM 注入参数 — token 预算制, 替代旧的"最后 5 条 + 200 字"硬截断
_STM_INJECT_BUDGET = 1500   # short_term 段每轮注入的 token 预算 (STM 层按预算倒序保留)
_STM_LINE_MAX = 500        # user/assistant 单行字符上限 (工具行已压缩为单行, 不受此限)


class MemoryCoordinator:
    """协调 STM + Session + Vector 三层记忆"""

    def __init__(self):
        self._stm = None
        self._session_mgr = None
        self._session_idx = None
        self._cache_profile = ""
        self._cache_vector = ""
        self._cache_meta = ""
        self._cache_session_block = ""
        # 阶段 2: agent 笔记本缓存(scope=agent, 会话内不变)
        self._cache_agent_notes = ""
        # 项目级长期记忆缓存（文件态，按 mtime 失效）
        self._cache_project = ""
        self._project_mtime = -1.0

    # ── 工具执行记录（每轮 on_tool_end）──

    async def record_tool(self, tool_name: str, success: bool,
                          result_raw: Any, round_idx: int,
                          is_subagent: bool = False,
                          user_id: str = "") -> Optional[str]:
        """记录一次工具执行到三层记忆，返回 artifact 路径（如有）"""
        artifact_path = None

        # 修复(B3): user_id 由调用方传入（与读路径同门），不再写死
        uid = user_id or "default_user"

        # 修复(N1-写侧): 子代理的工具流水不进 STM —— 此前全写进死门
        # cli_user 堆了 192 条垃圾；即便现在 role=tool 不参与注入，
        # 也没必要为短平快的子代理任务膨胀存储和触发压缩链
        if is_subagent:
            return None

        # 1. 始终 → STM 摘要
        stm_summary = self._stm_summary(tool_name, success, result_raw)
        if stm_summary:
            stm = self._get_stm()
            if stm:
                try:
                    # 修复(B4): 工具流水 role=tool（不是 assistant）——
                    # "工具执行: ..." 不是 assistant 说的话，标错 role 会让
                    # 读路径无法区分对话与流水
                    await stm.add_async(uid, "tool", stm_summary)
                except Exception as e:
                    logger.debug(f"STM add failed: {e}")

        # 2. 非琐碎工具 + 非子代理 → Session artifact
        if success and not is_subagent and tool_name not in _TRIVIAL_TOOLS:
            from core.multi_agent_v2.tools.tool_result import from_handler
            text = from_handler(result_raw)
            if len(text) > 200:
                session = self._get_session()
                if session:
                    try:
                        artifact_path = session.record_artifact(
                            f"tool_{tool_name}_round_{round_idx}",
                            f"## {tool_name} Result\n\n{text[:3000]}",
                        )
                    except Exception as e:
                        logger.debug(f"Session artifact failed: {e}")

        # 3. 阶段 2 方案 B: 工具失败 → 结构化沉淀 pitfall 进 AGENT 本
        #    不靠 LLM 猜(真实 CLI 里 LLM 经常脑补不真调工具), 代码直接记
        #    "哪类工具 + 什么错误", 下次同类任务注入时可避坑
        if not success and not is_subagent:
            try:
                self._record_tool_failure_to_notes(uid, tool_name, result_raw)
            except Exception as e:
                logger.debug(f"Agent notes pitfall record failed: {e}")

        return artifact_path

    def _record_tool_failure_to_notes(self, uid: str, tool_name: str,
                                      result_raw: Any) -> None:
        """工具失败时, 把'哪类工具 + 错误摘要'结构化记进 agent_notes(pitfall)。

        只记高信号错误(非琐碎工具 + 有实质错误信息), 避免普通 read_file
        读空文件之类淹没笔记本。
        """
        # 琐碎工具大多不值得沉淀, 但 read_file 的"文件不存在"是最常见的
        # 路径 pitfall(下次同类任务该先确认), 单独放行
        if tool_name in _TRIVIAL_TOOLS:
            if tool_name != "read_file":
                return
        # 提取错误信息
        error = ""
        if isinstance(result_raw, dict):
            error = str(result_raw.get("error", "") or result_raw.get("stderr", "") or "")
        elif hasattr(result_raw, "get"):
            error = str(result_raw.get("error", "") or "")
        else:
            error = str(result_raw)
        if not error or len(error.strip()) < 8:
            return  # 无实质错误信息, 不记
        from core.memory.agent_notes import get_agent_notes
        pitfall = f"{tool_name} 失败: {error.strip()[:120]}"
        notes = get_agent_notes(uid)
        if notes.add(pitfall, category="pitfall"):
            logger.info("Agent 笔记(pitfall): %s", pitfall[:60])

    # ── 会话结束（on_finish）──

    async def finalize(self, user_id: str, task: str,
                       final_answer: str, is_subagent: bool = False,
                       session_id: str = "",
                       exit_reason: str = "",
                       interrupted: bool = False,
                       pending_tool_calls: int = 0):
        """结束会话，统一写入三层记忆"""
        if not final_answer:
            return

        if not is_subagent:
            # 1. STM process_turn（写对话+提取事实+写向量+更新画像）
            try:
                from core.memory.memory_middleware import get_memory_middleware
                v1_mw = get_memory_middleware()
                await v1_mw.process_turn(user_id, task, final_answer,
                                         session_id=session_id)
                logger.info("STM process_turn 完成")
            except Exception as e:
                logger.debug(f"STM process_turn failed: {e}")

            # 1a. 阶段 5: 任务延续账本 — 结构优先 + 正则兜底判"在途"
            #      治"明明知道上轮任务却又反问用户"的跨会话断线: 下轮会话开头注入时,
            #      账本直接告诉 LLM"上轮在分析 X 并要写报告", 不依赖压缩摘要
            try:
                self._record_task_continuation(
                    user_id, task, final_answer,
                    exit_reason=exit_reason,
                    interrupted=interrupted,
                    pending_tool_calls=pending_tool_calls,
                )
            except Exception as e:
                logger.debug(f"Task continuity record failed: {e}")

            # 1b. 阶段 2: agent 笔记本跨会话收敛(删最旧到每类 1 条)
            try:
                from core.memory.agent_notes import get_agent_notes
                notes = get_agent_notes(user_id)
                removed = notes.consolidate()
                if removed:
                    logger.info("Agent 笔记收敛: 删除 %d 条最旧", removed)
            except Exception as e:
                logger.debug(f"Agent notes consolidate failed: {e}")

        # 2. Session 结束
        session = self._get_session()
        if session and session.current_session_id:
            try:
                if not is_subagent:
                    session.record_artifact("final_answer",
                                            f"# Final Answer\n\n{final_answer}")
                    # P0 (2026-10-18 体检): 完整会话档案 — 用户原话+工具流水+最终回答
                    # +涉及文件+退出原因 一份 complete.md, 治"翻旧账拼不全"。
                    # 确定性零 LLM, 账本缺条目时退化不脑补; 任何异常吞掉不阻塞收尾。
                    try:
                        from core.memory.complete_session import (
                            record_complete_session as _record_complete)
                        _cp = _record_complete(
                            user_id, session.current_session_id,
                            task, final_answer,
                            exit_reason=exit_reason,
                            interrupted=interrupted,
                        )
                        if _cp:
                            logger.info(f"Complete session artifact: {_cp}")
                    except Exception as _ce:
                        logger.debug(f"Complete session record failed: {_ce}")
                    # 修复(P0): 结构化会话摘要 (LLM 精炼 + 确定性兜底), 替代
                    # final_answer[:500] "原文复读机" — 见 conversation_summary。
                    # 任何异常都降级回旧行为, 绝不阻塞会话收尾。
                    try:
                        from core.memory.conversation_summary import (
                            build_conversation_summary as _build_summary)
                        summary = await _build_summary(
                            user_id, session.current_session_id,
                            task, final_answer,
                            exit_reason=exit_reason,
                            interrupted=interrupted,
                            pending_tool_calls=pending_tool_calls,
                        )
                    except Exception as _se:
                        logger.debug(f"Structured summary failed, fallback: {_se}")
                        summary = final_answer[:500]
                else:
                    summary = final_answer[:500]
                session.finalize_session(summary)
                logger.info("Session finalized")
            except Exception as e:
                logger.debug(f"Session finalize failed: {e}")

            # 3. 向量索引（仅主代理）
            if not is_subagent:
                idx = self._get_session_idx()
                if idx:
                    try:
                        idx.add_session(session.current_session_id, summary, task)
                        logger.info("Session indexed to vector DB")
                    except Exception as e:
                        logger.debug(f"Vector index failed: {e}")

            # 4. MEMORY.md 认知画像 (P0②, 仅主代理, 尽力而为不阻塞收尾)
            #    会话收尾时把 user_profile 高信号条目 LLM 精炼进 MEMORY.md;
            #    LLM 不可用则重写确定性策展版 (幂等, 便宜)。
            if not is_subagent:
                try:
                    from core.memory import memory_distill
                    _narr = await memory_distill.distill_memory_narrative(user_id)
                    memory_distill.refresh_memory_md(user_id, narrative=_narr)
                    if _narr:
                        logger.info("MEMORY.md 认知画像已 LLM 提炼")
                except Exception as e:
                    logger.debug(f"MEMORY.md distill failed: {e}")

    # ── 内部辅助 ──

    def _record_task_continuation(self, user_id: str, task: str,
                                  final_answer: str,
                                  exit_reason: str = "",
                                  interrupted: bool = False,
                                  pending_tool_calls: int = 0) -> None:
        """阶段 5: 任务停在中间态(未完成)时, 把"上轮任务"写进 user_profile。

        治"明明知道上轮任务却又反问用户"的跨会话断线: 下轮会话开头注入时,
        账本直接告诉 LLM"上轮在分析 X 并要写报告", 不依赖压缩摘要。
        正常完成的轮次不写(避免堆账本)。

        判"在途"采用结构优先 + 正则兜底(对标 Hermes H9):
          1. 结构信号: exit_reason=interrupted/aborted, 或 pending_tool_calls>0
             (工具调用悬空 = 任务在途, 确定性, 不靠词)
          2. 正则兜底: 末条是纯 assistant 文本(无结构信号)时, 用词表判
             "我这就/委托子代理/请允许执行"类在途表述
        """
        import re as _re
        _ta = (final_answer or "").strip()

        # ── 结构信号: 优先 ──
        _structural_inflight = (
            interrupted
            or str(exit_reason).lower() in ("interrupted", "aborted", "canceled", "cancelled", "user_cancel")
            or pending_tool_calls > 0
        )
        if _structural_inflight:
            is_pending = True
        else:
            # ── 正则兜底: 结构判不了时(末条是纯 assistant 文本)才用词表 ──
            _pending_signals = _re.compile(
                r"(?i)请允许|需要.*确认|需要你|如需.*请|尚未|还没.*生成|等待.*执行"
                r"|^.*请.*执行.*$|没有执行|未执行"
                r"|[，,;；]?\s*我(将|就|先|这就|直接|来)"
                r"|^(让我|我先|我来)"
                r"|派.{0,4}(子代理|agent)"
                r"|委托.{0,4}(子代理|agent)"
                r"|交给.{0,4}(子代理|agent)"
                r"|let me (start|begin|first|proceed)"
                r"|i'?ll (start|begin|read|write|generate|execute)"
            )
            is_pending = bool(_pending_signals.search(_ta)) and not _re.search(
                r"(?i)已生成|已完成|✅", _ta)

        if not (is_pending and task and task.strip()):
            return  # 正常完成 / 空任务, 不堆账本

        # 任务描述截断到 80 字(防长 dump 进账本)
        task_short = task.strip()[:80]
        fact_text = f"上轮任务: {task_short} (未完成, 待续)"
        from core.memory.user_profile import get_user_profile
        profile = get_user_profile(user_id)
        # 幂等去重: 同类任务不重复堆
        if profile.add_fact(fact_text, category="task_continuity"):
            logger.info("任务延续账本: %s", fact_text[:50])
        # 治无界堆积 (2026-10-07): 只留最新 1 条 — "上轮任务"语义即最近一条,
        # 更老的待续任务早已过期, 常驻注入纯占 token (单用户曾堆 20 条 ≈700 字)
        profile.prune_category("task_continuity", keep=1)

    def _stm_summary(self, tool_name: str, success: bool, result_raw: Any) -> str:
        prefix = f"[工具执行: {tool_name}] "
        if success:
            text = str(result_raw)
            # ponytail: 从 result 中提取可读文本
            if isinstance(text, str) and len(text) > 300:
                text = text[:300]
            return prefix + text
        error = getattr(result_raw, 'get', lambda k, d='': d)('error', '')
        return prefix + f"失败: {str(error)[:200]}"

    def _get_stm(self):
        if self._stm is None:
            try:
                from core.memory.short_term_memory import get_memory_manager
                self._stm = get_memory_manager()
            except Exception:
                pass
        return self._stm

    def _get_session(self):
        if self._session_mgr is None:
            try:
                from core.memory.session_manager import get_session_manager
                self._session_mgr = get_session_manager()
            except Exception:
                pass
        return self._session_mgr

    def _get_session_idx(self):
        if self._session_idx is None:
            try:
                from core.memory.session_vector_index import get_session_index
                self._session_idx = get_session_index()
            except Exception:
                pass
        return self._session_idx

    # ── 统一读路径 ──

    async def get_context_for_llm(self, user_id: str, user_input: str,
                                  session_id: str = "") -> str:
        """从三层记忆读取上下文（STM 每轮新鲜，其余缓存）

        修复(B1): session_id 透传给 STM —— 注入只取当前会话的 raw 条目，
        跨会话旧条目（如上个会话的烂尾任务）不再原样端给 LLM。
        """
        sections = []

        # 1. 短期记忆（每轮新鲜——工具结果在追加）
        # V1-F1/F2: token 预算替代旧"最后 5 条 + 200 字"硬截断 (截断式遗忘→可查询式遗忘);
        # include_tool=True → 工具流水以压缩单行注入, LLM 可见自己调过什么工具
        try:
            from core.memory.short_term_memory import get_memory_manager
            _stm = get_memory_manager()
            short_term = _stm.get_context(user_id, max_tokens=_STM_INJECT_BUDGET,
                                          session_id=session_id, include_tool=True)
            if short_term:
                lines = ["<memory type=short_term>"]
                for msg in short_term:
                    role = msg.get("role", "?")
                    content = msg.get("content", "")
                    if role in ("user", "assistant"):
                        content = content[:_STM_LINE_MAX]
                    lines.append(f"  [{role}] {content}")
                lines.append("</memory>")
                sections.append("\n".join(lines))
        except Exception:
            pass

        # 2-5：会话内不变的，读一次缓存
        # V1-F3: profile mtime 失效 — 文件中途被改 (用户改偏好) 就清缓存重渲染,
        # 单 stat 开销可忽略; 没变则缓存继续命中
        try:
            from core.memory.user_profile import get_user_profile
            if get_user_profile(user_id).reload_if_changed():
                self._cache_profile = ""
        except Exception:
            pass
        if not self._cache_profile:
            try:
                from core.memory.user_profile import get_user_profile
                profile = get_user_profile(user_id)
                block = profile.to_system_prompt_block()
                if block:
                    self._cache_profile = f"<memory type=profile>\n{block}\n</memory>"
            except Exception:
                pass
        if self._cache_profile:
            sections.append(self._cache_profile)

        # 阶段 2: agent 笔记本（AGENT 本: experience/insight/pitfall, 会话内不变）
        # V1-F3: agent notes 同为文件态 — mtime 变了清缓存重渲染
        try:
            from core.memory.agent_notes import get_agent_notes
            if get_agent_notes(user_id).reload_if_changed():
                self._cache_agent_notes = ""
        except Exception:
            pass
        if not self._cache_agent_notes:
            try:
                from core.memory.agent_notes import get_agent_notes
                notes = get_agent_notes(user_id)
                block = notes.to_system_prompt_block()
                if block:
                    self._cache_agent_notes = f"<memory type=agent_notes>\n{block}\n</memory>"
            except Exception:
                pass
        if self._cache_agent_notes:
            sections.append(self._cache_agent_notes)

        if not self._cache_vector:
            try:
                from core.memory.vector_memory import VectorMemoryStore
                from core.memory.user_profile import get_user_profile
                from core.memory.agent_notes import get_agent_notes
                vm = VectorMemoryStore()
                if vm.wait_for_collection(timeout=3.0):
                    memories = vm.search_memories(query=user_input, user_id=user_id, top_k=5)
                    # 阶段 4 单源账本: 向量检索回查账本 — 孤儿(账本已删)跳过, 治幽灵
                    up = get_user_profile(user_id)
                    an = get_agent_notes(user_id)
                    lines = ["<memory type=vector>"]
                    for m in memories:
                        cat = m.get("metadata", {}).get("category", "")
                        fid = m.get("metadata", {}).get("fact_id")
                        # 治幽灵: 向量带 fact_id 时回查账本, 账本没这条就跳过
                        if fid:
                            owner = an if cat in ("experience", "insight", "pitfall") else up
                            if owner.is_ghost_fact(fid):
                                continue
                        if cat in ("fact", "preference", "experience", "insight", "pitfall"):
                            lines.append(f"  [{cat}] {m['content'][:150]}")
                    if len(lines) > 1:  # 至少有一条命中
                        lines.append("</memory>")
                        self._cache_vector = "\n".join(lines)
            except Exception:
                pass
        if self._cache_vector:
            sections.append(self._cache_vector)

        if not self._cache_meta:
            try:
                if self._stm is None:
                    from core.memory.short_term_memory import get_memory_manager
                    self._stm = get_memory_manager()
                _meta = self._stm.get_summary(user_id)
                if _meta and len(_meta) > 20:
                    self._cache_meta = f"<memory type=meta>\n{_meta[:500]}\n</memory>"
            except Exception:
                pass
        if self._cache_meta:
            sections.append(self._cache_meta)

        if not self._cache_session_block:
            try:
                if self._session_mgr is None:
                    from core.memory.session_manager import get_session_manager
                    self._session_mgr = get_session_manager()
                # 修复(跨用户泄漏): 历史会话块按 user_id 过滤，
                # 防 A 用户的会话摘要注进 B 用户的上下文
                self._session_mgr._owner_user_id = user_id
                block = self._session_mgr.build_context_block(n=3, user_id=user_id)
                if block:
                    self._cache_session_block = block
            except Exception:
                pass
        if self._cache_session_block:
            sections.append(self._cache_session_block)

        # 6. 项目级长期记忆（文件态，按 mtime 失效；项目记忆按 cwd 分区，无 user 归属）
        try:
            from core.memory import project_memory as pm
            mtime = pm.last_modified()
            if mtime != self._project_mtime:
                self._project_mtime = mtime
                block = pm.get_project_context(max_chars=4000)
                self._cache_project = f"<memory type=project>\n{block}\n</memory>" if block else ""
        except Exception:
            pass
        if self._cache_project:
            sections.append(self._cache_project)

        # 7. 项目规则（共有经验文件自动加载, 2026-12-04 档1 / 2026-12-20 扩展）
        #    AGENTS.md/CLAUDE.md/.cursorrules/GEMINI.md；相关节随当前输入变化 →
        #    每次按 user_input 提取，loader 内部按 mtime 缓存全文。
        try:
            from .project_context_loader import get_project_rules
            rules_block = get_project_rules(task=user_input, max_chars=2000)
            if rules_block:
                sections.append(f"<memory type=project_rules>\n{rules_block}\n</memory>")
        except Exception:
            pass

        return "\n\n".join(sections)


_COORDINATOR: Optional[MemoryCoordinator] = None


def get_coordinator() -> MemoryCoordinator:
    global _COORDINATOR
    if _COORDINATOR is None:
        _COORDINATOR = MemoryCoordinator()
    return _COORDINATOR
