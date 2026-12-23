"""对话线管理器 — 跨会话切换/创建/列出/删除对话线程

设计 (2026-10-19):
  每个对话线 (ConversationThread) = 独立的 session_id + 独立的 chat_history + 独立的 agent 上下文
  基于 StandardSessionDB SQLite 双轨制 (sessions + messages 表)，支持快速切换不同对话状态。

与 task_continuation 的关系:
  - task_continuation: 跨会话续接未完成任务 (goals/*.json)
  - 本模块: 跨会话切换任意对话线 (包括已完成/中断/运行中的)

用户体验:
  /switch --new "修复编辑工具"     → 创建新对话线并自动切换
  /switch                         → 交互式弹出可过滤列表
  /switch 7b8c                   → 直接切换到指定对话线
  /switch --list                 → 列出最近 10 个对话线
  /switch --delete <id>          → 删除对话线
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.memory.session_db_standard import SESSION_STATUS_INTERRUPTED, StandardSessionDB

logger = logging.getLogger(__name__)


# ── 对话线状态常量 ─────────────────────────────────────────────────────────────
THREAD_STATUS_ACTIVE = "active"
THREAD_STATUS_ARCHIVED = "archived"
THREAD_STATUS_RUNNING = "running"


# ── 会话状态翻人话 (2026-10-19: /switch 改成直接读真实会话之后需要) ──────────────
#
# 生产库实测 (2026-10-19): sessions 表 9368 条, 状态分布
#   complete 4714 / interrupted 1948 / completed 1731 / error 597 / running 376 / active 2
# 其中 active 只有 2 条 —— 这正是 /switch --list 以前"看着像坏了"的原因 (它只列
# active)。改成读真实会话后, 状态必须翻成人话, 否则用户看到 6 种英文字符串。
_SESSION_STATUS_LABELS = {
    "active": "对话线",       # 用户用 /switch --new 建的
    "running": "进行中",
    "complete": "已完成",
    "completed": "已完成",
    "interrupted": "未完成",   # 中断, 可续接
    "error": "出错",
}

# running 但超过这么久没动静 → 标注"疑似已断"
# 依据: 子代理超时上限是 300s 量级 (core/multi_agent_v2/agents/subagent/spawn.py),
# 真在跑的会话每写一条消息都会刷新 updated_at, 所以 15 分钟没动静基本就是僵尸。
# 生产库实测: 17:50 的四条 file-search 子代理, 到 20:54 仍是 running —— 典型僵尸。
_STALE_RUNNING_MIN = 15


def display_session_id(sid: str) -> str:
    """列表里显示的会话 id（8 格内，**打得出来就能切**）。

    生产库实测有三种 id 形态 (2026-10-20):

    | 形态 | 例子 | 显示 |
    |---|---|---|
    | uuid/hex | `1b9a6925f502` | `1b9a6925` (前 8 位 = 本来就是前缀) |
    | ISO 时间戳 | `2026-10-19T12:38:41.123` | `12:38:41` |
    | slug | `2026-10-01_053510_解释量子纠缠` | `053510` |

    为什么必须特判后两种: 直接取 `id[:8]` 的话, 后两种形态前 8 格分别是
    `2026-10-` / `2026-10-` —— 列表里**一整列长得一模一样**, 既分不清是哪条,
    也切不进去 (6563 + 6463 条会话都是这两种)。时间部分在库里基本唯一,
    配合 `find_session_ids(substring=True)` 兜底即可切换。
    """
    s = (sid or "").strip()
    if len(s) <= 8:
        return s
    # ISO: YYYY-MM-DDTHH:MM:SS...  →  "HH:MM:SS"
    if len(s) >= 19 and s[4] == "-" and s[7] == "-" and s[10] == "T" and ":" in s[11:19]:
        return s[11:19]
    # slug: YYYY-MM-DD_HHMMSS_标题  →  "HHMMSS"
    if len(s) >= 17 and s[4] == "-" and s[7] == "-" and s[10] == "_" and s[11:17].isdigit():
        return s[11:17]
    return s[:8]


def describe_session_status(status: str, last_activity: str,
                            *, now: Optional[datetime] = None) -> Tuple[str, bool]:
    """把 DB 的 status 翻成人话, 并判定"疑似已断的 running"。

    Args:
        status: DB 里的 status 原值
        last_activity: **最后活动时间** —— 必须是 `max(sessions.updated_at,
            最后一条消息时间)`, 不能只给 updated_at: `record_message` 不写
            updated_at, 只看它会把跑了半小时、一直在写消息的长任务误判成僵尸。

    Returns:
        (标签, 是否疑似已断)

    为什么不直接把僵尸 running 藏掉 (2026-10-19): 僵尸数量可观 (376 条 running 里
    相当比例), 但"藏"会让用户以为任务凭空消失; 标出来既能看到又能自己判断。
    """
    label = _SESSION_STATUS_LABELS.get((status or "").lower(), status or "?")
    if (status or "").lower() != "running":
        return label, False

    try:
        ts = datetime.fromisoformat((last_activity or "").replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return label, False

    # `now` 没给就取"和 ts 同类型"的当前时间 (带时区的 ts 配带时区的 now),
    # 否则相减会 TypeError → 退化成"不判僵尸"。
    ref = now
    if ref is None:
        try:
            ref = datetime.now(ts.tzinfo) if ts.tzinfo else datetime.now()
        except (ValueError, TypeError):
            return label, False
    try:
        idle_min = (ref - ts).total_seconds() / 60.0
    except TypeError:          # 一个带 tz 一个不带 → 退化成"不判僵尸"
        return label, False
    return (label, True) if idle_min > _STALE_RUNNING_MIN else (label, False)


# ── 历史回灌清洗 (2026-10-19) ──────────────────────────────────────────────────
#
# 根因: `messages` 表是 append-only 流水, 三类行混在一起 ——
#   1) role=user / assistant 的"人话"行              → 可作历史回灌
#   2) record_message 在 **LLM 原始响应层** 落的 assistant 行
#      ({"choices":[...]} JSON dump / 只有 tool_calls 的空文本行 /
#       "[LLM_MOCK] ..." 占位行)                     → 回灌会让模型"以为自己说过 JSON"
#   3) role=tool 的执行流水行 (每次工具调用一条)       → 不是对话历史
#
# 实测 (2026-10-19, 生产库): assistant 行 8395 条里 2621 条以 `{`/`[` 开头,
# 而带 tool_data.result_row=True 的干净"结果行"只有 17 条 —— 所以不能只留结果行,
# 要把原始 dump **抽成文本**再回灌。

_HISTORY_ROLES = ("user", "assistant")   # 只有这两类进历史 ——「模型上下文回灌」
# 白名单: 工具流水不进 chat_history (占位行, 故意排除)。**与 core.memory.
# conversation_ledger.DIALOG_ROLES (user/assistant/tool, 铺屏/账本行口径) 是不同
# 概念, 勿收敛** — 收敛会把 tool 行灌进模型上下文。守卫 test_regress_dialog_roles_single_source。
_MOCK_MARKER = "[LLM_MOCK]"              # LLM 兜底占位 (服务不可用时的哨兵文本)


def _extract_history_text(raw: str) -> Optional[str]:
    """从一行 content 里抽出可回灌的"人话"; 抽不出返回 None (该行丢弃)。

    规则 (宁可少灌, 不可灌错):
      - 空 / 纯空白                     → None
      - "[LLM_MOCK] ..." 占位           → None
      - {"choices":[{"message":...}]}   → 取 choices[0].message.content (空则 None)
      - 其它 JSON 形态 / dump 残片       → None
      - 普通文本 (含以 `[`/`{` 开头但解析不出 dump 的正常句子) → 原样返回
    """
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith(_MOCK_MARKER):
        return None
    if s[0] in "{[":
        try:
            obj = json.loads(s)
        except (ValueError, TypeError):
            # 不是合法 JSON: 只在"看着像流水 dump"时才丢, 保住 "[重要] ..." 这类正常文本
            if '"choices"' in s or '"tool_calls"' in s or s.startswith("{"):
                return None
            return s
        if isinstance(obj, dict) and "choices" in obj:
            try:
                msg = obj["choices"][0]["message"]
            except (KeyError, IndexError, TypeError):
                return None
            text = (msg.get("content") or "").strip()
            return text or None          # 只有 tool_calls、没有文本 → 该行不是人话
        return None                      # 其它 JSON 形态 → 当流水跳过
    return s


@dataclass
class ConversationThread:
    """单个对话线的状态封装

    每个对话线对应 SQLite 里的一条 sessions 行 + 若干条 messages 行。
    meta_json 里存放对话线特有的元数据 (display_name/task_summary/model_override)。
    """
    thread_id: str                    # 短 ID (8 位 hex)，同 session_id
    display_name: str                 # 用户可见名称 (如 "修复编辑工具")
    status: str = THREAD_STATUS_ACTIVE
    created_at: str = ""
    last_active_at: str = ""
    message_count: int = 0            # messages 表**全部行数** (含 tool 流水行)
    turn_count: int = 0               # 对话轮数 (只数 role=user 行; 与 message_count 分开显示)

    # 可选元数据 (存在 meta_json 里)
    task_summary: str = ""            # 该对话线在解决什么问题
    model_override: Optional[Dict] = None  # 该对话线固定的模型覆盖

    # 内部字段 (不持久化)
    parent_id: Optional[str] = None   # 父对话线 ID (分叉场景)

    def to_meta_dict(self) -> Dict:
        """序列化为 SQLite meta_json 内容"""
        return {
            "display_name": self.display_name,
            "task_summary": self.task_summary,
            "model_override": self.model_override,
            "message_count": self.message_count,
            "last_active_ts": self.last_active_at,
            "parent_id": self.parent_id,
        }

    @classmethod
    def from_db_row(cls, row: Dict, messages: Optional[List] = None) -> "ConversationThread":
        """从 SQLite sessions 行 + messages 列表构建对话线对象"""
        meta = json.loads(row.get("meta_json") or "{}")
        thread_id = row.get("id", "")
        return cls(
            thread_id=thread_id,
            display_name=meta.get("display_name", thread_id),
            status=row.get("status") or THREAD_STATUS_ACTIVE,
            created_at=row.get("created_at", ""),
            last_active_at=meta.get("last_active_ts", row.get("updated_at", "")),
            message_count=meta.get("message_count", 0),
            task_summary=meta.get("task_summary", ""),
            model_override=meta.get("model_override"),
            parent_id=meta.get("parent_id"),
        )


class ConversationThreadManager:
    """对话线生命周期管理 — 单例模式

    职责:
      - 创建/列出/删除/归档对话线
      - 快速切换 active 对话线 (切换 cli.chat_history 到目标对话线)
      - 持久化到 StandardSessionDB (SQLite)
    """
    _instance: Optional["ConversationThreadManager"] = None

    def __init__(self, db: Optional[StandardSessionDB] = None):
        self._db = db or StandardSessionDB()
        self._active_thread_id: Optional[str] = None
        self._threads_cache: Dict[str, ConversationThread] = {}

    @classmethod
    def get_instance(cls) -> "ConversationThreadManager":
        """单例获取"""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    # ── 创建 ─────────────────────────────────────────────────────────────

    def create_thread(
        self,
        name: str = "",
        task_summary: str = "",
        model_override: Optional[Dict] = None,
        parent_id: Optional[str] = None,
    ) -> ConversationThread:
        """创建新对话线并设为 active

        Args:
            name: 对话线显示名称 (空则用时间戳默认值)
            task_summary: 该对话线在解决什么问题
            model_override: 该对话线固定的模型覆盖 (如 {"provider": "anthropic", "model": "claude-3.5"})
            parent_id: 父对话线 ID (分叉场景)

        Returns:
            新创建的 ConversationThread 对象
        """
        thread_id = uuid.uuid4().hex[:8]
        now = datetime.now().isoformat(timespec="seconds")

        # 默认名称: "对话线 MM-DD HH:MM"
        display_name = name or f"对话线 {datetime.now().strftime('%m-%d %H:%M')}"

        # 持久化到 SQLite sessions 表
        self._db.upsert(
            thread_id,
            status=THREAD_STATUS_ACTIVE,
            parent_id=parent_id,
            meta={
                "display_name": display_name,
                "task_summary": task_summary,
                "model_override": model_override,
                "message_count": 0,
                "last_active_ts": now,
                "parent_id": parent_id,
            },
        )

        # 构建对象 + 缓存
        thread = ConversationThread(
            thread_id=thread_id,
            display_name=display_name,
            status=THREAD_STATUS_ACTIVE,
            created_at=now,
            last_active_at=now,
            message_count=0,
            task_summary=task_summary,
            model_override=model_override,
            parent_id=parent_id,
        )
        self._threads_cache[thread_id] = thread

        # 设为 active
        self._active_thread_id = thread_id

        logger.info(f"Created conversation thread: {thread_id} ({display_name})")
        return thread

    # ── 切换 ─────────────────────────────────────────────────────────────

    def switch_to(self, thread_id: str, load_history: bool = True) -> ConversationThread:
        """切换到指定对话线，恢复其上下文

        Args:
            thread_id: 目标对话线 ID
            load_history: 是否加载该对话线的完整消息历史 (切换到 cli.chat_history)

        Returns:
            目标 ConversationThread 对象

        Raises:
            ValueError: 对话线不存在
        """
        thread = self._get_or_load_thread(thread_id)
        if not thread:
            raise ValueError(f"Conversation thread not found: {thread_id}")

        # 更新 active 指针 + 刷新 last_active_at
        self._active_thread_id = thread_id
        self._touch_thread(thread_id)

        # 加载历史 (如果 CLI 层需要)
        # 注意: 这里只负责从 DB 读，cli.chat_history 的赋值由调用方决定
        if load_history:
            thread.message_count = self._db.count_messages(thread_id)
            thread.turn_count = self._db.count_turns(thread_id)

        logger.info(f"Switched to conversation thread: {thread_id} ({thread.display_name})")
        return thread

    def get_active_thread(self) -> Optional[ConversationThread]:
        """获取当前 active 对话线"""
        if not self._active_thread_id:
            return None
        return self._get_or_load_thread(self._active_thread_id)

    # ── 查看 ─────────────────────────────────────────────────────────────

    def list_threads(self, limit: int = 20, include_archived: bool = False) -> List[ConversationThread]:
        """列出最近的对话线 (按 last_active_at 倒序)"""
        rows = self._db.list(
            include_archived=include_archived,
            status=None if include_archived else THREAD_STATUS_ACTIVE
        )

        threads: List[ConversationThread] = []
        for row in rows[:limit]:
            thread = self._get_or_load_thread(row["id"])
            if thread:
                # 列表要显示"轮/行", 而 meta_json 里的计数只在切换时刷新过 → 这里现查
                # (SQLite 本地查, 10 条对话线 = 20 次轻查询, 远低于一次 LLM 调用)
                thread.message_count = self._db.count_messages(thread.thread_id)
                thread.turn_count = self._db.count_turns(thread.thread_id)
                threads.append(thread)

        # 按 last_active_at 倒序 (最近的在前)
        threads.sort(key=lambda t: t.last_active_at or t.created_at, reverse=True)
        return threads

    # ── 真实会话总览 (2026-10-19: /switch 直接读会话机制) ──────────────────────

    def session_overview(
        self,
        limit: int = 15,
        *,
        include_children: bool = False,
        include_empty: bool = False,
        only_running: bool = False,
        terms: Optional[List[str]] = None,
        project_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """列出**真实会话** (含在跑的任务), 供 /switch 直接读取并切进去继续。

        为什么要这个 (2026-10-19, 用户反馈"用了 /switch 没看出效果"):
          `list_threads` 只列 `status='active'` 的"对话线" —— 生产库 9368 条会话里
          只有 **2** 条是这个状态, 于是 /switch --list 看着像坏的。而用户要的是
          "看哪些任务在跑, 然后切进去接着干", 那必须读**全部**真实会话 (含
          running/complete/interrupted/error), 而 task 原文就在 meta_json 里
          (生产库最近 300 条里 297 条有 meta.task)。

        与 /sessions 的区别 (2026-10-19 修正): 两个命令**已统一读同一本账**
        (sessions 表)。历史上的 /sessions 读的是另一本 (`sessions/index.json`,
        只收 status=completed, id 格式也不同) —— 那种"两边名字对不上"的账已废弃。

        Args:
            terms: 关键词过滤 (**每个词都要命中** = AND, 搜 id / 标题 / 任务原文)。
                ⚠️ 过滤必须发生在**截断之前**。2026-10-19 初版是"先取最近 15 条,
                再在 CLI 层过滤" → 命中排在 16 位之后就报"没有匹配", 而那条会话
                明明在库里 (用户视角: 命令坏了)。

        Returns:
            {
              "items": [{id,status,label,stale,title,task,turns,rows,last_activity,is_child}],
              "total_sessions": int,        # sessions 表总条数
              "total_running": int,         # running + active
              "total_with_content": int,    # 有消息行的会话数
              "stale_running": int,         # 全库"疑似已断的 running"条数 (供提示回收)
              "matched": int,               # 过完筛选 (含 terms) 的总条数 = 截断前
              "status_counts": {status: n},
            }
        """
        stats = self._db.message_stats()          # 一条 GROUP BY, 见 DB 层注释
        activity = self._db.session_activity()    # {id: max(updated_at, 最后消息时间)}
        # 2026-12-20: 传 project_id 则只看本项目的会话（老会话无标记仍可见）
        rows = self._db.list(include_archived=False, project_id=project_id)
        counts = self._db.status_counts()

        items: List[Dict[str, Any]] = []
        stale_total = 0
        for r in rows:
            sid = r.get("id") or ""
            n_rows, n_turns, _last_msg = (stats.get(sid) or (0, 0, ""))
            try:
                meta = json.loads(r.get("meta_json") or "{}") or {}
            except (ValueError, TypeError):
                meta = {}

            is_child = bool(r.get("parent_id") or meta.get("parent_id"))
            display_name = (meta.get("display_name") or "").strip()
            status = (r.get("status") or "")
            is_running = status.lower() in (THREAD_STATUS_RUNNING, THREAD_STATUS_ACTIVE)
            # 最后活动 = max(updated_at, 最后一条消息时间)。**不能**只看 updated_at:
            # record_message 不刷它, 只看它会把还在写消息的长任务当成僵尸。
            last_activity = activity.get(sid) or str(r.get("updated_at") or "")[:19]
            label, stale = describe_session_status(status, last_activity)
            if stale:
                stale_total += 1

            if is_child and not include_children:
                continue
            # 空壳 = 一条消息都没有、又不是用户显式建的对话线 (有 display_name)。
            # 排除空壳是因为生产库里有 781 条这种行 (启动失败/空跑), 混进来全是噪音;
            # 但用户自己 /switch --new 出来的空对话线必须显示, 否则刚建完就"找不到"。
            if n_rows == 0 and not include_empty and not display_name:
                continue
            if only_running and not is_running:
                continue

            title = (display_name or (meta.get("task_summary") or "").strip()
                     or (meta.get("task") or "").strip())
            task = (meta.get("task") or "").strip()
            # 关键词过滤 (**在截断之前**) —— 否则命中排在 limit 之后就"查不到"
            if terms:
                hay = f"{sid} {title} {task}".lower()
                if not all(str(t).lower() in hay for t in terms):
                    continue
            items.append({
                "id": sid,
                "status": status,
                "label": label,
                "stale": stale,
                "title": title,
                "task": task,
                "turns": n_turns,
                "rows": n_rows,
                "last_activity": last_activity,
                "is_child": is_child,
            })

        # C11 (2026-11-18, 10:32 用户现场): JSONL 账本里独有的会话并入列表。
        # C10 停了 agent 流水对 sessions 表的 upsert 后, 新 agent 会话 (urandom sid)
        # 只活在账本里 —— 旧列表口读 SQLite sessions 表, 用户跑完任务 /switch 看不到。
        # 账本是会话流水唯一真相源, 列表口必须合并 (spec ⑤ "所有读口 JSONL-only")。
        # 只读快照 (list_all_sessions 全量扫, O(总条目)); 失败静默不影响 SQLite 列表。
        _ledger_only = 0
        if not only_running:
            seen_ids = {it["id"] for it in items}
            for _lsid, _lrec in self._ledger_sessions().items():
                if _lsid in seen_ids or not _lrec.get("count"):
                    continue
                _ltask = (_lrec.get("task") or "").strip()
                _last = str(_lrec.get("last_ts") or "").replace("T", " ")[:19]
                _ltitle = (_ltask or _lsid)[:60]
                if terms:
                    _lhay = f"{_lsid} {_ltitle} {_ltask}".lower()
                    if not all(str(_t).lower() in _lhay for _t in terms):
                        continue
                items.append({
                    "id": _lsid,
                    "status": "ledger",
                    "label": "账本会话",
                    "stale": False,
                    "title": _ltitle,
                    "task": _ltask,
                    "turns": 0,
                    "rows": int(_lrec.get("count") or 0),
                    "last_activity": _last,
                    "is_child": False,
                    "ledger_only": True,
                })
                seen_ids.add(_lsid)
                _ledger_only += 1

        # 按"最后活动"排序后**再**截断 (不是拿 updated_at 的 SQL 序直接切):
        # 正在干活的长任务会立刻排到最前, 而不是被一行"启动时刻"钉在中间。
        items.sort(key=lambda it: it.get("last_activity") or "", reverse=True)
        matched = len(items)
        items = items[:limit]

        return {
            "items": items,
            "total_sessions": len(rows),
            "total_running": sum(
                n for s, n in counts.items()
                if (s or "").lower() in (THREAD_STATUS_RUNNING, THREAD_STATUS_ACTIVE)
            ),
            "total_with_content": len(stats),
            "stale_running": stale_total,
            "matched": matched,
            "ledger_only_sessions": _ledger_only,
            "status_counts": counts,
        }

    def _ledger_sessions(self) -> Dict[str, Dict[str, Any]]:
        """C11: JSONL 账本里的全部会话 (读口单一真相源; C10 停写 sessions 表后
        新 agent 会话只活在账本里)。失败静默返回空 —— 列表口必须能渲染 SQLite 部分。"""
        try:
            from core.memory.conversation_ledger import list_all_sessions
            return list_all_sessions()
        except Exception:
            return {}

    def resolve_session_id(self, token: str) -> Tuple[Optional[str], List[str]]:
        """把用户输入解析成会话 id: 完整 id 直接用; 否则按**前缀**找 (唯一才算)。

        为什么要 (2026-10-19): 列表提示一直写"用 /switch <id 前 4 位>", 但
        `switch_to` 只做精确匹配 → 前 4 位根本切不过去 (空头支票)。补上前缀解析:
        唯一命中即用; 多个命中返回候选 (调用方提示用户写长一点), 绝不猜。

        Returns:
            (解析出的 id 或 None, 候选列表)
        """
        t = (token or "").strip()
        if not t:
            return None, []
        if self._db.get_session_row(t):
            return t, []
        # C11: 账本会话兜底 —— C10 停写 sessions 表后, 新 agent 会话 (urandom sid)
        # 只在 JSONL 账本里。完整 id 命中直接切; 前缀唯一命中也切 (对齐"前几位"提示)。
        led = self._ledger_sessions()
        if led.get(t):
            return t, []
        led_prefix = [s for s in led if s.startswith(t)]
        if len(led_prefix) == 1:
            return led_prefix[0], []
        cands = self._db.find_session_ids(t)
        if len(cands) == 1:
            return cands[0], []
        if not cands:
            # 兜底: 子串匹配。列表对 ISO 时间戳 id 显示的是时间部分 (`12:38:41`),
            # 而那**不是前缀** —— 只做前缀扫的话, 屏幕上写着的 id 打进去切不动。
            cands = self._db.find_session_ids(t, substring=True)
            if len(cands) == 1:
                return cands[0], []
        if led_prefix:
            cands = list(cands) + [s for s in led_prefix if s not in cands]
        return None, cands

    def session_title(self, sid: str) -> str:
        """会话标题: display_name > task_summary > task 原文 (都为空则空串)。

        生产库实测 (2026-10-19): 最近 300 条会话里 297 条**没有** display_name
        (那是 /switch --new 建的对话线才有的), 真正的任务原文在 `meta.task` ——
        所以列表/切换提示必须回落到它, 否则满屏都是 8 位 id。
        """
        row = self._db.get_session_row(sid) or {}
        try:
            meta = json.loads(row.get("meta_json") or "{}") or {}
        except (ValueError, TypeError):
            meta = {}
        return ((meta.get("display_name") or meta.get("task_summary")
                 or meta.get("task") or "") or "").strip()

    def reclaim_stale(self, idle_minutes: int = _STALE_RUNNING_MIN) -> int:
        """把"陈旧 running"回写为 interrupted (幂等), 返回回收条数。

        为什么要 (2026-10-19): 进程被硬杀/硬超时打断/Ctrl-C 时走的是
        asyncio.CancelledError —— BaseException, `except Exception` 拦不住,
        会话行永远停在 running (生产库 376 条 running 里不少是这种僵尸)。
        这里给用户一个手动收拾的旋钮 (`/switch --prune`), 新会话启动时也会自动回收一次。
        """
        return self._db.reclaim_stale_running(idle_minutes, status=SESSION_STATUS_INTERRUPTED)

    def get_thread(self, thread_id: str) -> Optional[ConversationThread]:
        """获取单个对话线"""
        return self._get_or_load_thread(thread_id)

    # ── 删除/归档 ───────────────────────────────────────────────────────

    def archive_thread(self, thread_id: str) -> bool:
        """归档对话线 (软删除, 保留消息)"""
        if not self._get_or_load_thread(thread_id):
            return False

        self._db.lifecycle(thread_id, archive=True)
        thread = self._get_or_load_thread(thread_id)
        if thread:
            thread.status = THREAD_STATUS_ARCHIVED

        logger.info(f"Archived conversation thread: {thread_id}")
        return True

    def unarchive_thread(self, thread_id: str) -> bool:
        """取消归档 —— 归档的**反操作** (2026-10-19 补)。

        根因: 原先只有 `archive_thread`, 而 `db.lifecycle(archive=False)` 是个
        静默空操作 (老实现只在 True 时置位), 于是归档**有去无回** —— 一条线误归档
        后只能手工改库。现在 lifecycle 是三态的, 这里清标记 + 把状态复位成 active。

        幂等: 对没归档过的对话线调用也返回 True 且无副作用。
        """
        thread = self._get_or_load_thread(thread_id)
        if not thread:
            return False

        self._db.lifecycle(thread_id, archive=False)
        thread.status = THREAD_STATUS_ACTIVE        # 缓存的同一个对象, 就地复位

        logger.info(f"Unarchived conversation thread: {thread_id}")
        return True

    def delete_thread(self, thread_id: str, cascade_messages: bool = False) -> bool:
        """硬删除对话线及其消息

        Args:
            cascade_messages: True = 连 messages 表里的行一起删。
                **推荐 True**: session 行删掉后, 那些消息行再没有任何 CLI 路径能
                读到 (对话线已从列表消失), 留着纯是孤儿。

        (2026-10-19, 真 CLI 冒烟发现) 原先这里把 `cascade_messages` 直接传给了
        `db.delete()` —— 而那个形参其实是 `cascade_children`(只删子**会话**),
        于是**一条消息都没删过**。现在改走 `db.delete_messages()`。
        """
        if not self._get_or_load_thread(thread_id):
            return False

        self._db.delete(thread_id, False)
        if cascade_messages:
            self._db.delete_messages(thread_id)
        if thread_id in self._threads_cache:
            del self._threads_cache[thread_id]
        if self._active_thread_id == thread_id:
            self._active_thread_id = None

        logger.info(f"Deleted conversation thread: {thread_id} (cascade_messages={cascade_messages})")
        return True

    def _touch_thread(self, thread_id: str) -> None:
        """刷新对话线的 last_active_at"""
        now = datetime.now().isoformat(timespec="seconds")
        row = self._db.get_session_row(thread_id)
        if row:
            meta = json.loads(row.get("meta_json") or "{}")
            meta["last_active_ts"] = now
            self._db.upsert(thread_id, status=row.get("status") or THREAD_STATUS_ACTIVE, meta=meta)

    def _get_or_load_thread(self, thread_id: str) -> Optional[ConversationThread]:
        """从缓存或 DB 加载对话线"""
        # 先查缓存
        thread = self._threads_cache.get(thread_id)
        if thread:
            return thread

        # 再查 DB
        row = self._db.get_session_row(thread_id)
        if not row:
            # C11: 账本独有会话 (C10 停写 sessions 表后, 新 agent sid 不在 DB)。
            # 合成一个**纯内存**线程返回 — 不 upsert sessions 表 (C10 红线: 不复活
            # 停写的 upsert), 历史由调用方的 C2 JSONL-first 视图 (load_session_view)
            # 从账本加载。_touch_thread 只刷已有行, 对这里天然是 no-op。
            _rec = self._ledger_sessions().get(thread_id)
            if _rec:
                thread = ConversationThread(
                    thread_id=thread_id,
                    display_name="",
                    status="complete",
                    task_summary=(str(_rec.get("task") or "")[:80]),
                    last_active_at=str(_rec.get("last_ts") or "").replace("T", " ")[:19],
                    message_count=int(_rec.get("count") or 0),
                )
                self._threads_cache[thread_id] = thread
                return thread
            return None

        # 构建对象 + 缓存
        thread = ConversationThread.from_db_row(row)
        self._threads_cache[thread_id] = thread
        return thread


# ── 单例工厂函数 ─────────────────────────────────────────────────────────────

def get_thread_manager() -> ConversationThreadManager:
    """获取对话线管理器单例"""
    return ConversationThreadManager.get_instance()


# ── 工具函数 ───────────────────────────────────────────────────────────────────

def session_transcript(
    thread_id: str,
    limit: int = 10,
    db: Optional[StandardSessionDB] = None,
) -> List[Dict[str, Any]]:
    """取**给人看**的最近对话流水 —— 切进旧会话时把"上次到底聊了什么/干了什么"铺出来。

    与 `load_thread_messages` 分工不同 (2026-10-20, 用户反馈后拆开):

    | | 干什么 | 取舍 |
    |---|---|---|
    | `load_thread_messages` | **喂模型** (填 cli.chat_history) | 只留 user/assistant; 工具流水是噪音, 一律丢 |
    | `session_transcript` | **给人看** (屏幕上铺历史) | 连工具调用一起, 但每条压成一行 (`⚙ fetch_url ✓`) |

    为什么必须有后者: 一个 10 行的会话里 8 行是工具流水, 只打印"加载历史 2 条"
    会让用户**屏幕上一条对话都看不到**, 以为切换没生效 (对标 OpenCode 切会话会把
    历史渲染出来)。

    返回 (旧 → 新; 每条都是**单行**文本):
        [{role, tool_name, success, text, created_at}, ...]
    """
    if db is None:
        db = get_thread_manager()._db
    if not db.get_session_row(thread_id):
        return []

    def _one_line(s: str, cap: int = 160) -> str:
        s = " ".join((s or "").split())
        return s[:cap] + ("…" if len(s) > cap else "")

    # 从最新往回翻, 攒够 limit 条"可显示"的行 (工具行也算, 所以一轮基本就够)
    total = db.count_messages(thread_id)
    newest_first: List[Dict[str, Any]] = []
    offset = total
    prev_assistant = None
    while offset > 0 and len(newest_first) < limit:
        chunk = max(limit - len(newest_first), 10)
        start = max(0, offset - chunk)
        rows = db.get_messages(thread_id, limit=offset - start, offset=start)
        if not rows:
            break
        for r in reversed(rows):
            role = (r.get("role") or "").strip()
            content = r.get("content") or ""
            tool_data = r.get("tool_data")

            if role == "tool":
                name, ok, args = "", None, ""
                if tool_data:
                    try:
                        td = json.loads(tool_data) if isinstance(tool_data, str) else tool_data
                        if isinstance(td, dict):
                            if td.get("result_row"):
                                continue          # "结果行"是 assistant 的副本, 不是工具调用
                            name = str(td.get("tool_name") or "")
                            ok = td.get("success")
                            args = str(td.get("args") or "")
                    except (ValueError, TypeError):
                        pass
                text = f"{name or '工具'}" + ("" if ok is None else (" ✓" if ok else " ✗"))
                if args:
                    text += f"  {args}"
                newest_first.append({"role": "tool", "tool_name": name or "工具",
                                     "success": ok, "text": _one_line(text),
                                     "created_at": r.get("created_at")})
                continue

            if role not in _HISTORY_ROLES:
                continue

            text = _extract_history_text(content)
            if not text:
                continue                          # JSON dump / [LLM_MOCK] 占位
            if role == "assistant":
                if text == prev_assistant:
                    continue                      # 双胞胎 (结果行副本)
                prev_assistant = text
            newest_first.append({"role": role, "tool_name": "", "success": None,
                                 "text": _one_line(text), "created_at": r.get("created_at")})
        offset = start

    newest_first = newest_first[:limit]
    newest_first.reverse()
    return newest_first


def recent_tool_actions(
    thread_id: str,
    limit: int = 20,
    db: Optional[StandardSessionDB] = None,
) -> List[str]:
    """取最近 N 条**工具动作**的一行摘要 (旧 → 新)。

    为什么要 (2026-10-20 真机实测): `/switch` 切进一个被打断的分析任务, 说"继续",
    模型只拿到 user/assistant 两条"人话" —— 而被打断的会话往往连 assistant 都没有,
    于是它把已经跑过的 ls / read_file 全部重跑一遍, 等于从头重做。工具流水本来就在
    库里 (`session_transcript` 早就把它压成一行了), 这里只是把它抽出来**喂给模型**,
    而不只是给人看。

    复用 `session_transcript` 的压缩逻辑 (含"结果行副本"去重), 不另写一套。
    """
    rows = session_transcript(thread_id, limit=max(limit * 3, 30), db=db)
    acts = [r.get("text") or "" for r in rows if r.get("role") == "tool"]
    return [a for a in acts if a][-limit:]


def load_thread_messages(
    thread_id: str,
    limit: int = 200,
    db: Optional[StandardSessionDB] = None,
    *,
    tail: bool = False,
    sanitize: bool = True,
) -> List[Dict]:
    """加载对话线的消息历史 (用于填充 cli.chat_history)

    Args:
        thread_id: 对话线 ID
        limit: 最大加载条数
        db: 可选的 StandardSessionDB 实例（测试隔离用；默认用单例）
        tail: False(默认) = 取**最早**的 N 条 (原语义, 兼容旧调用);
              True = 取**最近**的 N 条 (切回旧对话线该用这个 —— 否则长会话
              切回来看到的是陈年开头。原先调用方要自己 count+offset, 现在内置)
        sanitize: True(默认) = 只留"人话"行 (见文件头"历史回灌清洗")；
                  False = 原样返回全部流水行 (只有诊断/回归对比时才该用)

    Returns:
        消息列表 [{role, content, tool_data, created_at, seq}, ...]
    """
    if db is None:
        mgr = get_thread_manager()
        db = mgr._db
    if not db.get_session_row(thread_id):
        return []

    limit = int(limit)

    def _convert(rows: List[Dict]) -> List[Dict]:
        """原始行 → 可回灌 dict (顺序不变; 就地清洗 + 去双胞胎)"""
        out: List[Dict] = []
        prev_assistant = None
        for r in rows:
            role = r["role"]
            content = r["content"]

            if sanitize:
                if role not in _HISTORY_ROLES:
                    continue                     # tool 流水行: 不是对话历史
                if role == "assistant":
                    content = _extract_history_text(content)
                    if not content or content == prev_assistant:
                        continue                 # JSON dump / 占位 / 双胞胎行
                    prev_assistant = content

            out.append({
                "role": role,
                "content": content,
                "tool_data": r.get("tool_data"),
                "created_at": r.get("created_at"),
                "seq": r.get("seq"),
            })
        return out

    if not tail:
        return _convert(db.get_messages(thread_id, limit=limit))

    # tail=True: 从最新往回翻, 攒够 limit 条**过筛后**的消息为止 (或翻到头)。
    # 为什么不能直接 offset = count_messages - limit: 那个 offset 按**原始行**算,
    # 而尾部常常堆着一大段 tool 流水 / JSON dump —— 直接切尾会一条人话都切不到。
    total = db.count_messages(thread_id)
    newest_first: List[Dict] = []                # 新 → 旧
    offset = total
    while offset > 0 and len(newest_first) < limit:
        chunk = max(limit - len(newest_first), 20)
        start = max(0, offset - chunk)
        rows = db.get_messages(thread_id, limit=offset - start, offset=start)
        if not rows:
            break
        newest_first.extend(_convert(list(reversed(rows))))
        offset = start

    del newest_first[limit:]                     # 只留最新 limit 条
    newest_first.reverse()                       # → 旧 → 新 (给模型/展示用)
    return newest_first


def load_session_view(
    session_id: str,
    limit: int = 200,
    user_id: str = "default_user",
) -> List[Dict]:
    """C2 / JSONL 单一真相源：/switch 接收口先读 JSONL，空了才落 SQLite。

    从 JSONL 账本读某会话的全事件流，清洗成「人话」对话历史
    [{role, content}]，供 /switch 回灌 cli.chat_history。清洗口径镜像
    load_thread_messages._convert：只留 user/assistant（_HISTORY_ROLES），
    assistant 走 _extract_history_text 丢 LLM_MOCK / JSON dump 残片，
    并去连续重复 assistant（双胞胎行）。

    该会话在 JSONL 里没有条目（老会话；backfill 已 C10 退役）时返回 []，
    调用方据此回落 SQLite 兜底（load_thread_messages）。
    """
    try:
        from core.memory.conversation_ledger import session_entries
        entries = session_entries(session_id, user_id or "default_user")
    except Exception:
        return []
    if not entries:
        return []

    out: List[Dict] = []
    prev_assistant = None
    for e in entries:  # 旧 → 新（session_entries 默认时间正序）
        role = str(e.get("role", ""))
        if role not in _HISTORY_ROLES:
            continue                      # tool / system / llm_round: 非对话历史
        content = e.get("content", "")
        if role == "assistant":
            content = _extract_history_text(str(content))
            if not content or content == prev_assistant:
                continue                 # JSON dump / 占位 / 双胞胎行
            prev_assistant = content
        content = str(content or "").strip()
        if not content:
            continue
        out.append({"role": role, "content": content, "created_at": e.get("ts")})

    if limit and len(out) > limit:
        out = out[-limit:]               # 取最近 limit 条（镜像 tail=True 语义）
    return out
