"""`/agent <id>` — 子代理流水的流内查看器（方案 A 第 3 步）。

默认不让子代理原文糊在主输出里；想看细节时用这个命令把它的消息流打出来。
**不接管屏幕**：不 alt-screen、不 dup fd、不读键、不暂停主流程 —— 打完就回到 REPL。

取数口径与主代理的 `read_agent_history` 工具一致（同一份 SQLite messages 表、
同一套"显示最近 N 条"与 12000 字封顶、同样的外壳→内层 id 解析），差别只有展示：

  * 有些 `assistant` 行落库的是 LLM 原始信封 `{"choices":[{"message":…}]}`，
    直接打印是噪音。这里在**截断之前**解析它，翻成
    `调用 read_file(a/b.md), search_files(路由)` 或正文结论。
  * `<agent_history>` XML 信封换成人读块头 + `断点:` 行 + 可操作的尾注。

用法：
  /agent c9dc6dda4496              最近 40 条（每条 600 字压平）
  /agent c9dc6dda4496 --limit 200  看更多条
  /agent c9dc6dda4496 --full       保留原文换行/每条 2000 字
  /agent view <id>                 等价写法
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List

# 子代理 session_id 形状（三条，任一命中即视为 id 而非子命令）:
#   ① 纯 hex（含后台外壳 id），6~64 位 —— 老会话有短形式，也有带后缀的；
#   ② 显式 `ex_` 外壳前缀（后台 task 返回的外壳 id）；
#   ③ **描述性会话名**（非子命令词、含中文/下划线、且不是 6 位以下纯 hex）。
# 子命令（list/ls/watch/log/call/analyze/explore/build/view）永远不被误判成 id：
# 它们在 _split_agent_action 里是首词，且都不匹配下面任何一条。
_HEX_RE = re.compile(r"^[0-9a-f]{6,64}$")
_EX_RE = re.compile(r"^ex_[0-9a-z]{4,64}$")
# 列表序号：1~99。和 session_id 不冲突（id 最短 6 位），所以 `/agent 1` 一定是序号。
_INDEX_RE = re.compile(r"^\d{1,2}$")
# 已知子命令白名单 —— 描述性会话名若恰好撞上这些词，仍当子命令不当 id
_SUBCOMMANDS = frozenset({"list", "ls", "watch", "log", "view", "call",
                          "analyze", "explore", "build", "help", "?"})

_DETAIL_CAPS = {"flow": 600, "full": 2000}
_TOTAL_CAP = 12000

# assistant 落库的原始 LLM 信封（不是给人看的）
_ENVELOPE_HINT = '"choices"'


def looks_like_session_id(text: str) -> bool:
    """`/agent <token>` 的 token 是否是子代理 id（而不是 list/call/analyze）。

    三条形状任一命中即真：纯 hex(≥6) / `ex_` 外壳 / 描述性会话名。
    子命令白名单永远不命中（即便会话名恰好叫 "list" 也当子命令）。
    """
    tok = str(text or "").strip()
    if not tok:
        return False
    low = tok.lower()
    if _HEX_RE.match(low):
        return len(low) > 6  # 6 位纯 hex 太像短代号/误敲，当子命令（对齐它那条线守卫）
    if _EX_RE.match(low):
        return True
    # 描述性会话名：非子命令、非序号、含至少一个字母/下划线/中文，且不是
    # 3~5 位的短 hex（那种太像误敲）。
    if low in _SUBCOMMANDS or _INDEX_RE.match(tok):
        return False
    if re.match(r"^[0-9a-f]{3,5}$", low):
        return False
    # 描述性会话名必须"长得像会话名"：含中文/下划线/连字符/日期等分隔符。
    # 纯字母数字短串（如 abcdefg、tool123）不当 id，避免把乱敲的单词当会话名。
    return bool(re.search(r"[\u4e00-\u9fff_-]", tok))


def looks_like_index(text: str) -> bool:
    """`/agent 1` 的序号（唯一不可能撞 id 的形状：id 至少 6 位）。"""
    return bool(_INDEX_RE.match(str(text or "").strip()))


def _age_label(updated_at: Any) -> str:
    from datetime import datetime
    try:
        t = datetime.fromisoformat(str(updated_at or ""))
    except (ValueError, TypeError):
        return ""
    secs = max(0.0, (datetime.now() - t).total_seconds())
    if secs < 60:
        return "刚刚"
    if secs < 3600:
        return f"{int(secs // 60)} 分钟前"
    if secs < 86400:
        return f"{int(secs // 3600)} 小时前"
    return f"{int(secs // 86400)} 天前"


def recent_agents(limit: int = 8) -> List[Dict[str, Any]]:
    """最近跑过的子代理（只读 DB；新→旧）。`/agent` / `/agent list` 的数据源。"""
    from core.memory.session_db_standard import StandardSessionDB
    try:
        db = StandardSessionDB()
        rows = db.list()
    except Exception:
        return []
    rows = [r for r in rows if str(r.get("parent_id") or "").strip()]
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    out: List[Dict[str, Any]] = []
    for r in rows[:max(1, limit)]:
        try:
            meta = json.loads(r.get("meta_json") or "{}") or {}
        except (ValueError, TypeError):
            meta = {}
        task = ""
        for key in ("task_summary", "display_name", "task"):
            val = str(meta.get(key) or "").strip()
            if val:
                task = " ".join(val.split())
                break
        # C8: JSONL-first 计数，零账本的老会话落 SQLite 兜底
        from core.memory.conversation_ledger import count_session_entries_any_user
        out.append({
            "session_id": str(r.get("id") or ""),
            "status": str(r.get("status") or "?"),
            "phase": str(meta.get("phase") or ""),
            "age": _age_label(r.get("updated_at")),
            "messages": count_session_entries_any_user(str(r.get("id") or ""))
            or db.count_messages(str(r.get("id") or "")),
            "task": task[:40],
        })
    return out


def render_recent(rows: List[Dict[str, Any]]) -> List[str]:
    if not rows:
        return ["🦾 还没有子代理记录（跑一次 task / orchestrate 后就有了）"]
    out = ["🦾 最近子代理（/agent <序号> 看流水）"]
    for i, a in enumerate(rows, 1):
        state = a["status"] + (f"/{a['phase']}" if a["phase"] else "")
        out.append(f"  {i}) {a['session_id'][:8]}  {state}  {a['age']}  "
                   f"{a['messages']} 条  {a['task']}".rstrip())
    out.append("直接 /agent 1 看第 1 个；敲 /agent 不带参数 = 最近一个")
    return out


def resolve_recent(index: str) -> str:
    """`/agent 1` → 对应 session_id；越界返回空串（调用方退回列表）。"""
    rows = recent_agents()
    try:
        i = int(str(index).strip())
    except (ValueError, TypeError):
        return ""
    return rows[i - 1]["session_id"] if 1 <= i <= len(rows) else ""


def _assistant_parts(text: str) -> tuple:
    """LLM 信封 → (正文, [工具名]) 结构化；非信封返回 (原文, [])。

    **单一来源**：`subagent_view._render_message` 与 `agent_peek` 静态快照
    都走这里，避免"信封翻译"两份各做一半。`_pretty_assistant` 是它的
    合成文本版（带工具参数 path/query，给静态快照一行看完用）。
    """
    t = str(text or "").strip()
    if not (t.startswith("{") and _ENVELOPE_HINT in t):
        return (text, [])
    try:
        obj = json.loads(t)
    except (ValueError, TypeError):
        return (text, [])
    try:
        msg = ((obj.get("choices") or [{}])[0] or {}).get("message") or {}
    except (AttributeError, IndexError, TypeError):
        return (text, [])
    body = str(msg.get("content") or "")
    calls = [str(((c or {}).get("function") or {}).get("name") or "?")
             for c in (msg.get("tool_calls") or [])]
    return (body, calls) if (body or calls) else (text, [])


def _pretty_assistant(text: str) -> str:
    """LLM 原始信封 → 人话（不是信封则原样返回）。

    现场（2026-10-28 本机 DB 实测）: 部分 assistant 行 content 是
    `{"choices":[{"message":{"content":"","tool_calls":[…]}}]}` —— 直接显示是
    一屏转义 JSON，用户看不出子代理到底干了什么。这里只认这一种形状。
    """
    t = str(text or "").strip()
    if not (t.startswith("{") and _ENVELOPE_HINT in t):
        return text
    try:
        obj = json.loads(t)
    except (ValueError, TypeError):
        return text  # 坏/截断 JSON → 原文兜底，不吞内容
    try:
        msg = ((obj.get("choices") or [{}])[0] or {}).get("message") or {}
    except (AttributeError, IndexError, TypeError):
        return text

    content = str(msg.get("content") or "").strip()
    calls: List[str] = []
    for c in msg.get("tool_calls") or []:
        fn = (c or {}).get("function") or {}
        name = str(fn.get("name") or "tool")
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except (ValueError, TypeError):
            args = {}
        if not isinstance(args, dict):
            args = {}
        detail = ""
        for key in ("path", "file_path", "command", "query", "pattern", "url"):
            if args.get(key):
                detail = str(args[key])
                break
        calls.append(f"{name}({detail})" if detail else name)

    parts: List[str] = []
    if content:
        parts.append(content)
    if calls:
        parts.append("调用 " + ", ".join(calls))
    return " ｜ ".join(parts) if parts else "(空响应)"

def _format_step(idx: int, msg: Dict[str, Any], cap: int, flatten: bool) -> str:
    """单条流水 → `[N] role[:tool名]: 文本`（与 read_agent_history 同形状）。"""
    role = str(msg.get("role") or "?")
    text = str(msg.get("content") or "")
    if role == "assistant":
        text = _pretty_assistant(text)
    if role == "tool":
        td = msg.get("tool_data")
        name = ""
        if isinstance(td, dict):
            name = str(td.get("tool_name") or td.get("name") or "")
        if not name and text.startswith("[") and "]" in text[:80]:
            name = text[1:text.index("]")]
        label = f"tool[{name}]" if name else "tool"
    else:
        label = role
    if flatten:
        text = " ".join(text.split())
        if role == "tool":
            # flow 是"看它干了什么"，不是看工具回吐的正文 —— 600 字文件内容
            # 一屏就糊死了。保留状态行 + 文件名/路径，要全文用 --full。
            cap = min(cap, 200)
    if len(text) > cap:
        text = text[:cap] + "…"
    return f"[{idx}] {label}: {text or '(空)'}"


def _resolve_session_id(session_id: str) -> str:
    """后台外壳 id → 内层 id（与 read_agent_history 同一规则）；
    再加一步：短前缀按 sessions.id 唯一命中展开成全 id。

    背景（2026-10-28 真机踩坑）：recent_agents() 只显示 8 位
    <code>sid[:8]</code>，提示语也让你"用 8 位再查"，但查询侧只做全 id
    精确匹配 → `/agent 2b93d124` 一律报"未知 session_id"。修法放在
    这里（解析单一来源），调用方不用改。
    """
    sid = str(session_id or "").strip()
    try:
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        sess = get_session_manager().get(sid)
        inner = str((getattr(sess, "metadata", None) or {}).get("inner_session_id") or "")
        if inner and inner != sid:
            return inner
    except Exception:
        pass
    if len(sid) < 12:
        # 短前缀：按唯一命中展开，多命中 / 零命中原样返回（让上游报"未知"）
        try:
            all_rows = _all_session_ids()
            matches = [r for r in all_rows if r.startswith(sid)]
            if len(matches) == 1:
                return matches[0]
        except Exception:
            pass
    return sid


def _all_session_ids() -> List[str]:
    """只读库, 拿到 sessions 表全部 id (带缓存, 进程内一次)。

    独立函数是为了让 `_resolve_session_id` 的前缀展开**可被 monkeypatch**:
    `read_agent_lines` 自己的 `StandardSessionDB` 引用是局部 import, 测试里
    `monkeypatch.setattr(_sdb, "StandardSessionDB", _FakeDB)` 不影响这里的展开
    逻辑 (它走的是独立缓存函数)。
    """
    cache = getattr(_all_session_ids, "_cache", None)
    if cache is not None:
        return cache
    from core.memory.session_db_standard import StandardSessionDB
    db = StandardSessionDB()
    rows = [str(r.get("id") or "") for r in db.list()]
    _all_session_ids._cache = rows
    return rows


def _live_session(session_id: str) -> Dict[str, Any]:
    """内存里的活子代理（可能没有 —— 进程重启后老会话只剩 DB）→ state/phase/partial。"""
    try:
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        sess = get_session_manager().get(session_id)
    except Exception:
        sess = None
    if sess is None:
        return {"found": False}
    meta = getattr(sess, "metadata", None) or {}
    return {
        "found": True,
        "state": str(getattr(sess, "state", "") or ""),
        "phase": str(getattr(sess, "phase", "") or ""),
        "partial": meta.get("partial") or None,
    }


async def read_agent_lines(session_id: str, detail: str = "flow",
                           limit: int = 40) -> List[str]:
    """取一个子代理的流水并渲染成终端行（错误也变成一行提示，不抛）。"""
    requested = str(session_id or "").strip()
    if not requested:
        return ["⚠️ 需要 session_id（task() 返回 / list_agents / partial 里拿）"]
    detail = detail if detail in _DETAIL_CAPS else "flow"
    cap = _DETAIL_CAPS[detail]
    limit = max(1, min(int(limit or 40), 500))

    sid = _resolve_session_id(requested)
    live = _live_session(sid)

    from core.memory.session_db_standard import StandardSessionDB
    from core.memory.conversation_ledger import (
        count_session_entries_any_user, session_rows_any_user)
    try:
        db = StandardSessionDB()
        srow = db.get_session_row(sid) or {}
        # C8: JSONL-first — 账本有该会话条目就走账本（行形状同 SQLite row），
        # 老会话（零账本条目）落 SQLite 兜底，行为不变。
        total = count_session_entries_any_user(sid)
        if total:
            rows = session_rows_any_user(sid, limit=limit, offset=max(0, total - limit))
        else:
            total = db.count_messages(sid)
            rows = db.get_messages(sid, limit=limit, offset=max(0, total - limit))
    except Exception as e:  # noqa: BLE001 — 查看器是旁路，绝不把异常甩给 REPL
        return [f"⚠️ 读子代理流水失败: {e}"]

    if not srow and not live.get("found") and total == 0:
        return [f"⚠️ 未知 session_id: {sid}（无会话行、无子代理记录、也无消息）"]

    # 状态双源：活会话 > 落库 status；phase 活会话没有时退到 meta_json（老会话也有）
    state = live.get("state") or str(srow.get("status") or "") or "?"
    phase = live.get("phase") or ""
    if not phase:
        try:
            phase = str((json.loads(srow.get("meta_json") or "{}") or {}).get("phase") or "")
        except (ValueError, TypeError):
            phase = ""

    head = f"── agent {sid[:8]} · {state}"
    if phase:
        head += f" · {phase}"
    if sid != requested:
        head += f"（外壳 {requested[:8]}）"
    out: List[str] = [head + " ──"]

    partial = live.get("partial") or {}
    if isinstance(partial, dict) and partial:
        files_read = partial.get("files_read") or []
        out.append(
            f"断点: rounds_done={partial.get('rounds_done', '?')} "
            f"phase={partial.get('phase', '?')} error={partial.get('error', '')}"
            + (f" files_read={len(files_read)}" if files_read else "")
        )

    if total == 0:
        out.append("该会话无流水记录（M8 落地前的旧会话或消息未落库），仅有摘要与产物。")
        return out

    used = sum(len(x) + 1 for x in out)
    reserve = 300
    shown, omitted = 0, 0
    for i, m in enumerate(rows, 1):
        step = _format_step(i, m, cap, flatten=(detail == "flow"))
        if used + len(step) + 1 + reserve > _TOTAL_CAP:
            omitted = len(rows) - (i - 1)
            break
        out.append(step)
        used += len(step) + 1
        shown += 1
    if omitted:
        out.append(f"(输出达 {_TOTAL_CAP} 字符上限，另有 {omitted} 条未显示)")
    tail = f"（共 {total} 条，显示最近 {shown} 条"
    if total > shown:
        tail += f"｜更多：/agent {sid} --limit {min(total, 500)}"
    out.append(tail + "）")
    if state in ("running", "pending"):
        out.append("（仍在运行，以上为当前进度）")
    return out


def print_lines(lines: List[str]) -> None:
    """流内打印块：有活跃 StreamView → 走 print_block（保序）；否则普通 print。"""
    rows = [str(x) for x in (lines or [])]
    if not rows:
        return
    try:
        from cli.stream_view import active_stream_view
        view = active_stream_view()
    except Exception:
        view = None
    if view is not None:
        view.print_block(rows)
        return
    for ln in rows:
        print(ln)


async def show_agent(session_id: str, detail: str = "flow", limit: int = 40) -> None:
    """CLI 入口：读 + 打。"""
    print_lines(await read_agent_lines(session_id, detail=detail, limit=limit))


async def show_recent(limit: int = 8) -> None:
    """`/agent list`：最近子代理列表（带序号）。"""
    print_lines(render_recent(recent_agents(limit)))


async def show_latest(detail: str = "flow", limit: int = 40) -> None:
    """裸 `/agent`：直接看最近一个子代理的流水 — 不用记 id。"""
    rows = recent_agents(1)
    if not rows:
        print_lines(render_recent([]))
        return
    sid = rows[0]["session_id"]
    print_lines([f"（最近一个子代理 · {sid[:8]}；/agent list 看全部，"
                 f"/agent {sid[:8]} 可再查）"])
    print_lines(await read_agent_lines(sid, detail=detail, limit=limit))
