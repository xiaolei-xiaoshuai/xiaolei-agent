"""子代理 mailbox — 轻量信箱 + 投递语义 (对齐 codex MessageDeliveryMode)。

方案①/③: 子代理"发射后不管"无法追加指令/相互协作。本模块提供:
  - Mailbox: 每个 SubagentSession 挂一个 (in-memory, 会话级, 非跨进程)。
  - 两种投递语义 (对齐 codex delivery.rs MessageDeliveryMode):
      QUEUE_ONLY (≈QueueOnly): 入队不唤醒, 子代理当前轮结束后统一 drain。
      TRIGGER    (≈TriggerTurn): idle 立即唤醒新轮; running 在消息边界投递。
        本实现: TRIGGER 用 set_trigger() 立即唤醒 (不等 run_react 完成),
        对齐 codex "running 消息边界投递" — 小雷版 ReAct 消息边界即"轮末",
        但子代理是后台 asyncio task, 主代理发 followup 时子代理可能正跑,
        立即唤醒是安全的 (set 幂等, 不中断 LLM 调用)。
  - 禁止 target 主代理 (root): followup 只能发给"已 spawn 的子代理 session",
    不能发给调用它的主代理 session (对齐 codex delivery.rs:88-95 "root 不可 target")。

红线 (对齐 AGENTS.md):
  - mailbox 是纯观测/协作通道, 不改变 run_react 的任何 exit_reason 赋值/守卫。
  - 子代理收尾时 drain_mailbox() 读取追加指令并入下一轮任务描述 (若仍在跑) 或
    作为"后续任务"提示 (若已完成, 由调用方决定是否续跑)。
"""
from collections import deque
from typing import Deque, Optional
import asyncio


# 投递语义常量 (对齐 codex MessageDeliveryMode)
class DeliveryMode:
    QUEUE_ONLY = "queue_only"   # 入队不唤醒
    TRIGGER = "trigger"        # idle 唤醒 / running 消息边界投递


class InterAgentMessage:
    """子代理间消息 (mailbox 内的单元)。"""
    __slots__ = ("author_session", "content", "kind")

    def __init__(self, author_session: str, content: str, kind: str = "message"):
        self.author_session = author_session  # 发送方 session_id
        self.content = content
        self.kind = kind  # "message" / "new_task" / "completed" / "error" / "interrupt" / "btw" (2026-11-17 会话中插话旁路)

    def __repr__(self):
        return f"<{self.kind} from {self.author_session[:8]}: {self.content[:60]!r}>"


class MailboxHit(str):
    """wait_mailbox_update 的命中条目 — 本身仍是 sid 字符串 (向后兼容
    `sid in hit` / `hit == []` / `hit[:8]` 拼接), 额外带 `.kind` = 该 mailbox
    最近一条消息的 kind ("completed" / "error" / "message" / "trigger"),
    供 wait_agent 区分"子代理已完成" vs "仅有人插了句话"。

    根因 (2026-10-12): 命中列表原来只有裸 sid, wait_agent 只能说"有动静",
    分不清"子代理已完成" vs "仅有人插了句话" — 这里把 state 提示挂在命中条目上。
    """
    __slots__ = ("kind",)

    def __new__(cls, sid: str, kind: str = ""):
        obj = super().__new__(cls, sid)
        obj.kind = kind or ""
        return obj

    def __repr__(self):
        return f"<hit {str(self)[:8]} kind={self.kind or '?'}>"


class Mailbox:
    """单个子代理的信箱 (in-memory, 会话级)。

    对齐 codex mailbox: Deque[InterAgentMessage] + 可选 Trigger 事件。
    线程安全靠 GIL (主循环单事件循环内使用, 无跨线程并发)。
    """

    def __init__(self):
        self._queue: Deque[InterAgentMessage] = deque()
        self._trigger: Optional[asyncio.Event] = None
        self._trigger_fired = False

    # ── 写入侧 (followup_task 调用) ───────────────────────

    def enqueue(self, msg: InterAgentMessage, mode: str = DeliveryMode.QUEUE_ONLY):
        """入队。mode=TRIGGER 时 set 唤醒事件 (idle 立即唤醒)。"""
        self._queue.append(msg)
        if mode == DeliveryMode.TRIGGER:
            self._set_trigger()

    def _set_trigger(self):
        loop = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and loop.is_running():
            if self._trigger is None:
                self._trigger = asyncio.Event()
            self._trigger.set()

    # ── 唤醒侧 (子代理收尾/下一轮前调用) ─────────────────

    async def wait_trigger(self, timeout: float = 0.0) -> bool:
        """等待 TRIGGER 唤醒事件。timeout=0 → 非阻塞查一次。

        返回 True 表示有 TRIGGER 唤醒 (需在消息边界消费); False 表示超时/无唤醒。
        """
        if self._trigger is None:
            return False
        if not self._trigger.is_set():
            if timeout > 0:
                try:
                    await asyncio.wait_for(self._trigger.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    return False
            else:
                return False
        self._trigger.clear()
        self._trigger_fired = True
        return True

    async def wait_update(self, timeout: float = 0.0) -> bool:
        """等待"任意 mailbox 更新"——TRIGGER 事件 set 或队列变非空 (对齐 codex wait_agent 语义)。

        与 wait_trigger 区别:
          - wait_trigger: 只等 TRIGGER set (idle 唤醒场景)。
          - wait_update: TRIGGER set **或** 队列非空 即返回 (主代理 wait_agent 用:
            "任意子代理有动静就醒", 动静=收到消息/enqueue, 不一定需要 idle 唤醒)。

        timeout>0 时阻塞等待; 超时回 False (调用方自己决定回摘要还是继续等)。
        返回 True 表示命中 (有更新), 命中后**不清空队列** (drain 由调用方/子代理收尾决定)。
        """
        # 快路径: 已有队列或已 set → 立即命中
        if self._queue or (self._trigger is not None and self._trigger.is_set()):
            return True
        if timeout <= 0:
            return False
        # 慢路径: 等 TRIGGER 事件 set (enqueue TRIGGER 会 set; 队列变非空也经由 enqueue 触发)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None or loop is not asyncio.get_running_loop():
            return False
        if self._trigger is None:
            self._trigger = asyncio.Event()
        _prev = self._trigger
        # 用 wait_for 包一个"轮询队列 + 等事件"的协程, 命中即返回 (不清 trigger, 保留 fire 状态给 drain 语义)
        async def _waiter():
            while True:
                if self._queue:
                    return
                try:
                    await asyncio.wait_for(_prev.wait(), timeout=0.05)
                    return
                except asyncio.TimeoutError:
                    continue
        try:
            await asyncio.wait_for(_waiter(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False

    @property
    def trigger_fired(self) -> bool:
        """最近一次 wait_trigger 是否命中 (供调用方判断"是否被 followup 唤醒")。"""
        return self._trigger_fired

    def clear_trigger(self):
        self._trigger_fired = False
        if self._trigger is not None:
            self._trigger.clear()

    # ── 读取侧 (子代理收尾 drain) ─────────────────────────

    def drain(self) -> list:
        """取走全部消息并清空 (子代理收尾/下一轮前调用)。"""
        out = list(self._queue)
        self._queue.clear()
        return out

    def drain_btw(self) -> list:
        """P2 (2026-11-17): 只取走 kind="btw" 的消息 (插话旁路), 其余保留。

        子代理 ReAct 轮末调用 — 把用户插话作为只读观察附下轮 system,
        不置 ctx.interrupted、不翻 success (区别于 interrupt)。
        """
        out = [m for m in self._queue if m.kind == "btw"]
        self._queue = [m for m in self._queue if m.kind != "btw"]
        return out

    @property
    def depth(self) -> int:
        return len(self._queue)

    def peek(self) -> Optional[InterAgentMessage]:
        return self._queue[0] if self._queue else None


# ════════════════════════════════════════════════════════════════
# 全局信箱注册表 (session_id → Mailbox)
# ════════════════════════════════════════════════════════════════

_mailboxes: dict = {}

# 终态影子 — release_mailbox 在 drain 前记下最后一条消息的 kind
# (spawn._bg_run 在 release 前 enqueue 的 kind="completed"/"error" 即靠它,
# 让已 release 的 sid 对在途 wait_agent 仍可见, 不被误判成"一直没动")。
# 只留影子不存 mailbox 本体 (本体已 pop 防泄漏); FIFO 淘汰上限防无界膨胀。
_released_state: dict = {}
_RELEASED_STATE_MAX = 256


def get_mailbox(session_id: str) -> Mailbox:
    """取/建某 session 的 mailbox (幂等)。"""
    mb = _mailboxes.get(session_id)
    if mb is None:
        mb = Mailbox()
        _mailboxes[session_id] = mb
    return mb


def peek_mailbox(session_id: str) -> Optional[Mailbox]:
    """只读取已有 mailbox, 不存在返回 None — 不凭空重建 (防已 release 的 sid 泄漏)。

    spawn.wait_agent 拼摘要时用: 已 release 的 sid 若走 get_mailbox 会重建空 mailbox
    留在 _mailboxes 里 (内存泄漏 + 被 live_mailboxes 误判为在跑), peek 只读不建。"""
    return _mailboxes.get(session_id)


def release_mailbox(session_id: str):
    """子代理终态后释放 mailbox (防泄漏)。"""
    mb = _mailboxes.pop(session_id, None)
    # 清理: 清空队列, 防止悬挂的 TRIGGER 事件 (GC 前 detach)
    if mb is not None:
        # drain 之前先留终态影子 — _bg_run 在本函数前 enqueue 的
        # kind="completed"/"error" 就是靠它对在途 waiter 可见。
        if mb._queue:
            _released_state[session_id] = mb._queue[-1].kind
            while len(_released_state) > _RELEASED_STATE_MAX:
                _released_state.pop(next(iter(_released_state)))
        mb.drain()


def live_mailboxes() -> list:
    """当前活跃的 session_id 列表 (供 list_agents 过滤"谁有 mailbox")。"""
    return list(_mailboxes.keys())


def is_mailbox_session(session_id: str) -> bool:
    """该 session 是否挂了 mailbox (后台子代理才有; 同步 task 子代理无)。

    2026-11-20 (方案动作 4): 口径含 **standby 在架节点保留的 mailbox** ——
    节点结束进 standby 架时 orchestrator._standby_release 调 get_mailbox(sid)
    登记/保留, 终态回收 (gc/溢出/claim) 才 release_mailbox。故「任务成功或
    可回炉失败的 DAG 节点」在架期间同样返回 True, followup_task/wait_agent
    可直接向其投信 (唤醒时消费)。判定本身不变 (看 _mailboxes 键)。
    """
    return session_id in _mailboxes


async def wait_mailbox_update(
    session_ids: list,
    timeout: float,
) -> "tuple[list, list]":
    """监听"任意指定 session 的 mailbox 更新", 任一命中或超时即返回 (命中列表, 未动列表)。

    对齐 codex wait_agent "任意 live agent 的 mailbox 更新" 语义 (wait.rs 不带 targets):
      - session_ids: 要监听的 session_id 列表 (通常 = 主代理当前 spawn 的全部后台子代理)。
      - timeout: 最长等待秒数; **任一** mailbox 有更新 (queue 非空或 trigger set) 即提前返回。
      - 返回 (hit, timed_out):
          hit       = 本轮有动静的 sid (可能多个)
          timed_out = 到点仍未动的 sid (全未命中时 = 全部; 有命中提前返回时 = 剩余的)
        主代理据此回"谁有动静 + 各自 phase/exit_reason"摘要 (摘要拼装由 spawn.wait_agent 做, 本层只报命中)。

    语义"任一有动静就醒" (非"等全部"), 故**首轮有任一命中即返回**, 不继续等剩余的
    — 这正是 wait_agent 的核心: 派了一堆, 先好的那个有动静就回, 不堵死其它。
    实现: 单事件循环内, 轮询各 mailbox 队列 (轻量, 无锁 — GIL 保证 deque 原子读),
    轮询间隔 0.1s 兼顾响应与 CPU。
    """
    import time as _t
    deadline = _t.monotonic() + timeout
    _POLL = 0.1
    while _t.monotonic() < deadline:
        hit: list = []
        timed_out: list = []
        for sid in session_ids:
            mb = _mailboxes.get(sid)
            if mb is None:
                # 已 release 的 sid: 若留有终态影子 (completed/error) 也命中, 带该 kind
                _kind = _released_state.get(sid)
                if _kind:
                    hit.append(MailboxHit(sid, _kind))
                else:
                    timed_out.append(sid)
                continue
            # 命中条件: 队列非空 或 TRIGGER set (followup/interrupt enqueue 会 set)
            if mb._queue or (mb._trigger is not None and mb._trigger.is_set()):
                _kind = mb._queue[-1].kind if mb._queue else ""
                hit.append(MailboxHit(sid, _kind))
            else:
                timed_out.append(sid)
        # 任一命中 → 立即返回 (对齐 "任意有动静就醒", 不继续等剩余)
        if hit:
            return hit, timed_out
        await asyncio.sleep(_POLL)
    # 全超时: 没人有动静 — timed_out 也带终态影子 kind (供 wait_agent 区分"已完成" vs "没派")
    _final_timed: list = []
    for sid in session_ids:
        _k = _released_state.get(sid)
        _final_timed.append(MailboxHit(sid, _k) if _k else sid)
    return [], _final_timed


def enqueue_btw(session_id: str, question: str) -> bool:
    """P2 (2026-11-17): 把用户插话 (btw) 入子代理 mailbox — QUEUE_ONLY 不唤醒。

    语义 (与 interrupt_agent 对称):
      - kind="btw", DeliveryMode.QUEUE_ONLY → 子代理 ReAct 轮末 drain 时作为
        **只读观察**附下轮 system, 不置 ctx.interrupted、不翻 success。
      - 插话是"顺带看"不是"继续跑/停下" — 与 interrupt 的"停"区分。
      - 非 mailbox session (主代理 root / 未知 sid) → 返回 False (不静默吞, 同 interrupt 红线)。

    返回: 入队成功 True / 非 mailbox session False。
    """
    if not is_mailbox_session(session_id):
        return False
    mb = get_mailbox(session_id)
    mb.enqueue(
        InterAgentMessage(
            author_session="root",
            content=f"[btw] {str(question)[:300]}",
            kind="btw",
        ),
        mode=DeliveryMode.QUEUE_ONLY,
    )
    return True
