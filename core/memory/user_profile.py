# core/memory/user_profile.py
"""用户画像 — 结构化存储用户身份、偏好、习惯"""

import json
import os
import logging
import re
from ..paths import data_path
from pathlib import Path
from typing import Dict, List, Optional, Any
from datetime import datetime

logger = logging.getLogger(__name__)

# ── Hermes 哲学: 记忆是"笔记本(认知)"不是"录像带(过程)" ─────────────────────
# 仿 hermes-agent memory_tool_store: 记忆条目有 char 硬上限(模型无关),
# 超限不拒写而是逼 LLM 合并/删旧(强制 consolidate), 让"废物记忆"没处躲。
PROFILE_FACTS_CHAR_LIMIT = 2000     # facts + preferences 合计字符上限
PREFERENCE_ENTRY_MAX = 80           # 单条偏好/事实最大字符(防长 dump)

# 写入门控: 以下模式的内容是"过程/临时态", 不进笔记本(高信号事实层)
# 仿 hermes MEMORY_SCHEMA 的 SKIP: trivial/raw data dumps/task progress/TODO
# 修复(阶段5): "完成" 加 (?<!未) 负向后顾 — "未完成/待续"是任务延续的高信号状态,
# 不应被"完成"子串误杀(此前"上轮任务:...未完成"被拦, 任务延续账本写不进)。
_TRIVIAL_PATTERNS = re.compile(
    r"(?i)^(帮我|请|能不能|能否|查一下|看一下|看下|今天的|现在|刚才)"
    r"|任务进度|TODO|临时|(?<!未)完成|exit_code|tool_call|\[tool:",
)


def _is_trivial(content: str) -> bool:
    """写入门控: 过程性/临时态/工具流水不进事实层(Hermes SKIP 原则)

    ponytail: 单条内容 > PREFERENCE_ENTRY_MAX 直接视为"长 dump"拦掉
    (长文本不是高信号事实, 是贴进来的原料), 不进笔记本。
    """
    if not content:
        return True
    if len(content) > PREFERENCE_ENTRY_MAX:
        return True  # 长 dump 不是事实
    if _TRIVIAL_PATTERNS.search(content):
        return True
    return False


class UserProfile:
    """用户画像 — 持久化为 JSON 文件"""

    def __init__(self, user_id: str, base_dir: str = None):
        self.user_id = user_id
        self._base_dir = base_dir or str(data_path("profiles"))
        # 修复 #169: user_id 未清洗直接拼路径（"../../x" 可逃逸 profiles 目录）
        safe_id = re.sub(r"[^a-zA-Z0-9_\-]+", "_", str(user_id))[:64] or "default"
        self._path = Path(self._base_dir) / f"{safe_id}.json"
        self._data: Dict[str, Any] = self._load()
        # V1-F3: 记录加载时文件 mtime — 单例一次加载的过期数据要靠它检测失效
        self._loaded_mtime: float = self._file_mtime()
        # 阶段 4 单源账本: 账本删条时登记待级联删的向量 fact_id
        # (vector_memory 在 flush 时读这份清单做级联删, 治幽灵向量)
        self.pending_vector_deletes: List[str] = []
        # fact_id → 账本 key(facts/preferences) 的反查表(用于 is_ghost_fact)
        self._fact_id_index: Dict[str, str] = self._rebuild_fact_index()

    def _rebuild_fact_index(self) -> Dict[str, str]:
        """从 _data 重建 fact_id → key 反查表(账本唯一事实来源)"""
        idx: Dict[str, str] = {}
        for key in ("facts", "preferences"):
            for item in self._data.get(key, []):
                # 兼容旧格式: fact 条目可能是纯字符串 (无 fact_id 字段)
                fid = item.get("fact_id") if isinstance(item, dict) else None
                if fid:
                    idx[fid] = key
        return idx

    @staticmethod
    def _fact_id_for(content: str) -> str:
        """稳定 fact_id: 内容哈希前 12 位(幂等 — 相同内容同 id, 不同内容不同 id)。

        作为账本主键, 也是向量副本的关联键: 向量 metadata 里带 fact_id,
        检索时回查账本 fact_id 还在不在, 不在的就是幽灵。
        """
        import hashlib
        return hashlib.md5((content or "").strip().encode("utf-8")).hexdigest()[:12]

    def is_ghost_fact(self, fact_id: str) -> bool:
        """向量回查账本: fact_id 是否已在账本中(治幽灵向量)。

        True = 幽灵(账本已删, 向量还在), 检索应跳过。
        """
        return fact_id not in self._fact_id_index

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
                logger.warning("加载用户画像失败: %s", e)
        return {
            "user_id": self.user_id,
            "name": None,
            "facts": [],
            "preferences": [],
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
            logger.error("保存用户画像失败: %s", e)

    @property
    def name(self) -> Optional[str]:
        return self._data.get("name")

    @name.setter
    def name(self, value: str):
        self._data["name"] = value
        self.save()

    @property
    def facts(self) -> List[Dict[str, Any]]:
        return self._data.get("facts", [])

    @property
    def preferences(self) -> List[Dict[str, Any]]:
        return self._data.get("preferences", [])

    def add_fact(self, content: str, category: str = "fact") -> Optional[str]:
        """添加事实。返回稳定 fact_id(首条成功), 重复/被门控拦返回 False。"""
        content = (content or "").strip()
        if _is_trivial(content):
            return None  # 写入门控: 过程/临时态不进笔记本
        fid = self._fact_id_for(content)
        for f in self._data["facts"]:
            if f["content"] == content:
                # 重复 → 幂等返回既有 id(向量靠它去重, 不新增)
                return fid
        self._data["facts"].append({
            "content": content,
            "category": category,
            "fact_id": fid,
            "updated_at": datetime.now().isoformat(),
        })
        self._fact_id_index[fid] = "facts"
        self._consolidate_if_needed()
        self.save()
        return fid

    def add_preference(self, content: str) -> Optional[str]:
        """添加偏好。返回稳定 fact_id, 重复/被门控拦返回 False。"""
        content = (content or "").strip()
        if _is_trivial(content):
            return None  # 写入门控
        fid = self._fact_id_for(content)
        for p in self._data["preferences"]:
            if p["content"] == content:
                return fid
        self._data["preferences"].append({
            "content": content,
            "category": "preference",
            "fact_id": fid,
            "updated_at": datetime.now().isoformat(),
        })
        self._fact_id_index[fid] = "preferences"
        self._consolidate_if_needed()
        self.save()
        return fid

    def _profile_char_count(self) -> int:
        """facts + preferences 的字符占用(Hermes: 用 char 不用 token, 模型无关)"""
        total = 0
        for f in self._data.get("facts", []):
            total += len(f.get("content", "")) + 2
        for p in self._data.get("preferences", []):
            total += len(p.get("content", "")) + 2
        return total

    def _cascade_delete_vector(self, key: str, items: List[Dict[str, Any]],
                              old_items: Optional[List[Dict[str, Any]]] = None) -> int:
        """账本删条 → 登记级联删向量 fact_id(单源账本核心)。

        被 _consolidate_if_needed / consolidate / remove_fact 调用:
        凡从账本移除的条目(在 old_items 但不在 new items), 其 fact_id
        进 pending_vector_deletes, 并登记进 vector_memory 全局级联删清单,
        供 flush / atexit 时消费, 治幽灵向量。
        """
        kept_fids = {it.get("fact_id") for it in items if it.get("fact_id")}
        removed = 0
        # 比对旧账本(删前的全量) vs 新账本(删后), 找出被移除的 fact_id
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

    def _consolidate_if_needed(self) -> bool:
        """超限自动瘦身(Hermes 强制 consolidate): 删最旧的, 保留最新 + 高信号。

        纯启发式(不调 LLM), 保证写入路径不阻塞: 超限时从最旧条目开始删,
        直到低于 PROFILE_FACTS_CHAR_LIMIT 或只剩 3 条。返回是否发生了删除。
        LLM 级合并(把多条重叠条目 merge 成一条)留给跨会话 finalize 时做,
        这里只做"不阻塞"的截断兜底。
        """
        if self._profile_char_count() <= PROFILE_FACTS_CHAR_LIMIT:
            return False
        changed = False
        # 按 updated_at 升序删最旧的, 保留最新的 3 条
        for key in ("facts", "preferences"):
            old_items = list(self._data.get(key, []))  # 删前快照(级联删比对用)
            items = self._data.get(key, [])
            items.sort(key=lambda x: x.get("updated_at", ""))
            while self._profile_char_count() > PROFILE_FACTS_CHAR_LIMIT and len(items) > 3:
                items.pop(0)
                changed = True
            self._data[key] = items
            # 单源账本: 账本删条级联删向量副本(治幽灵), 比对旧账本
            if self._cascade_delete_vector(key, items, old_items):
                changed = True
        return changed

    def consolidate(self) -> int:
        """LLM 无关的主动瘦身入口: 删最旧直到只剩 1 条最高信号, 返回删除条数。

        与 _consolidate_if_needed(删到限额内, 保留最新 3 条)不同 ——
        本方法是"跨会话结束时的强制收敛", 把笔记本瘦身到 1 条核心事实,
        下次会话开始时再慢慢积累。供 coordinator.finalize 调用。
        单源账本: 账本删条同步登记向量级联删(治幽灵)。
        """
        removed = 0
        for key in ("facts", "preferences"):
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

    def remove_fact(self, content_substring: str) -> bool:
        before = len(self._data["facts"])
        old_items = list(self._data["facts"])  # 删前快照(级联删比对用)
        self._data["facts"] = [
            f for f in self._data["facts"]
            if content_substring not in f["content"]
        ]
        if len(self._data["facts"]) < before:
            # 单源账本: 删掉的条目级联登记向量删(比对旧账本)
            self._cascade_delete_vector("facts", self._data["facts"], old_items)
            self.save()
            return True
        return False

    def prune_category(self, category: str, keep: int = 1) -> int:
        """按类别瘦身账本: 同 category 只保留 updated_at 最新的 keep 条。

        治 task_continuity 无界堆积 (2026-10-07): coordinator 只写不删,
        单用户画像堆 20 条"上轮任务: xxx (未完成, 待续)"≈700 字常驻注入,
        占记忆注入 1/3 全是过期烂尾任务垃圾。
        "上轮任务"语义即最近一条 → keep=1; 老条目对下轮会话毫无价值。
        删条走单源账本级联(向量副本登记删, 治幽灵)。返回删除条数。
        """
        old_items = list(self._data.get("facts", []))
        same = [f for f in old_items
                if isinstance(f, dict) and f.get("category") == category]
        if len(same) <= keep:
            return 0
        same.sort(key=lambda x: x.get("updated_at", ""))
        drop_ids = {f.get("fact_id") for f in same[: len(same) - keep]
                    if f.get("fact_id")}
        if not drop_ids:
            return 0
        self._data["facts"] = [
            f for f in old_items
            if not (isinstance(f, dict) and f.get("fact_id") in drop_ids)
        ]
        removed = self._cascade_delete_vector("facts", self._data["facts"], old_items)
        if removed:
            self.save()
        return removed

    def to_system_prompt_block(self) -> str:
        parts = []
        if self.name:
            parts.append(f"用户姓名: {self.name}")
        if self._data["facts"]:
            facts_str = "\n".join(f"- {f['content']}" for f in self._data["facts"][:20])
            parts.append(f"用户事实:\n{facts_str}")
        if self._data["preferences"]:
            prefs_str = "\n".join(f"- {p['content']}" for p in self._data["preferences"][:10])
            parts.append(f"用户偏好:\n{prefs_str}")
        if not parts:
            return ""
        return "【用户画像】\n" + "\n\n".join(parts)


_profiles: Dict[str, UserProfile] = {}


def get_user_profile(user_id: str) -> UserProfile:
    uid = str(user_id)
    if uid not in _profiles:
        _profiles[uid] = UserProfile(uid)
    return _profiles[uid]
