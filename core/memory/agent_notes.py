# core/memory/agent_notes.py
"""Agent 笔记本 — Hermes MEMORY.md 哲学落地 (scope=agent)

存 agent 自己学到的认知: experience(经验) / insight(洞察) / pitfall(教训)。
与 user_profile(scope=user) 对称, 仿 Hermes 两本笔记本(USER.md + MEMORY.md)。

设计: 模仿 user_profile 的写入门控 + char 限额 + 超限强制 consolidate。
"""

import json
import os
import re
from ..paths import data_path
import logging
from pathlib import Path
from typing import Dict, List, Optional, Any
from datetime import datetime

logger = logging.getLogger(__name__)

# ── Hermes 哲学: agent 笔记也有 char 硬上限(模型无关), 超限强制瘦身 ──────────
AGENT_NOTES_CHAR_LIMIT = 3000   # experience+insight+pitfall 合计字符上限
AGENT_NOTE_ENTRY_MAX = 150      # 单条最大字符(agent 认知比用户事实可稍长)

# agent 侧门控: 只拦"工具流水原文"(带明确流水前缀), 不拦提炼后的认知。
# 关键: 每条规则都带 ^ 锚点(行首前缀), 避免 "read_file 前先 ls" / "成功" 等
# 正常认知因含子串被误杀(此前版本踩过这个坑)。
_AGENT_TRIVIAL_PATTERNS = re.compile(
    r"(?i)^\[工具执行|^工具执行:|^exit_code:|^\[tool:|^\s*(stdout|stderr)\s*[:：]?",
)


def _is_agent_trivial(content: str) -> bool:
    """agent 侧写入门控: 工具流水/过程态不进笔记本(Hermes SKIP 原则)"""
    if not content or len(content) > AGENT_NOTE_ENTRY_MAX:
        return True
    if _AGENT_TRIVIAL_PATTERNS.search(content):
        return True
    return False


class AgentNotes:
    """Agent 笔记本 — 持久化为 JSON 文件(仿 user_profile)"""

    def __init__(self, user_id: str, base_dir: Optional[str] = None):
        self.user_id = user_id
        self._base_dir = base_dir or str(data_path("notes"))
        # 修复同 user_profile #169: user_id 清洗防路径逃逸
        safe_id = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(user_id))[:64] or "default"
        self._path = Path(self._base_dir) / f"{safe_id}.json"
        self._data: Dict[str, Any] = self._load()
        # V1-F3: 记录加载时文件 mtime — 单例一次加载的过期数据要靠它检测失效
        self._loaded_mtime: float = self._file_mtime()
        # 阶段 4 单源账本: 账本删条登记级联删向量 + fact_id 反查表
        self.pending_vector_deletes: List[str] = []
        self._fact_id_index: Dict[str, str] = self._rebuild_fact_index()

    def _rebuild_fact_index(self) -> Dict[str, str]:
        idx: Dict[str, str] = {}
        for key in ("experiences", "insights", "pitfalls"):
            for item in self._data.get(key, []):
                # 兼容旧格式: fact 条目可能是纯字符串 (无 fact_id 字段)
                fid = item.get("fact_id") if isinstance(item, dict) else None
                if fid:
                    idx[fid] = key
        return idx

    @staticmethod
    def _fact_id_for(content: str) -> str:
        """稳定 fact_id(同 user_profile: 内容哈希前 12 位, 幂等)"""
        import hashlib
        return hashlib.md5((content or "").strip().encode("utf-8")).hexdigest()[:12]

    def is_ghost_fact(self, fact_id: str) -> bool:
        """向量回查账本: fact_id 是否已在 agent 账本(治幽灵)"""
        return fact_id not in self._fact_id_index

    def _cascade_delete_vector(self, key: str, items: List[Dict[str, Any]],
                              old_items: Optional[List[Dict[str, Any]]] = None) -> int:
        kept_fids = {it.get("fact_id") for it in items if it.get("fact_id")}
        removed = 0
        for item in (old_items if old_items is not None else self._data.get(key, [])):
            fid = item.get("fact_id")
            if fid and fid not in kept_fids:
                if fid not in self.pending_vector_deletes:
                    self.pending_vector_deletes.append(fid)
                self._fact_id_index.pop(fid, None)
                removed += 1
        # 惰性登记进 vector_memory 级联删清单(治幽灵, 不实例化 ChromaDB)
        if removed:
            try:
                from core.memory.vector_memory import get_pending_cascade_deletes
                get_pending_cascade_deletes().update(self.pending_vector_deletes)
            except Exception:
                pass
        return removed

    def _file_mtime(self) -> float:
        """文件当前 mtime (不存在返回 0.0) — V1-F3 mtime 失效检测用"""
        try:
            return self._path.stat().st_mtime if self._path.exists() else 0.0
        except OSError:
            return 0.0

    def reload_if_changed(self) -> bool:
        """V1-F3: 文件 mtime 变了就重读磁盘 (单例不随进程重启也会新鲜)。

        单例 _data 在 __init__ 一次加载, 用户中途改偏好/笔记后若没有本机制,
        当轮注入的还是旧数据。mtime 没变 → 不动内存, 零开销。
        只重建 _data + fact 反查表; pending_vector_deletes 是 flush 队列, 不重置。
        """
        mtime = self._file_mtime()
        if mtime == self._loaded_mtime:
            return False
        self._data = self._load()
        self._fact_id_index = self._rebuild_fact_index()
        self._loaded_mtime = mtime
        return True

    def _load(self) -> Dict[str, Any]:
        if self._path.exists():
            try:
                return json.loads(self._path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as e:
                logger.warning("加载 agent 笔记失败: %s", e)
        return {
            "user_id": self.user_id,
            "experiences": [],
            "insights": [],
            "pitfalls": [],
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
        }

    def save(self) -> None:
        self._data["updated_at"] = datetime.now().isoformat()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._path)
        except OSError as e:
            logger.error("保存 agent 笔记失败: %s", e)

    # ── 写入 API(带门控 + 去重 + 超限 consolidate) ─────────────────────────

    def add(self, content: str, category: str = "experience") -> Optional[str]:
        """添加一条 agent 认知。category ∈ {experience, insight, pitfall}

        返回稳定 fact_id(首条成功), 重复/被门控拦返回 None(幂等去重)。"""
        content = (content or "").strip()
        if _is_agent_trivial(content):
            return None  # 写入门控: 工具流水/过程态不进笔记本
        if category not in ("experience", "insight", "pitfall"):
            category = "experience"
        key = f"{category}s"  # experiences/insights/pitfalls
        items = self._data.get(key, [])
        # 去重(幂等: 相同内容不新增, 返回既有 id)
        fid = self._fact_id_for(content)
        for it in items:
            if it.get("content") == content:
                return fid
        items.append({
            "content": content,
            "category": category,
            "fact_id": fid,
            "updated_at": datetime.now().isoformat(),
        })
        self._data[key] = items
        self._fact_id_index[fid] = key
        self._consolidate_if_needed()
        self.save()
        return fid

    @property
    def experiences(self) -> List[Dict[str, Any]]:
        return self._data.get("experiences", [])

    @property
    def insights(self) -> List[Dict[str, Any]]:
        return self._data.get("insights", [])

    @property
    def pitfalls(self) -> List[Dict[str, Any]]:
        return self._data.get("pitfalls", [])

    def _all_items(self) -> List[Dict[str, Any]]:
        return (self._data.get("experiences", [])
                + self._data.get("insights", [])
                + self._data.get("pitfalls", []))

    def _agent_char_count(self) -> int:
        return sum(len(it.get("content", "")) + 2 for it in self._all_items())

    def _consolidate_if_needed(self) -> bool:
        """超限自动瘦身: 删最旧的, 保留最新 3 条(启发式, 不阻塞写路径)
        单源账本: 账本删条级联登记向量删(治幽灵)"""
        if self._agent_char_count() <= AGENT_NOTES_CHAR_LIMIT:
            return False
        changed = False
        for key in ("experiences", "insights", "pitfalls"):
            old_items = list(self._data.get(key, []))  # 删前快照(级联删比对用)
            items = self._data.get(key, [])
            items.sort(key=lambda x: x.get("updated_at", ""))
            while self._agent_char_count() > AGENT_NOTES_CHAR_LIMIT and len(items) > 3:
                items.pop(0)
                changed = True
            self._data[key] = items
            if self._cascade_delete_vector(key, items, old_items):
                changed = True
        return changed

    def consolidate(self) -> int:
        """跨会话结束强制收敛到每类 1 条(供 coordinator.finalize 调用)
        单源账本: 收敛删条级联登记向量删(治幽灵)"""
        removed = 0
        for key in ("experiences", "insights", "pitfalls"):
            old_items = list(self._data.get(key, []))  # 删前快照
            items = self._data.get(key, [])
            items.sort(key=lambda x: x.get("updated_at", ""))
            while len(items) > 1:
                items.pop(0)
                removed += 1
            self._data[key] = items
            # 单源账本: 级联登记向量副本删(治幽灵), 不污染账本删除计数
            self._cascade_delete_vector(key, items, old_items)
        if removed:
            self.save()
        return removed

    def to_system_prompt_block(self) -> str:
        """注入用: 渲染 agent 认知块"""
        parts = []
        if self.experiences:
            parts.append("经验:\n" + "\n".join(f"- {e['content']}" for e in self.experiences[:10]))
        if self.insights:
            parts.append("洞察:\n" + "\n".join(f"- {i['content']}" for i in self.insights[:10]))
        if self.pitfalls:
            parts.append("教训:\n" + "\n".join(f"- {p['content']}" for p in self.pitfalls[:10]))
        if not parts:
            return ""
        return "【Agent 笔记】\n" + "\n\n".join(parts)


_notes: Dict[str, AgentNotes] = {}


def get_agent_notes(user_id: str) -> AgentNotes:
    uid = str(user_id)
    if uid not in _notes:
        _notes[uid] = AgentNotes(uid)
    return _notes[uid]
