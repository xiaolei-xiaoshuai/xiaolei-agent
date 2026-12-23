# core/memory/memory_middleware.py
"""记忆中间件 — 统一所有路径的记忆读写

V1/V2 共用入口：
  - get_user_context → 短期记忆 + 用户画像 + RAG 向量搜索
  - process_turn     → 短期记忆写入（自动4层压缩）+ 事实提取 + 画像更新 + 向量记忆写入
"""

import asyncio
import logging
from typing import Dict, Optional

logger = logging.getLogger(__name__)


class MemoryMiddleware:
    """统一记忆读写中间件"""

    def __init__(self):
        self._profile_cache: Dict[str, object] = {}

    async def get_user_context(self, user_id: str, message: str) -> str:
        """获取用户上下文（短期对话 + 画像 + RAG 相关记忆）"""
        parts = []

        # 1. 短期记忆（最近对话）
        try:
            from .short_term_memory import get_memory_manager
            stm = get_memory_manager()
            short_term = stm.get_context(user_id)
            if short_term:
                lines = ["[最近对话]"]
                for msg in short_term[-5:]:
                    role = msg.get("role", "?")
                    content = msg.get("content", "")
                    lines.append(f"  [{role}] {content[:200]}")
                parts.append("\n".join(lines))
        except Exception as e:
            logger.debug("短期记忆读取失败: %s", e)

        # 2. 用户画像
        try:
            from .user_profile import get_user_profile
            profile = get_user_profile(user_id)
            profile_block = profile.to_system_prompt_block()
            if profile_block:
                parts.append(profile_block)
        except Exception as e:
            logger.debug("获取用户画像失败: %s", e)

        # 3. RAG 向量记忆搜索
        try:
            from .vector_memory import VectorMemoryStore
            from .user_profile import get_user_profile
            from .agent_notes import get_agent_notes
            vm = VectorMemoryStore()
            if vm.wait_for_collection(timeout=3.0):
                memories = vm.search_memories(
                    query=message,
                    user_id=user_id,
                    top_k=5,
                )
                # 阶段 4 单源账本: 向量检索回查账本, 孤儿跳过(治幽灵)
                up = get_user_profile(user_id)
                an = get_agent_notes(user_id)
                if memories:
                    mem_lines = []
                    for m in memories:
                        cat = m.get("metadata", {}).get("category", "")
                        fid = m.get("metadata", {}).get("fact_id")
                        if fid:
                            owner = an if cat in ("experience", "insight", "pitfall") else up
                            if owner.is_ghost_fact(fid):
                                continue
                        if cat in ("fact", "preference", "personal_info", "experience", "analysis", "insight"):
                            mem_lines.append(f"- {m['content'][:150]}")
                    if mem_lines:
                        parts.append("【相关记忆】\n" + "\n".join(mem_lines))
        except Exception as e:
            logger.debug("搜索向量记忆失败: %s", e)

        # 4. 项目级长期记忆（文件态，按 cwd 分区，无 user 归属）
        try:
            from . import project_memory as pm
            project_block = pm.get_project_context(max_chars=4000)
            if project_block:
                parts.append("【项目记忆】\n" + project_block)
        except Exception as e:
            logger.debug("项目记忆读取失败: %s", e)

        # 5. 项目规则（共有经验文件自动加载：AGENTS.md/CLAUDE.md/.cursorrules/
        #    GEMINI.md，2026-12-04 工程化档1，2026-12-20 扩展）
        #    agent 以前读不到这份写给人看的开发手册；现在按当前消息提取相关节注入。
        try:
            from .project_context_loader import get_project_rules
            rules_block = get_project_rules(task=message, max_chars=2000)
            if rules_block:
                parts.append("【项目规则】\n" + rules_block)
        except Exception as e:
            logger.debug("项目规则读取失败: %s", e)

        return "\n\n".join(parts) if parts else ""

    async def process_turn(self, user_id: str, user_message: str, assistant_reply: str,
                           session_id: str = "") -> None:
        """对话结束后：短期记忆写入 → 提取事实 → 更新画像 → 存入向量记忆"""
        # 0. 短期记忆写入（自动触发 4 层压缩链）
        try:
            from .short_term_memory import get_memory_manager
            stm = get_memory_manager()
            # 修复(B1): 写入时记录 session_id，读取端才能按会话边界过滤
            stm.add(user_id, "user", user_message, session_id=session_id)
            if assistant_reply:
                stm.add(user_id, "assistant", assistant_reply[:2000],
                        session_id=session_id)
        except Exception as e:
            logger.debug("短期记忆写入失败: %s", e)

        # 1. 事实提取
        try:
            from .fact_extractor import get_fact_extractor
            extractor = get_fact_extractor()
            facts = await extractor.extract(user_message)

            if not facts:
                return

            from .user_profile import get_user_profile
            profile = get_user_profile(user_id)
            # 阶段 2: agent 笔记本(scope=agent) —— experience/insight/pitfall
            from .agent_notes import get_agent_notes
            notes = get_agent_notes(user_id)

            for fact in facts:
                ftype = fact.get("type", "fact")
                fscope = fact.get("scope", "user")
                content = fact.get("content", "")
                if not content:
                    continue

                # ── 按 scope 分流: user 本 vs agent 本(Hermes 两本笔记本) ──
                if fscope == "agent":
                    # experience / insight / pitfall → agent_notes
                    if ftype in ("experience", "insight", "pitfall"):
                        added = notes.add(content, category=ftype)
                        if added:
                            logger.info("Agent 笔记更新: %s=%s", ftype, content[:30])
                    continue

                # scope=user: 原有逻辑
                if ftype == "name":
                    name = content.replace("用户姓名是", "").replace("用户叫", "").strip()
                    if name and len(name) < 20:
                        profile.name = name
                        logger.info("用户画像更新: 姓名=%s", name)
                elif ftype == "preference":
                    if profile.add_preference(content):
                        logger.info("用户画像更新: 偏好=%s", content[:30])
                else:
                    if profile.add_fact(content):
                        logger.info("用户画像更新: 事实=%s", content[:30])

            # 阶段 4 单源账本: 向量写入带 fact_id(向量是账本的索引, 可回查)
            try:
                from .vector_memory import VectorMemoryStore
                vm = VectorMemoryStore()
                if vm.wait_for_collection(timeout=3.0):
                    # 获取当前 session_id 用于交叉引用
                    _session_id = ""
                    try:
                        from .session_manager import get_session_manager
                        _session_id = get_session_manager().current_session_id
                    except Exception:
                        pass
                    # 账本 fact_id 回查表(治幽灵: 向量写前先确认账本有这条)
                    user_fids = {f["fact_id"] for f in profile.facts if "fact_id" in f}
                    user_fids |= {p["fact_id"] for p in profile.preferences if "fact_id" in p}
                    agent_fids = {it.get("fact_id") for it in notes._all_items() if it.get("fact_id")}
                    for fact in facts:
                        content = fact.get("content", "")
                        ftype = fact.get("type", "fact")
                        fscope = fact.get("scope", "user")
                        if content:
                            _meta = {"source": "auto_extract", "type": ftype, "scope": fscope}
                            if _session_id:
                                _meta["session_id"] = _session_id
                            # 阶段 4: 向量 metadata 带 fact_id(账本主键, 检索可回查)
                            _content_fid = None
                            try:
                                from .user_profile import UserProfile
                                _content_fid = UserProfile._fact_id_for(content)
                            except Exception:
                                pass
                            if _content_fid:
                                _meta["fact_id"] = _content_fid
                                # 治幽灵: 账本没这条就不写向量(账本先行)
                                if fscope == "agent" and _content_fid not in agent_fids:
                                    continue
                                if fscope != "agent" and _content_fid not in user_fids:
                                    continue
                            vm.add_memory(
                                user_id=user_id,
                                content=content,
                                category=ftype if ftype != "name" else "fact",
                                metadata=_meta,
                            )
            except Exception as e:
                logger.debug("向量记忆写入失败: %s", e)

        except Exception as e:
            logger.debug("记忆处理失败: %s", e)


_middleware: Optional[MemoryMiddleware] = None


def get_memory_middleware() -> MemoryMiddleware:
    global _middleware
    if _middleware is None:
        _middleware = MemoryMiddleware()
    return _middleware
