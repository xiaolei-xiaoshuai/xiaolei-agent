"""core/group/delivery.py — T1 群投递：运行中 mailbox 追加 / 空闲会话唤醒 / 结果写回群流。

基础层契约（已 commit，**勿改语义**）：
  - `dispatch.set_dispatch_hook(fn)`，`fn(gid, decision, user_message) -> None`
  - `decision.targets` = 目标 sid 列表，`decision.mode` ∈
    {mention, all, lead, auto, none}
  - `store.add_message(gid, role, text, from_sid=...)` 写群消息流
  - `api.routes.group` 的 POST /groups/{gid}/messages 落 user 行后调 `dispatch.dispatch`

T1 做的事（本文件）：
  ① `register()` 把 `deliver` 注册成投递钩子（幂等；main.py 启动时调用一次）；
  ② 按目标 sid 分流：
       - 该 sid 是**运行中的后台子代理**（挂着 mailbox）→ mailbox.post 追加任务
         （TRIGGER 语义：idle 立即唤醒 / running 消息边界投递，与 followup_task 同源；
         下游怎么消费这条消息由子代理链路决定 —— 本模块不改 react_core 的轮末 drain）；
       - 该 sid **空闲** → 唤醒开一轮新的 ReAct（复用 `spawn.spawn_subagent`
         后台子代理链路 → 内部 `run_react_guarded`），带 conversation_ledger 上下文，
         硬约束「接着做，不从头重做」；
  ③ 唤醒轮跑完 → 结果写回群流（`role="bot"`, `from_sid=目标 sid`）。
     注意：mailbox 路径（②第一分支）**不由本模块写回** —— 那轮的收尾语属于该后台
     子代理自己的链路，抢着写只会把"上一轮的结果"当成"这次群消息的回答"。
     mailbox 路径的群回话留给该会话/后续任务（T2 群视图按 sid 收口）。

红线：
  - 钩子是同步签名，HTTP 路由在 FastAPI 线程池里调它 —— 唤醒**绝不能阻塞请求线程**：
    有运行中的事件循环就 `create_task`，没有就开一条守护线程跑自己的 loop。
  - 唤醒任务异常不静默：写回一条 bot 消息（用户在群里看得见）+ 日志。
  - 会话正在被本模块唤醒期间（`_active_wakes`）再来的群消息**排队**，等这一轮收尾
    再起下一轮 —— 同一个会话不并发跑两个 ReAct 轮（会互相踩 session 状态）。
  - 本模块只碰"投递侧"：mentions/routing 纯函数、store 持久化语义都不动。
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import dispatch as group_dispatch
from . import routing as group_routing
from . import store as group_store

logger = logging.getLogger(__name__)

DEFAULT_USER_ID = "default_user"

# 唤醒时带多少条账本历史（"上次我们聊到哪了"）—— 太多会挤占任务本身
_LEDGER_CONTEXT_ENTRIES = 8
# 写回群流的正文上限（群流是"指路牌"，全文在会话/账本里）
_GROUP_TEXT_CAP = 1500
# 唤醒轮的单轮预算（秒），传给 spawn_subagent 内层执行上限
_WAKE_TIMEOUT_S = int(os.environ.get("XIAOLEI_GROUP_WAKE_TIMEOUT", "600") or 600)
# 唤醒任务拼接体第一块「群消息」块的块头标记 —— 单一来源:
# react_core 完成门拿它把拼接体里的脚手架（账本上下文/硬约束块）剥掉,
# 产出型分类只看群消息正文（脚手架里"落盘/交付/文件"等词不许冒充任务要求,
# 2026-11-01 E2E 现场: @Bot "一句话回答" 被零交付门拦成"⚠️ 未完成"）。
WAKE_TASK_MARK = "## 群消息（BOT 大圈）"

# T4 接力/自讨论的群消息块头（纯本地拼装，不 import react_core）
_RELAY_MARK = "## 群消息（BOT 大圈 · 接力）"
_AUTOCHAT_MARK = "## 群消息（BOT 大圈 · 自讨论）"

# 正在唤醒的会话 sid → 起跑时间；同 sid 不并发起第二轮
_active_wakes: Dict[str, float] = {}
# 同一 sid 在唤醒期间新到的群消息（等本轮收尾后再起一轮）。
# 5 元组 (gid, task_text, user_id, relay_depth, source)：排队不能丢 relay 记账
# （2026-11-01 现场：旧 3 元组 drain 后写回行 meta 空白，relay 深度链断掉）
_wake_queue: Dict[str, List[Tuple[str, str, str, int, str]]] = {}
_lock = threading.Lock()

# T4 接力：写回群流的 bot 行 → 解析接力目标（群还在、深度未超限时）
# fn(gid, sender_sid, bot_row, prev_speaker_sid) -> List[dict]，dict =
# {"target", "relay_depth", "text"（被 @ 成员的原文），"prev_speaker"}
_relay_analyzer: Optional[Callable] = None

# T6-W 自动 swarm：正在跑 run_swarm 的 gid（同群双触发点去重，跑完释放）
_auto_swarm_running: set = set()


def set_relay_analyzer(fn: Optional[Callable]) -> None:
    """装/卸接力解析器（api 层在路由模块加载时装一次；测试可替身）。

    解析器失败（抛异常/返回非 list）一律按"无接力"处理 —— 接力是增强语义，
    挂了不能挡住正常写回。
    """
    global _relay_analyzer
    _relay_analyzer = fn

# 在飞唤醒任务（同进程、有事件循环时才有）—— 测试/优雅退出可 await
_tasks: set = set()

Hook = Callable[[str, Any, dict], None]


# ════════════════════════════════════════════════════════════════════
# 钩子注册
# ════════════════════════════════════════════════════════════════════

def register(hook: Optional[Hook] = None) -> Hook:
    """注册投递钩子（默认 = 本模块 deliver）。幂等：重复调用只是重设同一个 fn。"""
    fn = hook or deliver
    group_dispatch.set_dispatch_hook(fn)
    logger.info("群投递钩子已注册: %s", getattr(fn, "__name__", fn))
    return fn


def unregister() -> None:
    """卸掉投递钩子（回到基础层的 no-op）。测试/停机用。"""
    group_dispatch.set_dispatch_hook(None)


def is_registered() -> bool:
    return group_dispatch.get_dispatch_hook() is not None


# ════════════════════════════════════════════════════════════════════
# 会话探针 / mailbox 投递（测试可 monkeypatch 这三个）
# ════════════════════════════════════════════════════════════════════

def _session_info(sid: str) -> Dict[str, Any]:
    """该 sid 现在在不在跑、挂没挂 mailbox（单一探针）。

    判定口径：
      - `mailbox.is_mailbox_session(sid)` → 运行中的**后台子代理**（可 mailbox 追加）；
      - 子代理会话 state == "running"，或本模块正在唤醒它 → 视为在跑。
    永不抛（观测失败按空闲处理，唤醒路径自己会兜底）。
    """
    has_mailbox = False
    state = ""
    try:
        from core.multi_agent_v2.agents.subagent import mailbox as _mb
        has_mailbox = _mb.is_mailbox_session(sid)
    except Exception:
        pass
    try:
        from core.multi_agent_v2.agents.subagent.types import get_session_manager
        _sess = get_session_manager().get(sid)
        if _sess is not None:
            state = str(getattr(_sess, "state", "") or "")
    except Exception:
        pass
    waking = sid in _active_wakes
    return {
        "sid": sid,
        "state": state or ("running" if waking else "idle"),
        "running": state == "running" or waking,
        "has_mailbox": has_mailbox,
    }


def _post_to_mailbox(sid: str, text: str) -> bool:
    """向运行中的后台子代理 mailbox 追加一条任务（TRIGGER：idle 立即唤醒）。

    与 `spawn.followup_task` 同语义，但这里**不复用 followup_task 的 root 拒绝分支**
    —— 调用方已经用 `_session_info` 确认过「挂了 mailbox」，再问一遍是重复。
    """
    from core.multi_agent_v2.agents.subagent import mailbox as _mb

    mb = _mb.get_mailbox(sid)
    mb.enqueue(
        _mb.InterAgentMessage(author_session="group", content=text, kind="new_task"),
        mode=_mb.DeliveryMode.TRIGGER,
    )
    # 纯旁路事件（子区卡片"最近活动"），失败不影响投递
    try:
        from core.multi_agent_v2.agents.subagent.events import EventKind, emit
        emit(EventKind.MESSAGE, sid, "", "",
             author="group", text=str(text)[:200], delivery="new_task")
    except Exception:
        pass
    return True


async def _default_wake(sid: str, task_text: str, user_id: str) -> Dict[str, Any]:
    """空闲会话唤醒 —— 跑一轮新的 ReAct（后台子代理链路，parent=目标会话）。

    复用链：`spawn_subagent` → `run_react_guarded`（与 spawn_background 同一条后台
    子代理链，只是这里 await 拿结果，好把正文写回群流；spawn_background 是
    fire-and-forget，拿不到结果）。它同样会发 STATE/RESULT 事件、落 session JSON，
    所以在三区/智能体面板里可见。

    `fork_turns="none"`：父上下文由我们用 conversation_ledger 显式拼进 task_text，
    不靠进程级 `_parent_state`（那是主代理 ReAct 循环的全局槽，群投递没有父轮，
    拿到的只会是别人的残留）。
    """
    from core.multi_agent_v2.agents.subagent.spawn import spawn_subagent
    from core.multi_agent_v2.agents.subagent.types import AgentProfile

    result = await spawn_subagent(
        task_description=task_text,
        profile=AgentProfile.GENERAL,
        parent_id=sid,
        user_id=user_id,
        ledger_session=sid,
        timeout=_WAKE_TIMEOUT_S,
        fork_turns="none",
    )
    return result if isinstance(result, dict) else {}


# ════════════════════════════════════════════════════════════════════
# 上下文拼装（纯函数，无 IO 的部分与 IO 的部分分开）
# ════════════════════════════════════════════════════════════════════

def build_relay_task(
    gid: str,
    target_sid: str,
    sender_text: str,
    sender_sid: Optional[str] = None,
    relay_depth: int = 0,
    hop_cap: int = 2,
    prev_speaker_sid: Optional[str] = None,
    group: Optional[dict] = None,
    user_id: str = DEFAULT_USER_ID,
) -> str:
    """接力唤醒任务描述：「群里 X 在 @ 你，接着讨论」+ 账本上下文 + 硬约束。

    与 build_wake_task 同骨架（不从头重做 / 群聊对话口径两条硬约束一字不差，
    2026-11-01 现场事故口径），区别只在第一块：接力是"群里某 bot 在 @ 你"
    而不是"用户派活"。

    深度超限（relay_depth > hop_cap）→ 任务末尾追加一行说明「已达接力上限
    X 次，请收尾，不再 @ 其他成员」，终止接力（不再起后续 hop）。
    """
    sender_sid = sender_sid or "unknown"
    name = str((group or {}).get("name") or gid)
    ledger = _ledger_context(target_sid, user_id)

    blocks = [
        _RELAY_MARK + "\n"
        f"群「{name}」(gid={gid}) 里 {sender_sid} 在群里 @ 了你（会话 {target_sid}），"
        "接着讨论：\n\n"
        f"{sender_text or '(空)'}",
    ]
    if ledger:
        blocks.append(
            f"## 本会话账本上下文（最近 {_LEDGER_CONTEXT_ENTRIES} 条）\n"
            "这是你自己在本会话里说过/做过的原文记录，直接接着干：\n"
            f"{ledger}"
        )
    else:
        blocks.append(
            "## 本会话账本上下文\n"
            "（账本里没有本会话的历史记录 —— 按群消息正常处理，别假装有上下文。）"
        )
    blocks.append(
        "## 硬约束（不从头重做）\n"
        "1. 先读完上面的账本上下文，已确认的结论直接沿用；**只补缺的部分**，"
        "禁止把已经做过/已经读过的东西从头重做一遍。\n"
        "2. 需要细节时用 read_file / search_history 定点补查，不要整段重读。\n"
        "3. 做完把结论写在正文里返回（会作为你的发言写回群流），"
        "不要只写「已完成」三个字。\n"
        "4. 群聊对话口径：群消息没明确要求创建文件/跑验证器时，"
        "不要写文件落盘 —— 你的回复正文就是交付物（系统直接放行，"
        "不要求落盘）；群消息明确要求写文件或跑验证时照做。"
    )
    if relay_depth > hop_cap:
        blocks.append(
            f"## 接力上限\n"
            f"本群接力深度已达上限 {hop_cap} 次（当前 hop {relay_depth}），"
            "请收尾本条发言，**不再 @ 其他成员续写**，避免群内死循环。"
        )
    return "\n\n".join(blocks)


def build_autochat_task(
    gid: str,
    target_sid: str,
    user_message: dict,
    group: Optional[dict] = None,
    lead_sid: Optional[str] = None,
    user_id: str = DEFAULT_USER_ID,
) -> str:
    """auto_chat 自讨论任务描述：用户无 @ 消息 → 第二位成员（轮转）也各说一句。

    与 build_wake_task 同骨架（硬约束 4 条一字不差）；第一块指明
    「这是 lead 之外的另一位观点」，避免模型误以为自己是主答题人。
    """
    text = str((user_message or {}).get("text") or "").strip()
    name = str((group or {}).get("name") or gid)
    ledger = _ledger_context(target_sid, user_id)

    blocks = [
        _AUTOCHAT_MARK + "\n"
        f"群「{name}」(gid={gid}) 的用户发了一条无 @ 的消息：\n\n"
        f"{text or '(空消息)'}\n\n"
        f"本群开了自讨论（auto_chat）：{lead_sid or 'lead'} 是群 lead，"
        f"你（会话 {target_sid}）作为轮转到的下一位成员，也请给出一句你的观点。"
    ]
    if ledger:
        blocks.append(
            f"## 本会话账本上下文（最近 {_LEDGER_CONTEXT_ENTRIES} 条）\n"
            "这是你自己在本会话里说过/做过的原文记录，直接接着干：\n"
            f"{ledger}"
        )
    else:
        blocks.append(
            "## 本会话账本上下文\n"
            "（账本里没有本会话的历史记录 —— 按群消息正常处理，别假装有上下文。）"
        )
    blocks.append(
        "## 硬约束（不从头重做）\n"
        "1. 先读完上面的账本上下文，已确认的结论直接沿用；**只补缺的部分**，"
        "禁止把已经做过/已经读过的东西从头重做一遍。\n"
        "2. 需要细节时用 read_file / search_history 定点补查，不要整段重读。\n"
        "3. 做完把结论写在正文里返回（会作为你的发言写回群流），"
        "不要只写「已完成」三个字。\n"
        "4. 群聊对话口径：群消息没明确要求创建文件/跑验证器时，"
        "不要写文件落盘 —— 你的回复正文就是交付物（系统直接放行，"
        "不要求落盘）；群消息明确要求写文件或跑验证时照做。"
    )
    return "\n\n".join(blocks)


def _ledger_context(sid: str, user_id: str = DEFAULT_USER_ID,
                    limit: int = _LEDGER_CONTEXT_ENTRIES) -> str:
    """本会话的账本历史（最近 N 条，纯文本指路牌）。取不到 → 空串。"""
    try:
        from core.memory import conversation_ledger as _cl
        rows = _cl.recent(user_id, limit=limit, session_id=sid)
    except Exception as e:  # noqa: BLE001 — 账本坏不能挡住唤醒
        logger.debug("群投递读账本失败 (%s): %s", sid, e)
        return ""
    lines: List[str] = []
    for row in rows or []:
        content = " ".join(str(row.get("content") or "").split())
        if not content:
            continue
        role = str(row.get("role") or "?")
        lines.append(f"- [{role}] {content[:240]}")
    return "\n".join(lines)


def build_wake_task(
    gid: str,
    sid: str,
    user_message: dict,
    group: Optional[dict] = None,
    user_id: str = DEFAULT_USER_ID,
) -> str:
    """把「群消息 + 账本上下文 + 不从头重做硬约束」拼成唤醒轮的任务描述。"""
    text = str((user_message or {}).get("text") or "").strip()
    name = str((group or {}).get("name") or gid)
    ledger = _ledger_context(sid, user_id)

    blocks = [
        WAKE_TASK_MARK + "\n"
        f"群「{name}」(gid={gid}) 里有人把这件事派给了你（会话 {sid}）：\n\n"
        f"{text or '(空消息)'}",
    ]
    if ledger:
        blocks.append(
            f"## 本会话账本上下文（最近 {_LEDGER_CONTEXT_ENTRIES} 条）\n"
            "这是你自己在本会话里说过/做过的原文记录，直接接着干：\n"
            f"{ledger}"
        )
    else:
        blocks.append(
            "## 本会话账本上下文\n"
            "（账本里没有本会话的历史记录 —— 按群消息正常处理，别假装有上下文。）"
        )
    blocks.append(
        "## 硬约束（不从头重做）\n"
        "1. 先读完上面的账本上下文，已确认的结论直接沿用；**只补缺的部分**，"
        "禁止把已经做过/已经读过的东西从头重做一遍。\n"
        "2. 需要细节时用 read_file / search_history 定点补查，不要整段重读。\n"
        "3. 做完把结论写在正文里返回（会作为你的发言写回群流），"
        "不要只写「已完成」三个字。\n"
        "4. 群聊对话口径：群消息没明确要求创建文件/跑验证器时，"
        "不要写文件落盘 —— 你的回复正文就是交付物（系统直接放行，"
        "不要求落盘）；群消息明确要求写文件或跑验证时照做。"
    )
    return "\n\n".join(blocks)


# ════════════════════════════════════════════════════════════════════
# 结果写回群流
# ════════════════════════════════════════════════════════════════════

def _result_text(result: Optional[dict]) -> str:
    """唤醒结果 → 写回群流的正文（永不空串）。"""
    result = result or {}
    ok = bool(result.get("success"))
    output = str(result.get("output") or "").strip()
    error = str(result.get("error") or "").strip()
    if ok and output:
        body = output
    elif ok:
        body = "（本轮没有产出正文）"
    else:
        body = f"⚠️ 未完成：{error or '未知原因'}"
        if output:
            body += f"\n\n{output}"
    return body[:_GROUP_TEXT_CAP]


def _write_back(
    gid: str,
    sid: str,
    result: Optional[dict],
    relay_depth: int = 0,
    source: str = "wake",
) -> Optional[dict]:
    """结果写回群流（role=bot, from_sid=目标 sid, meta.relay_depth 记账）。

    群已删/写失败 → None + 日志。relay_depth 只在非 0（接力/自讨论）时记，
    普通唤醒行不带 meta，保持旧行 schema 不变。
    """
    try:
        meta: Optional[Dict[str, Any]] = None
        if relay_depth or source != "wake":
            meta = {"source": source}
            if relay_depth:
                meta["relay_depth"] = relay_depth
        row = group_store.add_message(
            gid, role="bot", text=_result_text(result), from_sid=sid, meta=meta,
        )
        logger.info("群 %s 收到 %s 的回话 (%d 字, source=%s)",
                    gid, sid, len(row.get("text") or ""), source)
        return row
    except Exception as e:  # noqa: BLE001 — KeyError(群已删) / IO 失败都不该炸投递线程
        logger.warning("群 %s 写回 %s 的结果失败: %s", gid, sid, e)
        return None


# ════════════════════════════════════════════════════════════════════
# 唤醒调度（同步钩子 → 后台任务，绝不阻塞请求线程）
# ════════════════════════════════════════════════════════════════════

def _schedule(coro) -> Any:
    """把唤醒协程丢到后台跑：有运行中的 loop → create_task；否则独立守护线程。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        task = loop.create_task(coro)
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
        return task

    def _thread_main() -> None:
        try:
            asyncio.run(coro)
        except Exception:  # noqa: BLE001
            logger.exception("群投递唤醒线程异常")

    t = threading.Thread(target=_thread_main, name="group-delivery-wake", daemon=True)
    t.start()
    return t


async def _wake_and_write_back(
    gid: str,
    sid: str,
    task_text: str,
    user_id: str = DEFAULT_USER_ID,
    relay_depth: int = 0,
    source: str = "wake",
) -> Dict[str, Any]:
    """唤醒一轮 → 写回群流（带上 relay_depth meta）→ 接力/队列收尾。"""
    result: Dict[str, Any] = {}
    with _lock:
        _active_wakes[sid] = time.time()
    try:
        result = await _default_wake(sid, task_text, user_id)
        if not isinstance(result, dict):
            result = {"success": True, "output": str(result or "")}
    except Exception as e:  # noqa: BLE001 — 唤醒失败也要在群里说话
        logger.exception("群 %s 唤醒会话 %s 失败", gid, sid)
        result = {"success": False, "error": f"唤醒执行异常: {e}"}
    finally:
        with _lock:
            _active_wakes.pop(sid, None)
    row = _write_back(gid, sid, result, relay_depth=relay_depth, source=source)
    if row is not None:
        _try_relay(gid, sid, row)
        _maybe_auto_swarm(gid, sid)
    _drain_queue(sid)
    return result


def _maybe_auto_swarm(gid: str, sid: str) -> None:
    """群带 topic 且 lead 回复收尾 → 自动跑一轮群 swarm（T6-W，一行判定）。

    判定：XIAOLEI_GROUP_SWARM=1 且群定义带 topic 且收尾说话人是本群 lead
    （`sid == row.lead_sid`）→ 后台 daemon 线程 `run_swarm`（workers = 群
    成员，verifier = lead，topic 取群定义）。同一 gid 在飞去重（wake /
    results 双触发点只跑一次）。触发本身永不抛到主流程：swarm 失败只打
    INFO 日志（协作增强，不挡写回/接力）。
    """
    try:
        if os.environ.get("XIAOLEI_GROUP_SWARM") != "1":
            return
        row = group_store.get_group(gid)
        if row is None or not str(row.get("topic") or "").strip():
            return
        lead = str(row.get("lead_sid") or "")
        if not lead or sid != lead:
            return
        workers = [s for s in (row.get("member_sids") or []) if str(s).strip()]
        if not workers:
            return
        with _lock:
            if gid in _auto_swarm_running:
                return
            _auto_swarm_running.add(gid)

        def _run() -> None:
            try:
                from core.group import swarm as group_swarm
                res = group_swarm.run_swarm(gid, None, workers, lead)
                logger.info(
                    "群 %s lead 收尾 → 自动 swarm 跑完: gate=%s ok=%s missing=%d",
                    gid, res.get("gate"), res.get("ok"),
                    len(res.get("missing") or []))
            except Exception as e:  # noqa: BLE001 — 触发失败打 INFO，不阻断主流程
                logger.info("群 %s 自动 swarm 触发失败（忽略，不阻断主流程）: %s", gid, e)
            finally:
                with _lock:
                    _auto_swarm_running.discard(gid)

        threading.Thread(target=_run, name="group-auto-swarm", daemon=True).start()
    except Exception:  # noqa: BLE001 — 判定自身失败也不许挡写回主流程
        logger.info("群 %s 自动 swarm 判定失败（忽略）", gid)


def _try_relay(gid: str, sender_sid: str, bot_row: dict) -> None:
    """写回后解析接力目标 → 未超限则给每个被 @ 成员起一轮接力唤醒。

    失败静默（接力是增强，不挡主流程）：群没了 / 解析器没装 / 解析抛异常
    都不抛到调用方。

    解析器契约：fn(gid, sender_sid, bot_row) -> List[{"target", "relay_depth",
    "text", "prev_speaker", "capped"}]。``capped=True`` 表示"本条已触及 hop
    上限、正文确实 @ 了别人但不再续写"——此时追加一行说明终止，不起新轮。
    """
    try:
        if _relay_analyzer is None:
            return
        # T6-W 协作标记：swarm worker/synthesizer 写回群流的消息不参与 T4 接力
        # （worker 正文里的 @ 成员不能被接力逻辑吃掉；结论段是终态交付物）。
        # 标记两条路：meta.no_relay=True（显式）或 mode 属 swarm 写回
        # （swarm_blocked=verifier 缺失项行 / swarm_synth=结论段，from_sid 含
        # GROUP_SYNTHESIZER 哨兵）——不改 swarm.py 内部，语义以 T6 守卫为准。
        if (bot_row.get("meta") or {}).get("no_relay") or \
                bot_row.get("mode") in ("swarm_blocked", "swarm_synth") or \
                bot_row.get("from_sid") == group_store.GROUP_SYNTHESIZER:
            return
        relays = _relay_analyzer(gid, sender_sid, bot_row)
        if not relays:
            return
        capped = [r for r in relays if r.get("capped")]
        live = [r for r in relays if not r.get("capped")]
        if capped:
            _add_cap_note(gid, int(group_routing.relay_hop_cap()), sender_sid)
        if not live:
            return
        rows = group_store.read_messages(gid, limit=200)
        prev = _prev_bot_speaker(rows, bot_row.get("seq"))
        for item in live:
            target = str(item.get("target") or "")
            depth = int(item.get("relay_depth") or 0)
            orig = str(item.get("text") or "")
            if group_store.group_of(gid) is None:
                return
            task = build_relay_task(
                gid, target, orig,
                sender_sid=sender_sid,
                relay_depth=depth,
                hop_cap=int(group_routing.relay_hop_cap()),
                prev_speaker_sid=prev,
            )
            _start_wake(gid, target, task, relay_depth=depth, source="relay")
            logger.info("群 %s 接力: %s → %s (depth=%d)", gid, sender_sid, target, depth)
    except Exception:  # noqa: BLE001 — 接力解析/起轮失败不影响写回结果
        logger.exception("群 %s 接力收尾异常（忽略，不影响主流程）", gid)


def _prev_bot_speaker(rows: List[dict], seq: Any) -> Optional[str]:
    """seq 之前最近一条 bot 行的 from_sid（回声抑制的"上一说话人"）。"""
    if seq is None:
        return None
    for r in reversed(rows or []):
        if r.get("seq") == seq:
            break
        if r.get("role") == "bot" and r.get("from_sid"):
            return r.get("from_sid")
    return None


def _add_cap_note(gid: str, cap: int, sender_sid: str) -> None:
    """接力达上限 → 追加一行说明终止（群没了静默）。"""
    try:
        group_store.add_message(
            gid, role="bot",
            text=f"🛑 本群接力已达上限 {cap} 次（{sender_sid} 的回复触顶），"
                 f"不再 @ 其他成员续写。",
            from_sid=None,
        )
    except Exception:  # noqa: BLE001
        pass


def _drain_queue(sid: str) -> None:
    """本轮收尾后把排队的新消息合成一轮起跑（同一会话串行）。"""
    with _lock:
        pending = _wake_queue.pop(sid, None)
    if not pending:
        return
    gid, user_id = pending[0][0], pending[0][2]
    merged = "\n\n---\n\n".join(text for (_g, text, _u, _d, _s) in pending)
    # 合并时保留 relay 记账：深度取 max（最深一跳代表这批），source 优先序
    # relay > autochat > wake（混排时只要有 relay 就算 relay，写回行 meta 不断链）
    relay_depth = max((_d for (_g, _t, _u, _d, _s) in pending), default=0)
    sources = {_s for (_g, _t, _u, _d, _s) in pending}
    source = ("relay" if "relay" in sources
              else "autochat" if "autochat" in sources
              else "wake")
    logger.info("会话 %s 本轮收尾，接着跑排队的 %d 条群消息 (depth=%d, source=%s)",
                sid, len(pending), relay_depth, source)
    _start_wake(gid, sid, merged, user_id, relay_depth=relay_depth, source=source)


def _start_wake(gid: str, sid: str, task_text: str,
                user_id: str = DEFAULT_USER_ID,
                relay_depth: int = 0, source: str = "wake") -> str:
    """起一轮唤醒；同 sid 已在唤醒中 → 入队（返回 "queued"）。"""
    with _lock:
        busy = sid in _active_wakes
        if busy:
            _wake_queue.setdefault(sid, []).append(
                (gid, task_text, user_id, relay_depth, source))
            logger.info("会话 %s 正在唤醒中，新群消息已排队 (%d 条)",
                        sid, len(_wake_queue[sid]))
            return "queued"
        _active_wakes[sid] = time.time()  # 先占位，防 create_task 前被并发穿透
    # _wake_and_write_back 里会重新置位（幂等）
    _schedule(_wake_and_write_back(gid, sid, task_text, user_id,
                                    relay_depth=relay_depth, source=source))
    return "wake"


# ════════════════════════════════════════════════════════════════════
# 主入口：dispatch 钩子
# ════════════════════════════════════════════════════════════════════

def deliver(
    gid: str,
    decision: Any,
    user_message: dict,
) -> List[Dict[str, Any]]:
    """投递钩子本体：目标 sid 逐个分流（mailbox 追加 / 唤醒 / 跳过）。

    返回每个目标的处置结果（`[{"sid", "action", "state"}]`），供调用方/
    测试观察；钩子契约本身只要求返回 None，返回值是附加信息。

    T4 auto_chat：`user_message.get("auto_chat")` 且 decision 只有 lead
    （无 @ 派 lead）时，在 lead 之外**另起一轮**给轮转到的下一位成员
    （`store.next_autochat_speaker`），任务用 `build_autochat_task`。
    两者互不阻塞（各自 sid 各自排队）。
    """
    targets: List[str] = []
    for sid in (getattr(decision, "targets", None) or []):
        if sid and sid not in targets:
            targets.append(str(sid))

    try:
        group = group_store.get_group(gid)
    except Exception:  # noqa: BLE001
        group = None
    user_id = str((user_message or {}).get("user_id") or DEFAULT_USER_ID)

    outcomes: List[Dict[str, Any]] = []
    for sid in targets:
        info = _session_info(sid)
        text = build_wake_task(gid, sid, user_message, group=group, user_id=user_id)
        if info.get("has_mailbox"):
            try:
                _post_to_mailbox(sid, text)
                action = "mailbox"
            except Exception as e:  # noqa: BLE001 — mailbox 挂了退回唤醒，别丢消息
                logger.warning("群 %s mailbox 投递 %s 失败，改走唤醒: %s", gid, sid, e)
                action = _start_wake(gid, sid, text, user_id)
        else:
            action = _start_wake(gid, sid, text, user_id)
        outcomes.append({"sid": sid, "action": action, "state": info.get("state")})
        logger.info("群 %s → %s (%s)", gid, sid, action)

    # T4 auto_chat：群定义开 auto_chat 且本条是无 @ 的（mode=lead 或 auto 单点）
    # → 轮转的下一位成员各给一句观点（不阻塞 lead 的那轮）。
    auto = bool((user_message or {}).get("auto_chat"))
    if auto and group is not None and len(targets) == 1 and decision is not None:
        mode = getattr(decision, "mode", "")
        if mode in ("lead", "auto"):
            lead_sid = str((group or {}).get("lead_sid") or targets[0])
            second = group_store.next_autochat_speaker(gid, lead_sid)
            if second and second not in targets:
                text2 = build_autochat_task(
                    gid, second, user_message,
                    group=group, lead_sid=lead_sid, user_id=user_id,
                )
                info2 = _session_info(second)
                if info2.get("has_mailbox"):
                    _post_to_mailbox(second, text2)
                    a2 = "mailbox"
                else:
                    a2 = _start_wake(gid, second, text2, user_id, source="autochat")
                outcomes.append({"sid": second, "action": a2, "state": info2.get("state"),
                                 "auto_chat": True})
                logger.info("群 %s auto_chat 自讨论: %s → %s", gid, lead_sid, second)
    return outcomes


# ════════════════════════════════════════════════════════════════════
# 在飞任务观测 / 优雅等待（测试与停机用）
# ════════════════════════════════════════════════════════════════════

def pending_wakes() -> int:
    """当前在飞/排队的唤醒数（0 = 全空）。"""
    with _lock:
        return len(_active_wakes)


async def wait_wakes(timeout: float = 10.0) -> bool:
    """等所有在飞唤醒收尾（有界）。返回 True=全空，False=超时仍有在飞。"""
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        tasks = [t for t in list(_tasks) if not t.done()]
        if not tasks and not _active_wakes:
            return True
        if tasks:
            await asyncio.wait(tasks, timeout=max(0.0, deadline - time.monotonic()))
        else:
            await asyncio.sleep(0.05)
    return not _tasks and not _active_wakes


__all__ = [
    "DEFAULT_USER_ID",
    "register",
    "unregister",
    "is_registered",
    "deliver",
    "build_wake_task",
    "build_relay_task",
    "build_autochat_task",
    "set_relay_analyzer",
    "pending_wakes",
    "wait_wakes",
]
