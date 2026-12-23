"""子代理视角 —— `/agent ls` 列出在跑的子代理，`/agent watch <id>` 跟着看它干活。

2026-10-28 简化交接的配套件。设计取舍（用户原话："之前那个设计太不好了"）：

  * **不做全屏接管**：不抢屏幕、不进 alternate screen、不改渲染器。就是往下
    追加打印（和普通日志一样），Ctrl-C 随时退出，退出后 REPL 照常可用。
  * **数据只有一个来源**：子代理的 `messages` 表（M8 已落库的 role/content/
    tool_data）。主代理读的是这张表，用户切视角读的也是这张表 —— 不存在
    "给主代理看的版本" 和 "给用户看的版本" 两套。
  * **只读**：不发消息、不打断、不改状态。要操控子代理走主代理的工具
    (followup_task / interrupt_agent)，不在这里开后门。

命令形态：
    /agent ls                列在跑/最近的子代理 (id / profile / 状态 / 任务)
    /agent watch <id>        从头跟到结束（终态后自动停，Ctrl-C 只退视角不退 CLI）
    /agent log <id> [N]      一次性看最近 N 条完整流水（不截断，默认 60）
    /agent <id>              等价于 watch（id 形如 55d8a83d4262 / ex_xxx / 会话名）
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# 终态：看到这些就不再等（子代理已经停了，不会再有新消息）
_TERMINAL_STATES = frozenset({"completed", "error", "idle_timeout", "interrupted"})

_POLL_SECONDS = 1.0
_MAX_IDLE_SECONDS = 900  # 看门狗：15 分钟没有任何新消息就停，避免挂死终端


def _run_coro(coro) -> Any:
    """同步上下文里跑掉一个协程 (list_agents 已改 async; 本模块是同步 TUI 渲染路径)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        # 已在事件循环里: 开独立线程跑, 避免 "can't call blocking run 里 nested"
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


def _fmt_ts(raw: Any) -> str:
    s = str(raw or "")
    # created_at 通常是 "2026-10-28 10:17:08" 或 ISO；只取时分秒
    if len(s) >= 19 and s[10] in " T":
        return s[11:19]
    return s[11:19] if len(s) > 11 else ""


def _session_meta(session_id: str) -> Dict[str, Any]:
    """会话 meta（task / profile）— 库里落的是子代理的原始任务，比 persona 有用。

    2026-10-28 真机补口：`/agent watch a6398dd8` 打出 `▸ 子代理 ? · a6398dd8` ——
    该会话落库 meta 只有 task 没有 profile（spawn 各路径写入不一致），而它其实
    还在内存里。库优先，缺字段时退回**内存 SubagentSession**（profile 是枚举，
    取 `.value`；task 取 `task_description`），保证跟随/全文的抬头能显示 general。
    """
    meta: Dict[str, Any] = {}
    try:
        from core.memory.session_db_standard import StandardSessionDB
        row = StandardSessionDB().get_session_row(session_id) or {}
        import json as _json
        meta = _json.loads(row.get("meta_json") or "{}")
    except Exception:
        meta = {}
    if meta.get("profile") and meta.get("task"):
        return meta
    try:
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        sess = get_session_manager().get(session_id)
        if sess is not None:
            prof = getattr(getattr(sess, "profile", None), "value", "") or ""
            if not meta.get("profile") and prof:
                meta["profile"] = prof
            task = str(getattr(sess, "task_description", "") or "")
            if not meta.get("task") and task:
                meta["task"] = task
            md = dict(getattr(sess, "metadata", None) or {})
            for k in ("profile", "task"):
                if not meta.get(k) and md.get(k):
                    meta[k] = md[k]
    except Exception:
        pass
    return meta


def _assistant_parts(text: str, td: Any) -> tuple:
    """assistant 行 → (正文, [工具名])。

    信封解析委托 `agent_peek._assistant_parts`（单一来源，带工具名单）；
    非信封（纯文本答案）原样返回正文、无工具。
    """
    from cli.agent_peek import _assistant_parts as _peek_parts
    return _peek_parts(text)


def resolve_inner_session(session_id: str) -> str:
    """外壳 id → 内层 session_id（后台 task 返回的是外壳）。解析不到就用原值。"""
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    try:
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        sess = get_session_manager().get(sid)
        inner = str((getattr(sess, "metadata", None) or {}).get("inner_session_id") or "")
        if inner and inner != sid:
            return inner
    except Exception as e:  # pragma: no cover - 纯防御
        logger.debug(f"resolve_inner_session 失败 ({sid}): {e}")
    return sid


def _subagent_state(session_id: str) -> str:
    """子代理当前状态：SubagentSession 优先，退到 SQLite sessions.status。"""
    try:
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        sess = get_session_manager().get(session_id)
        if sess is not None:
            st = str(getattr(sess, "state", "") or "")
            if st:
                return st
    except Exception:
        pass
    try:
        from core.memory.session_db_standard import StandardSessionDB
        row = StandardSessionDB().get_session_row(session_id) or {}
        return str(row.get("status") or "")
    except Exception:
        return ""


def list_subagent_sessions(limit: int = 20, include_completed: bool = True) -> List[Dict[str, Any]]:
    """列出子代理会话（在跑的排前面，其余按最近消息倒序）。

    单一来源：`spawn.list_agents()`（内存里的 SubagentSession）+ SQLite 里
    `parent_id` 非空的会话行（进程重启后内存没了，库里还有）。两边取并集。
    """
    out: Dict[str, Dict[str, Any]] = {}

    # 1) 内存中的子代理会话（含在跑的）
    try:
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
        import inspect as _inspect
        _res_coro = list_agents(include_completed=include_completed)
        if _inspect.iscoroutine(_res_coro):
            res = _run_coro(_res_coro)
        else:
            res = _res_coro
        for a in (res.get("agents") or []):
            sid = str(a.get("session_id") or "")
            if not sid:
                continue
            out[sid] = {
                "session_id": sid,
                "profile": a.get("profile", "?"),
                "state": a.get("state", "?"),
                "task": a.get("task", ""),
                "live": True,
            }
    except Exception as e:
        logger.debug(f"list_subagent_sessions: list_agents 失败: {e}")

    # 2) SQLite 里有父会话的（进程重启后仍可看）
    try:
        from core.memory.session_db_standard import StandardSessionDB
        db = StandardSessionDB()
        rows = db._conn.execute(
            "SELECT s.id, s.status, s.parent_id, s.created_at, s.updated_at, s.meta_json, "
            "       (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.id) AS n "
            "FROM sessions s WHERE s.parent_id IS NOT NULL AND s.parent_id != '' "
            "ORDER BY s.updated_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        for r in rows:
            sid = str(r["id"])
            if sid in out:
                continue
            # 0 条消息 = 没东西可看（测试残留 / 刚建就挂的会话），不占屏。
            # 真在跑的子代理走上面的内存分支，不受影响。
            if int(r["n"] or 0) <= 0:
                continue
            meta = {}
            try:
                import json as _json
                meta = _json.loads(r["meta_json"] or "{}")
            except Exception:
                meta = {}
            out[sid] = {
                "session_id": sid,
                "profile": str(meta.get("profile") or "?"),
                "state": str(r["status"] or "?"),
                "task": str(meta.get("task") or ""),
                "live": False,
                "messages": int(r["n"] or 0),
                "updated_at": str(r["updated_at"] or ""),
            }
    except Exception as e:
        logger.debug(f"list_subagent_sessions: SQLite 读取失败: {e}")

    items = list(out.values())
    items.sort(key=lambda x: (not x.get("live"), not str(x.get("state") or "") not in _TERMINAL_STATES))
    return items[:limit]


def render_subagent_list(limit: int = 20) -> str:
    items = list_subagent_sessions(limit=limit)
    if not items:
        return ("(没有可看的子代理)\n"
                "派一个试试: /task <任务>  或直接说\"派两个子代理去…\"")
    lines = [f"子代理 {len(items)} 个（★ = 还在跑）:", ""]
    for a in items:
        sid = a["session_id"]
        star = "★" if str(a.get("state") or "") not in _TERMINAL_STATES else " "
        state = str(a.get("state") or "?")
        prof = str(a.get("profile") or "?")
        task = str(a.get("task") or "").replace("\n", " ")[:44]
        n = a.get("messages")
        extra = f" {n}条" if n is not None else ""
        lines.append(f" {star} {sid:<14} {prof:<9} {state:<12}{extra} {task}")
    lines.append("")
    lines.append("看它怎么干活: /agent watch <id>")
    return "\n".join(lines)


def _render_message(row: Dict[str, Any], seq: int, full: bool = False) -> str:
    """一条流水 → 人话。role=user 第 1 条是 persona 拼接体，不展示。

    `full=True` 是 `/agent log` 用的：不截断正文/工具输出（`/agent watch`
    是滚动跟随，截断是为了不刷屏；回头翻记录时不截断才有意义）。
    """
    role = str(row.get("role") or "?")
    text = str(row.get("content") or "")
    ts = _fmt_ts(row.get("created_at"))
    head = f"{ts + ' ' if ts else ''}"

    def _clip(s: str, n: int) -> str:
        return s if full else s[:n]

    if role == "user":
        first = text.strip().splitlines()[0] if text.strip() else ""
        return f"{head}▸ 主代理说: {_clip(first, 160)}"
    if role == "assistant":
        body, calls = _assistant_parts(text, row.get("tool_data"))
        if calls and not body.strip():
            return f"{head}· 调用工具: {', '.join(calls)}"
        flat = " ".join(body.split())
        if calls:
            return f"{head}· 调用工具: {', '.join(calls)}\n{head}  {_clip(flat, 400)}"
        return f"{head}{_clip(flat, 400)}"
    if role == "tool":
        td = row.get("tool_data")
        name = ""
        ok = None
        if isinstance(td, dict):
            name = str(td.get("tool_name") or td.get("name") or "")
            # 落库键是 success（不是 tool_success）；兼容两种写法
            ok = td.get("success", td.get("tool_success"))
        flat = " ".join(text.split())
        mark = "✓" if ok is True else ("✗" if ok is False else "·")
        return f"{head}  {mark} {name or 'tool'}: {_clip(flat, 300)}"
    return f"{head}[{role}] {_clip(' '.join(text.split()), 200)}"


def _install_sigint_swallow(flag: Dict[str, bool]) -> Any:
    """把 Ctrl-C 变成"退出子代理视角"，而不是"退出整个 CLI"。

    为什么不能靠协程里的 `except KeyboardInterrupt`：asyncio 里 Ctrl-C 是在
    loop 的 select() 处抛的，协程根本收不到 —— 整条 `run_until_complete` 一起
    撤，最后落到 REPL 的 `except KeyboardInterrupt` → `cli.running = False`
    （打"再见"直接关程序）。所以这里自己接管 SIGINT：只置标记，循环看到标记
    就干净返回；退出时还原旧 handler（REPL 原来的行为不受影响）。

    返回旧 handler；非主线程/平台不支持时返回 None（此时退回老行为）。
    """
    try:
        import signal
        prev = signal.getsignal(signal.SIGINT)

        def _handler(signum, frame):  # noqa: ARG001 - 信号处理器签名固定
            flag["hit"] = True

        signal.signal(signal.SIGINT, _handler)
        return prev
    except (ImportError, ValueError, OSError, AttributeError):
        return None


def _restore_sigint(prev: Any) -> None:
    if prev is None:
        return
    try:
        import signal
        signal.signal(signal.SIGINT, prev)
    except (ValueError, OSError):
        pass


async def watch_subagent(session_id: str, *, poll: float = _POLL_SECONDS,
                         max_idle: float = _MAX_IDLE_SECONDS) -> int:
    """跟着子代理的流水往下打，直到它进入终态（或长时间没有新消息）。

    返回本次打印的消息条数。空流水/未知会话返回 0 并由调用方提示。
    只读：不打断、不发消息、不改状态。Ctrl-C 只退出视角，子代理继续跑。
    """
    from core.memory.session_db_standard import StandardSessionDB
    from core.memory.conversation_ledger import (
        count_session_entries_any_user, session_rows_any_user)

    sid = resolve_inner_session(session_id)
    db = StandardSessionDB()
    meta = _session_meta(sid)
    _task = str(meta.get("task") or "").replace("\n", " ").strip()
    print(f"▸ 子代理 {meta.get('profile') or '?'} · {sid}"
          + (f"\n  任务: {_task[:200]}" if _task else ""))
    printed = 0
    next_seq = 1
    # C8: JSONL-first 源选择 — 只看一次、全程不混用（两源的 seq/位置口径不同，
    # 逐 poll 切换会跳行/重放）：起跑时有账本条目 → 账本位置游标；无账本的老
    # 会话 → 照旧 SQLite seq 游标（行为不变）。
    use_ledger = count_session_entries_any_user(sid) > 0
    idle_since = time.monotonic()
    last_state = ""
    warned_empty = False

    stop: Dict[str, bool] = {"hit": False}
    prev_sigint = _install_sigint_swallow(stop)
    try:
        while not stop["hit"]:
            # C8: 源 = 起跑时选定（use_ledger 时账本位置游标，否则 SQLite seq 游标）
            if use_ledger:
                rows = session_rows_any_user(sid, limit=200, offset=max(0, next_seq - 1))
            else:
                rows = db.get_messages(sid, limit=200, offset=max(0, next_seq - 1))
            rows = [r for r in rows if int(r.get("seq") or 0) >= next_seq]
            for r in rows:
                seq = int(r.get("seq") or 0)
                if seq < next_seq:
                    continue
                # 第 1 条 user = persona 拼接体（几千字），任务是头部那行，跳过
                if seq == 1 and str(r.get("role")) == "user":
                    next_seq = seq + 1
                    continue
                print(_render_message(r, seq))
                next_seq = seq + 1
                printed += 1
                idle_since = time.monotonic()

            state = _subagent_state(sid)
            if state != last_state:
                if state:
                    print(f"  —— 状态: {state} ——")
                last_state = state

            if state in _TERMINAL_STATES:
                if printed == 0:
                    print("(这个会话没有流水记录 — 可能是老会话，或消息未落库)")
                else:
                    print(f"  —— 已结束（共 {printed} 条），回到主代理视角 ——")
                return printed

            if not rows and not warned_empty and printed == 0:
                # 第一次读就空：可能子代理还没写第一条，等一下再看
                warned_empty = True

            if time.monotonic() - idle_since > max_idle:
                print(f"  —— {int(max_idle)}s 没有新消息，先停在这里（流水仍在库里）——")
                return printed

            try:
                await asyncio.sleep(poll)
            except asyncio.CancelledError:
                print("  —— 已退出子代理视角 ——")
                return printed

        # 只有 Ctrl-C 会走到这里
        print(f"  —— 已退出子代理视角（看了 {printed} 条）；它还在跑，"
              f"随时 /agent watch {sid} 回来 ——")
        return printed
    finally:
        _restore_sigint(prev_sigint)


def print_transcript_once(session_id: str, limit: int = 60, full: bool = True) -> int:
    """一次性打印最近流水（`/agent log`，非 TTY / 脚本调用也用这个），不轮询。

    `full=True` 默认不截断：翻记录就是为了看全文（长工具输出、长答复）。
    """
    from core.memory.session_db_standard import StandardSessionDB

    sid = resolve_inner_session(session_id)
    db = StandardSessionDB()
    meta = _session_meta(sid)
    _task = str(meta.get("task") or "").replace("\n", " ").strip()
    print(f"▸ 子代理 {meta.get('profile') or '?'} · {sid}"
          + (f"\n  任务: {_task[:200]}" if _task else ""))
    try:
        # C8: JSONL-first；老会话（零账本条目）落 SQLite 兜底
        from core.memory.conversation_ledger import (
            count_session_entries_any_user, session_rows_any_user)
        total = count_session_entries_any_user(sid)
        if total:
            rows = session_rows_any_user(sid, limit=limit, offset=max(0, total - limit))
        else:
            total = db.count_messages(sid)
            rows = db.get_messages(sid, limit=limit, offset=max(0, total - limit))
    except Exception as e:
        print(f"读取流水失败: {e}")
        return 0
    if not rows:
        print("(这个会话没有流水记录 — 可能是老会话，或消息未落库)")
        return 0
    for r in rows:
        if int(r.get("seq") or 0) == 1 and str(r.get("role")) == "user":
            continue
        print(_render_message(r, int(r.get("seq") or 0), full=full))
    print(f"  —— 共 {total} 条，显示最近 {len(rows)} 条 ——")
    return len(rows)
