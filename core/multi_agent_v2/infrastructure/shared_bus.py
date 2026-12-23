"""
SharedBus — 统一消息总线

职责：
1. 消息通信：publish/subscribe/direct 三种模式
2. Agent 间协调：任务完成通知、结果协商

合并了原有的 GlobalContextCenter（只保留数据）和 communication_center。
"""

import asyncio
import logging
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Set

logger = logging.getLogger(__name__)


class MessageType(Enum):
    """消息类型"""
    TASK_ASSIGNED = "task_assigned"
    TASK_STARTED = "task_started"
    TASK_PROGRESS = "task_progress"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    AGENT_MESSAGE = "agent_message"
    AGENT_BROADCAST = "agent_broadcast"
    RESULT_PROPOSAL = "result_proposal"  # Agent发起结果协商
    REFLECTION_RESULT = "reflection_result"


@dataclass
class Message:
    """总线消息"""
    message_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    type: MessageType = MessageType.AGENT_MESSAGE
    sender: str = ""
    receiver: str = ""  # 空字符串表示广播
    topic: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)


class SharedBus:
    """共享总线 — 全局单例

    三大能力：
    1. 消息通信（publish/subscribe/direct）
    2. Agent 协调（任务通知）
    3. 共享知识存储（跨 Agent 知识沉淀）
    """

    def __init__(self):
        # 订阅表: topic -> set of callback refs
        self._subscriptions: Dict[str, Set[Callable]] = defaultdict(set)
        # 直接消息队列: receiver_id -> list of Message
        self._direct_queues: Dict[str, asyncio.Queue] = {}
        # 锁
        self._lock = asyncio.Lock()
        # ── 共享知识存储（跨 Agent 知识沉淀）──
        self._knowledge_store: Dict[str, Any] = {}
        self._knowledge_tags: Dict[str, Set[str]] = defaultdict(set)
        self._knowledge_meta: Dict[str, Dict] = {}
        # ── 结构化操作账本 (T1 2026-11-05: 查询工具 query_peers 的数据底座) ──
        # 有界 deque — 满 2000 条自动挤掉最旧, 内存不单调增; cleanup_old_knowledge
        # 只管知识条目, 账本靠自身上界收敛, 无需额外清理。
        # 追加锁独立于 asyncio._lock: record_op 来自工具成功路径 (可能在 worker
        # 线程), 不能拿 asyncio 锁 (无 loop 会炸)。纯内存, 无任何磁盘 I/O。
        self._op_ledger: deque = deque(maxlen=2000)
        self._op_ledger_lock = threading.Lock()

    # ─── 消息通信 ───────────────────────────────────────────

    async def publish(self, topic: str, message: Message) -> None:
        """发布消息到主题 — 所有订阅者收到（支持通配符订阅）

        .. deprecated::
            publish/subscribe 在 V2 中无调用者，已被 store_knowledge/search_knowledge 替代。
            将在未来版本移除。
        """
        import warnings
        warnings.warn(
            "SharedBus.publish 已废弃，使用 store_knowledge/search_knowledge 替代",
            DeprecationWarning, stacklevel=2,
        )
        async with self._lock:
            # 获取精确匹配的订阅者
            callbacks = self._subscriptions.get(topic, set()).copy()
            
            # 查找通配符匹配的订阅者（支持 * 通配符）
            for subscribed_topic in self._subscriptions:
                if subscribed_topic != topic and self._matches_wildcard(subscribed_topic, topic):
                    callbacks.update(self._subscriptions[subscribed_topic])
        
        for cb in callbacks:
            try:
                if asyncio.iscoroutinefunction(cb):
                    await cb(message)
                else:
                    cb(message)
            except Exception as e:
                logger.warning(f"SharedBus 订阅者回调失败: {e}")
    
    def _matches_wildcard(self, pattern: str, topic: str) -> bool:
        """检查主题是否匹配通配符模式

        支持的通配符:
        - * 匹配任意字符序列（含 :）

        示例:
        - agent:*:reflect 匹配 agent:abc123:reflect
        - *:reflect 匹配 agent:abc:reflect, task:123:reflect
        """
        import re
        regex = re.escape(pattern).replace(r'\*', '.*')
        return bool(re.fullmatch(regex, topic))

    async def subscribe(self, topic: str, callback: Callable) -> None:
        """订阅主题

        .. deprecated::
            publish/subscribe 在 V2 中无调用者，已被 store_knowledge/search_knowledge 替代。
            将在未来版本移除。
        """
        import warnings
        warnings.warn(
            "SharedBus.subscribe 已废弃，使用 store_knowledge/search_knowledge 替代",
            DeprecationWarning, stacklevel=2,
        )
        async with self._lock:
            self._subscriptions[topic].add(callback)

    async def unsubscribe(self, topic: str, callback: Callable) -> None:
        """取消订阅"""
        async with self._lock:
            self._subscriptions[topic].discard(callback)

    async def send_direct(self, receiver: str, message: Message) -> None:
        """发送直接消息 — 接收者从自己的队列消费"""
        async with self._lock:
            if receiver not in self._direct_queues:
                self._direct_queues[receiver] = asyncio.Queue(maxsize=1000)
            queue = self._direct_queues[receiver]
        await queue.put(message)

    async def receive_direct(self, agent_id: str, timeout: float = 5.0) -> Optional[Message]:
        """消费直接消息（非阻塞）"""
        async with self._lock:
            queue = self._direct_queues.get(agent_id)
        if queue is None:
            return None
        try:
            return await asyncio.wait_for(queue.get(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    # ─── 共享知识存储 ──────────────────────────────────────────

    async def store_knowledge(self, key: str, data: Any,
                              tags: Optional[Set[str]] = None,
                              source: str = "",
                              summary: str = "") -> None:
        """存储共享知识 — 供其他 Agent 查询使用

        Args:
            key: 知识键名（如 "search:百度热搜"、"analysis:数据摘要"）
            data: 知识数据
            tags: 标签集合，用于分类检索（如 {"search", "hot"}）
            source: 来源 Agent ID
            summary: 知识摘要（用于快速预览）
        """
        async with self._lock:
            self._knowledge_store[key] = data
            if tags:
                self._knowledge_tags[key] = tags
            self._knowledge_meta[key] = {
                "source": source,
                "summary": summary or str(data)[:200],
                "timestamp": time.time(),
                "updated_at": time.time(),
            }
        logger.debug(f"SharedBus 知识已存储: {key} (tags={tags or 'none'})")

    async def cleanup_old_knowledge(self, max_age: float = 1800) -> int:
        """清理超过 max_age 秒的知识条目（默认30分钟）"""
        now = time.time()
        to_remove = []
        async with self._lock:
            for key, meta in self._knowledge_meta.items():
                updated = meta.get("updated_at", 0)
                if now - updated > max_age:
                    to_remove.append(key)
            for key in to_remove:
                self._knowledge_store.pop(key, None)
                self._knowledge_tags.pop(key, None)
                self._knowledge_meta.pop(key, None)
        if to_remove:
            logger.info(f"SharedBus 清理了 {len(to_remove)} 条过期知识")
        return len(to_remove)

    async def get_knowledge(self, key: str) -> Optional[Any]:
        """获取指定键名的共享知识"""
        async with self._lock:
            return self._knowledge_store.get(key)

    async def search_knowledge(self, tag: str) -> Dict[str, Any]:
        """按标签搜索共享知识 — 返回所有匹配的知识"""
        result = {}
        async with self._lock:
            for key, tags in self._knowledge_tags.items():
                if tag in tags:
                    result[key] = {
                        "data": self._knowledge_store.get(key),
                        "meta": self._knowledge_meta.get(key, {}),
                    }
        return result

    async def list_knowledge(self) -> Dict[str, Dict]:
        """列出所有共享知识及元信息"""
        async with self._lock:
            return {
                k: {
                    "summary": self._knowledge_meta.get(k, {}).get("summary", ""),
                    "tags": list(self._knowledge_tags.get(k, set())),
                    "source": self._knowledge_meta.get(k, {}).get("source", ""),
                    "updated_at": self._knowledge_meta.get(k, {}).get("updated_at", 0),
                }
                for k in self._knowledge_store
            }

    async def clear_knowledge(self) -> None:
        """清空所有共享知识（任务完成后调用）"""
        async with self._lock:
            self._knowledge_store.clear()
            self._knowledge_tags.clear()
            self._knowledge_meta.clear()
        logger.info("SharedBus 共享知识已清空")

    # ─── 结构化操作账本 (T1: agent 操作账本 — 查询工具的数据底座) ─────────

    def record_op(self, agent_id: str, node_label: str, role: str, op: str,
                  target: str, exposed: Optional[List[str]], ok: bool,
                  ts: Optional[float] = None) -> None:
        """追加一条操作账本条目（同步、线程安全、纯内存）。

        编排会话里 agent 的成功操作 (write_file / edit_file / shell 写 / 暴露接口)
        由工具层在成功路径调用；非编排场景 (主代理/子代理 spawn) 不调用。

        Args:
            agent_id: 操作者 (编排节点 agent 的 id, 如 ex_xxxx)
            node_label: 编排节点标签 (orchestrator._execute_agent 的 label)
            role: 角色 (coder/analyst/... 或空)
            op: 操作类型 ("write_file" / "edit_file" / "shell")
            target: 操作对象 (文件路径 / shell 命令), 落账前截断到 200 字符
            exposed: 该操作暴露的全局/接口名列表 (如 ["Game"]), 上限 20 个
            ok: 是否成功 (工具层只在成功路径入账, 恒 True; 字段保留给未来扩展)
            ts: 时间戳 (缺省 time.time())
        """
        entry = {
            "agent_id": str(agent_id or ""),
            "node_label": str(node_label or ""),
            "role": str(role or ""),
            "op": str(op or ""),
            # 紧凑条目: target 截断 + exposed 限量, 不含全量大正文 (token 有界)
            "target": str(target or "")[:200],
            "exposed": [str(x) for x in (exposed or [])][:20],
            "ok": bool(ok),
            "ts": float(ts) if ts is not None else time.time(),
        }
        with self._op_ledger_lock:
            self._op_ledger.append(entry)

    def query_ledger(self, agent_id: Optional[str] = None,
                    node_label: Optional[str] = None,
                    op: Optional[str] = None,
                    since_ts: Optional[float] = None,
                    limit: int = 50) -> List[Dict[str, Any]]:
        """按条件查询操作账本 — 过滤 + 限量, 返回紧凑条目列表 (按时间顺序)。

        所有参数可选: 不传 = 不过滤; 传了 = 精确匹配 (agent_id/node_label/op),
        since_ts 为「只返回 ts >= since_ts」。limit 默认 50, 保证返回 token 有界。
        """
        with self._op_ledger_lock:
            items = list(self._op_ledger)  # 锁内快照, 锁外过滤 (过滤是纯读)
        out: List[Dict[str, Any]] = []
        for e in items:
            if agent_id and e["agent_id"] != agent_id:
                continue
            if node_label and e["node_label"] != node_label:
                continue
            if op and e["op"] != op:
                continue
            if since_ts is not None and e["ts"] < since_ts:
                continue
            out.append(e)
            if len(out) >= limit:
                break
        return out

    def clear_op_ledger(self) -> None:
        """清空操作账本（测试隔离 / 新 run 边界调用）"""
        with self._op_ledger_lock:
            self._op_ledger.clear()

    # 全局单例
_shared_bus: Optional[SharedBus] = None


def get_shared_bus() -> SharedBus:
    """获取全局 SharedBus 实例"""
    global _shared_bus
    if _shared_bus is None:
        _shared_bus = SharedBus()
    return _shared_bus
