"""ConversationLedger — 全量对话账本（Hermes 模式）

定位（与 STM/向量库的分工）：
  - STM 短期记忆: 本次会话的"工作台"，可压缩可撕页（B1 会话边界管注入）
  - 向量库:       LLM 提炼后的"有用知识"（偏好/事实/经验）
  - 账本(本文件):  对话原文的"档案室"，append-only 永不删改——
                  STM 撕掉的页、向量库提炼漏掉的细节，这里都翻得回来

存储格式:
  ~/.小雷版小龙虾/history/{user_id}/YYYY-MM.jsonl
  一行一条 JSON: {"ts","session_id","role","content","task"}
  只增不删。按月分文件避免单文件无限膨胀。

读路径:
  search(query, user_id)  → 关键词搜索账本，返回命中条目（含时间/会话/角色）
  recent(user_id, limit)  → 最近 N 条（跨会话回看）

工具入口: tool_registry.search_history → _handle_search_history
"""

import json
import logging
import math
import os
import re
import hashlib
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from ..paths import data_path
HISTORY_ROOT = data_path("history")

# 单条 content 截断上限——账本是"指路牌"不是"全文转储"，
# 太长的条目（如 2 万字文件写入的 echo）截断存储，需要全文 agent 再 read_file 原产物
MAX_ENTRY_CHARS = 2000

# 全量真相源路径（C1 / JSONL 单一真相源）的封顶口径：
#   - canonical（user/assistant/system/其它）：不截断（账本是会话的完整事件流）
#   - tool：结果封顶 8000（全文 spill 已在 ~/.xiaolei/truncated/ + SQLite full_result，不重复存）
#   - llm_round：机器心跳保持 2000（与"全量对话"无关，是轮次度量）
_FULL_TOOL_CAP = 8000
_LLM_ROUND_CAP = 2000


def _content_cap(role: str, full: bool) -> Optional[int]:
    """按角色 + 是否全量路径决定 content 截断上限（None=不截断）。"""
    if full:
        if role == "llm_round":
            return _LLM_ROUND_CAP
        if role == "tool":
            return _FULL_TOOL_CAP
        return None  # canonical：不截断
    return MAX_ENTRY_CHARS


def _safe_user_id(user_id: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_\-.@]+", "_", user_id)[:64]


# ── 2026-11-18: 同秒重复写兜底 (10:32 现场"最终答案 ×3"的根因防线) ──
# 同一进程内 react_core 有多个写口 (_ledger_log_module 文本轮 / _ledger_log_final_answer
# 收尾去重 / 收口直写) 各写各的, 互不共享去重标志 → 同一段 final_answer 连落 3 条。
# 这里在**账本层**做进程内兜底: 同 (session, role, 内容) 在 _DEDUPE_WINDOW_S 内
# 只落第一条。只限 user/assistant (tool/llm_round 每条都是独立数据点, 不吞)。
# 跨进程/跨会话的合法重复写不受影响 (窗口 120s, 且只看同 sid 同内容)。
_DEDUPE_WINDOW_S = 120.0
_DedupeKey = Tuple[str, str, str]  # (session_id, role, sha1)
_recent_writes: "OrderedDict[_DedupeKey, float]" = OrderedDict()
_DEDUPE_MAX = 2048
_dedupe_lock = threading.Lock()


def _dedupe_check(session_id: str, role: str, content: str) -> bool:
    """同 (sid, role, 内容) 窗口内刚写过 → True (本次写入应跳过)"""
    if role not in ("user", "assistant"):
        return False
    key: _DedupeKey = (
        str(session_id or ""), role,
        hashlib.sha1(str(content).encode("utf-8", "replace")).hexdigest())
    now = time.time()
    with _dedupe_lock:
        last = _recent_writes.get(key)
        if last is not None and (now - last) < _DEDUPE_WINDOW_S:
            return True
        _recent_writes[key] = now
        _recent_writes.move_to_end(key)
        while len(_recent_writes) > _DEDUPE_MAX:
            _recent_writes.popitem(last=False)
        return False


def _ledger_dir(user_id: str) -> Path:
    return HISTORY_ROOT / _safe_user_id(user_id)


def _month_file(user_id: str, dt: Optional[datetime] = None) -> Path:
    dt = dt or datetime.now()
    return _ledger_dir(user_id) / f"{dt.strftime('%Y-%m')}.jsonl"


def _all_ledger_files(user_id: str) -> List[Path]:
    d = _ledger_dir(user_id)
    if not d.exists():
        return []
    return sorted(d.glob("*.jsonl"))


# ── 会话偏移索引 sidecar（C11 /switch 切换显示优化）─────────────────────────
# 每份月账本 <YYYY-MM>.jsonl 旁边维护一个 <YYYY-MM>.jsonl.idx sidecar，
# 每行 `<session_id>\t<byte_offset>`，记录该会话各条目在账本里的字节偏移。
# session_entries 命中索引时仅 seek 相关行，避免全量扫描整月 JSONL。
# append_entry 写入账本后同步追加索引，保持索引与账本同步。
# 缺失索引时首次 session_entries 会全量扫描并一次性建立索引（单次成本）。


def _index_path(month_file: Path) -> Path:
    """会话偏移索引 sidecar 路径：<month_file>.jsonl.idx"""
    return Path(str(month_file) + ".idx")


def _read_index(month_file: Path) -> Dict[str, List[int]]:
    """读取索引文件，返回 {session_id: [byte_offset, ...]}。

    格式：每行 `<session_id>\t<byte_offset>`，与月账本逐行对应。
    缺失或损坏时返回空 dict，调用方回落全量扫描。
    """
    idx: Dict[str, List[int]] = {}
    ip = _index_path(month_file)
    if not ip.exists():
        return idx
    try:
        with open(ip, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                parts = line.split("\t", 1)
                if len(parts) != 2:
                    continue
                sid, off_str = parts
                try:
                    off = int(off_str)
                except ValueError:
                    continue
                idx.setdefault(sid, []).append(off)
    except OSError:
        return {}
    return idx


def _append_to_index(month_file: Path, session_id: str, byte_offset: int) -> None:
    """向索引 sidecar 追加一条映射（append_entry 写入账本后调用）。"""
    ip = _index_path(month_file)
    try:
        with open(ip, "a", encoding="utf-8") as f:
            f.write(f"{session_id}\t{byte_offset}\n")
    except OSError:
        pass


def _build_index_if_missing(month_file: Path) -> None:
    """若索引 sidecar 不存在，扫描月账本并一次性建立索引。

    单次全量扫描成本，建立后后续 session_entries 均命中索引。
    """
    ip = _index_path(month_file)
    if ip.exists():
        return
    try:
        index_lines: List[str] = []
        with open(month_file, encoding="utf-8") as f:
            while True:
                off = f.tell()
                line = f.readline()
                if not line:
                    break
                line_stripped = line.strip()
                if not line_stripped:
                    continue
                try:
                    e = json.loads(line_stripped)
                except json.JSONDecodeError:
                    continue
                sid = str(e.get("session_id", ""))
                if sid:
                    index_lines.append(f"{sid}\t{off}\n")
        with open(ip, "w", encoding="utf-8") as idx:
            idx.writelines(index_lines)
    except OSError:
        pass


def append_entry(user_id: str, session_id: str, role: str,
                 content: str, task: str = "",
                 tool: str = "", tool_success: Optional[bool] = None,
                 tool_args: str = "", *, full: bool = False,
                 kind: str = "",
                 meta: Optional[Dict[str, Any]] = None) -> None:
    """追加一条对话记录到账本（append-only，永不删改）

    role="tool" 时带工具流水元数据（V2 修复 4B.1）：
    - tool: 工具名（execute_shell / write_file / ...）
    - tool_success: 成功与否（None=未记录）
    - tool_args: 关键参数摘要（command/path 前 200 字），让账本能回答
      "之前改了什么文件/跑了什么命令"（对标 Hermes 软归档可追溯）

    2026-11-09：**只要给了 tool 名就落元数据，不再限定 role="tool"**。
    质检门要把「交付验收未通过/通过」写成 role="system" 的判定记录，
    旧条件会把这些元数据静默丢掉（JSONL 里只剩正文），事后无法按
    `tool=quality_gate` 过滤"谁被验收员拦过"。

    full=True（C1 / JSONL 单一真相源）：canonical 行不截断、tool 封顶 8000、
    llm_round 保持 2000，并打 `"full": true` 标记。旧读端忽略该字段（向后兼容）；
    full=False（默认）维持旧 2000 字截断行为。

    失败静默——账本是兜底设施，绝不能因为它挡住主流程。

    2026-11-18: user/assistant 同 (sid, 内容) 窗口内重复写被 `_dedupe_check`
    吞掉 (多出口连写同一 final_answer 的兜底, 见模块内注释); tool/llm_round 不受影响。
    """
    if not user_id or not content:
        return
    if _dedupe_check(session_id, role, content):
        return
    try:
        d = _ledger_dir(user_id)
        d.mkdir(parents=True, exist_ok=True)
        cap = _content_cap(role, full)
        content = str(content)
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "session_id": session_id,
            "role": role,
            "content": content[:cap] if cap is not None else content,
            "task": str(task)[:200],
        }
        if kind:
            entry["kind"] = kind
        if full:
            entry["full"] = True
        if tool:
            entry["tool"] = str(tool)[:64]
            if tool_success is not None:
                entry["tool_success"] = bool(tool_success)
            if tool_args:
                entry["tool_args"] = str(tool_args)[:200]
        if meta:
            entry["meta"] = {str(k): v for k, v in meta.items()}
        month_file = _month_file(user_id)
        entry_json = json.dumps(entry, ensure_ascii=False) + "\n"
        with open(month_file, "a", encoding="utf-8") as f:
            byte_offset = f.tell()
            f.write(entry_json)
        # 同步更新会话偏移索引 sidecar，供 session_entries 定点读取
        _append_to_index(month_file, session_id, byte_offset)
    except Exception as e:
        logger.debug(f"账本写入失败: {e}")


def _iter_entries(user_id: str, newest_first: bool = False):
    """遍历账本全部条目（按月文件顺序，文件内按行序）"""
    files = _all_ledger_files(user_id)
    if newest_first:
        files = list(reversed(files))
    for fp in files:
        try:
            with open(fp, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue
        except OSError:
            continue


def search(query: str, user_id: str, limit: int = 10,
           role: str = "") -> List[Dict]:
    """关键词搜索账本（大小写不敏感，多词 AND，BM25 式相关度排序）

    这是 agent "翻老账本" 的主入口——被问"上次说了什么/之前给过什么建议"
    时调 search_history 工具，返回带时间戳和会话 id 的原文条目。

    参考 Hermes hermes_state_search.py 的三件套（简化落地）：
    1. 多词 OR 降级：AND 全命中无结果时，退回"命中词最多"的条目
       （Hermes 教 agent 用 OR——这里直接内置，agent 不用学）
    2. 相关度排序：score = Σ(词频 × IDF) × role权重，替代纯时间倒序，
       治"高频词把真建议挤掉"
    3. 0 命中引导：结果交给 format_hits 输出换词建议（学 Hermes 的
       "No matching sessions found. FTS5 ANDs all terms..."）
    """
    if not query.strip():
        return []
    terms = [t.lower() for t in query.split() if t.strip()]
    if not terms:
        return []

    # ── 第一遍：全量扫描，收集候选 + 计算 IDF ──
    # （3000 条 ~2ms 级，线性扫可承受；真到 GB 级再考虑 FTS5）
    candidates: List[Dict] = []
    doc_freq: Dict[str, int] = {}
    for e in _iter_entries(user_id):
        if role and e.get("role", "") != role:
            continue
        text = f"{e.get('content','')} {e.get('task','')}".lower()
        matched = [t for t in terms if t in text]
        if not matched:
            continue
        candidates.append({"_entry": e, "_text": text, "_matched": matched})
        for t in set(matched):
            doc_freq[t] = doc_freq.get(t, 0) + 1

    if not candidates:
        return []

    # ── 第二遍：打分排序 ──
    # score = Σ_t (tf_t × idf_t) × role_boost × recency_boost
    #   tf  = 该词在条目里出现次数（信息量）
    #   idf = log(1 + N/df)  稀有词权重大（"redis" >> "优化"）
    #   role_boost = 用户原话 ×1.3（"上次我说了什么"场景优先命中 user 行）
    #   recency    = 越新 ×越高（同分时新的在前），上限 ×1.2 不喧宾夺主
    total_docs = max(1, len(candidates))
    newest_ts = candidates[-1]["_entry"].get("ts", "")
    scored: List[Tuple[float, Dict[str, Any]]] = []
    for c in candidates:
        e, text = c["_entry"], c["_text"]
        score = 0.0
        for t in terms:
            tf = text.count(t)
            if tf == 0:
                continue
            idf = math.log(1 + total_docs / max(1, doc_freq.get(t, 1)))
            score += tf * idf
        if not score:
            continue
        if e.get("role") == "user":
            score *= 1.3
        ts = e.get("ts", "")
        if ts and newest_ts and ts[:7] == newest_ts[:7]:
            score *= 1.1
        scored.append((score, c["_entry"]))

    scored.sort(key=lambda x: -x[0])
    hits = [e for _, e in scored[:limit]]
    return hits


def search_or_fallback(query: str, user_id: str, limit: int = 10,
                       role: str = "") -> List[Dict]:
    """search 的 OR 降级版：AND 无结果时按"命中词数"再捞一轮

    Hermes 的查询语法让 agent 自己写 OR；这里内置到代码里——
    "数据库 太慢 优化" 搜不到（原文说"查询接口"）时，命中 1-2 个词的
    条目仍能捞回来，弱化软肋1/软肋2（同义词/错别字）的伤害。
    """
    hits = search(query, user_id, limit=limit, role=role)
    if hits:
        return hits
    terms = [t.lower() for t in query.split() if t.strip()]
    if len(terms) <= 1:
        return []
    return search(" OR ".join(terms), user_id, limit=limit, role=role)


def recent(user_id: str, limit: int = 20, session_id: str = "",
           exclude_btw: bool = False) -> List[Dict]:
    """最近 N 条（可按会话过滤）——"上次我们聊到哪了"场景

    修复: 取的是"最新 N 条"——先全量收集再取尾部（同月文件内行序是
    时间正序，仅倒月文件序不够）。

    exclude_btw: 过滤 meta.btw=True 的插话备注 (2026-11-17 /btw P1) —
    task_continuation 的 <任务接续> 块构造时传 True, 防插话污染跨会话续接快照。
    """
    out: List[Dict] = []
    for e in _iter_entries(user_id):
        if session_id and e.get("session_id", "") != session_id:
            continue
        if exclude_btw and (e.get("meta") or {}).get("btw"):
            continue
        out.append(e)
    return out[-limit:] if limit and len(out) > limit else out


def stats(user_id: str) -> Dict:
    files = _all_ledger_files(user_id)
    total = sum(1 for _ in _iter_entries(user_id))
    span = f"{files[0].stem} ~ {files[-1].stem}" if files else "空"
    return {"files": len(files), "entries": total, "span": span}


def session_entries(
    session_id: str, user_id: str, newest_first: bool = False
) -> List[Dict]:
    """读取某会话的全部账本条目 (跨月文件, 按 session_id 过滤).

    用于"切回这个对话时再把它弄回来": 把一个会话的全部事件流
    (user/assistant/tool 及工具元数据) 拎出来, 交给恢复/续接层消费。

    优化：对每份月账本维护 sidecar 索引文件（<file>.jsonl.idx），
    记录 session_id → 字节偏移。命中索引时仅读取该会话相关行，
    避免全量扫描整月 JSONL（C11 /switch 切换的热路径）。索引缺失时
    首次会全量扫描并一次性建立索引；append_entry 会同步追加索引，
    保持与账本同步。
    """
    out: List[Dict] = []
    target = str(session_id)
    files = _all_ledger_files(user_id)
    if newest_first:
        files = list(reversed(files))
    for fp in files:
        idx = _read_index(fp)
        offsets = idx.get(target, [])
        if offsets:
            # 索引命中：仅定位该会话的相关行，避免读整文件
            # newest_first 仅反转月文件顺序（与 _iter_entries 一致），单月内按行序
            try:
                with open(fp, encoding="utf-8") as f:
                    for off in offsets:
                        f.seek(off)
                        line = f.readline()
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            out.append(json.loads(line))
                        except json.JSONDecodeError:
                            continue
            except OSError:
                continue
        else:
            # 索引缺失或未命中：全量扫描，顺便建立索引（单次成本）
            try:
                index_lines: List[str] = []
                with open(fp, encoding="utf-8") as f:
                    while True:
                        off = f.tell()
                        line = f.readline()
                        if not line:
                            break
                        line_stripped = line.strip()
                        if not line_stripped:
                            continue
                        try:
                            e = json.loads(line_stripped)
                        except json.JSONDecodeError:
                            continue
                        sid = str(e.get("session_id", ""))
                        if sid:
                            index_lines.append(f"{sid}\t{off}\n")
                        if sid == target:
                            out.append(e)
                # 写入索引 sidecar（索引只是缓存，写入失败不影响全量扫描）
                ip = _index_path(fp)
                with open(ip, "w", encoding="utf-8") as idx:
                    idx.writelines(index_lines)
            except Exception:
                continue
    return out


def list_sessions(user_id: str) -> Dict[str, Dict[str, Any]]:
    """C11 (2026-11-18): /switch 列表口 JSONL 真相源 —— 列出账本里全部会话。

    返回 {sid: {"count": N, "first_ts": str, "last_ts": str, "task": str}}。
    - task = 该会话最近一条非空 task 字段 (账本条目自带, 写口已填 task[:200]);
      没有就回退到该会话 user 条目原文前 80 字 (会话"标题"从账本自身来)。
    - 调用方 (ConversationThreadManager.session_overview) 拿它补 SQLite
      sessions 表漏掉的会话 —— C10 停写 sessions 表后, 新 agent 会话
      (urandom sid) 只活在账本里, 旧列表口看不见 (10:32 用户现场)。

    全量扫月文件, O(总条目); 只在 /switch 列表渲染时调 (不按 key 热路径)。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for e in _iter_entries(user_id):
        sid = str(e.get("session_id") or "")
        if not sid:
            continue
        rec = out.setdefault(
            sid, {"count": 0, "first_ts": "", "last_ts": "", "task": ""})
        rec["count"] += 1
        ts = str(e.get("ts") or "")
        if ts:
            if not rec["first_ts"] or ts < rec["first_ts"]:
                rec["first_ts"] = ts
            if ts > rec["last_ts"]:
                rec["last_ts"] = ts
        task = str(e.get("task") or "").strip()
        if task:
            rec["task"] = task
        elif rec["task"] == "" and str(e.get("role")) == "user":
            rec["task"] = str(e.get("content") or "")[:80]
    return out


def list_all_sessions() -> Dict[str, Dict[str, Any]]:
    """C11: 跨全部用户目录列会话 —— /switch 列表口不按单用户 (它读的是"所有会话")。

    返回 {sid: {...}} (合并各 user 桶; sid 全局唯一, 撞 key 先到先得不覆盖)。
    """
    out: Dict[str, Dict[str, Any]] = {}
    try:
        if not HISTORY_ROOT.is_dir():
            return out
        for user_dir in sorted(HISTORY_ROOT.iterdir()):
            if not user_dir.is_dir():
                continue
            for sid, rec in list_sessions(user_dir.name).items():
                out.setdefault(sid, rec)
    except Exception:
        pass
    return out


def export_session_jsonl(
    session_id: str, user_id: str, out_path: str
) -> Dict[str, int]:
    """把某会话的全部条目导出为一份独立的 per-session JSONL 文件.

    与月账本并存: 月账本是全部会话按月混排的"总账", 此处按会话拆出一份
    独立 JSONL, 方便归档、备份或在切换对话时整批回放。返回写入统计。
    """
    entries = session_entries(session_id, user_id, newest_first=False)
    p = Path(out_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with open(p, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
            written += 1
    return {"session_id": session_id, "entries": written, "path": str(p)}


# ── C8: SQLite messages 读口 JSONL-first 兼容视图 ─────────────────────────
# 账本是单一真相源（C1 全量保真 + C7 子代理工具行也进账本），但
# orchestrator 机械交代 / agent_peek / subagent_view / read_agent_history /
# export_from_store 五个读口仍读 SQLite `messages`。以下兼容视图把账本条目
# 洗成 SQLite 行形状（{role, content, seq, created_at, tool_data}），让读口
# "账本优先、空才落 SQLite"，老会话（无账本）行为不变。

#: 对话角色白名单**单一来源**（gap 6 收敛, 2026-11-19）: 人话/助手话/工具流水,
#: `llm_round` 等机器角色全部剔除。消费方: 本模块 C8 兼容视图 + 跨用户桶计数 +
#: `cli/handlers/session_handler` C11 铺屏清洗 —— 改口径只许改这里。
#:
#: **与 `conversation_threads._HISTORY_ROLES` (user/assistant, 无 tool) 不是同一
#: 概念**: 那是「模型上下文回灌」白名单 (工具流水不进 chat_history, 故意排除),
#: 不许收敛进这里 (会破回灌语义)。守卫 test_regress_dialog_roles_single_source。
DIALOG_ROLES = ("user", "assistant", "tool")


def session_rows_compat(
    session_id: str, user_id: str,
    limit: Optional[int] = None, offset: int = 0,
) -> List[Dict[str, Any]]:
    """账本 → SQLite messages 行形状兼容视图（C8 读口翻转单一来源）。

    行形状对齐既有消费方（`_format_step` / `_render_message` / 机械汇总
    原样用，零改动）：
      - `role` / `content`：原样；
      - `seq`：本会话账本内 1-based 位置（替代 SQLite seq 列，可当流式游标）；
      - `created_at`：条目 `ts`；
      - `tool_data`：tool 行 = `{tool_name, success, args}`（success 键对齐
        `safe_record_message` 落库口径），其它角色 = `{}`。
    `llm_round` 机器心跳不镜像（SQLite messages 里本来也没有）。
    offset/limit 语义与 `StandardSessionDB.get_messages` 一致（seq 正序切片）。
    """
    msgs = [e for e in session_entries(session_id, user_id)
            if str(e.get("role") or "") in DIALOG_ROLES]
    lo = max(0, int(offset or 0))
    hi = len(msgs) if limit is None else min(len(msgs), lo + max(0, int(limit)))
    rows: List[Dict[str, Any]] = []
    for i, e in enumerate(msgs[lo:hi], start=lo + 1):
        role = str(e.get("role") or "")
        if role == "tool":
            td: Dict[str, Any] = {"tool_name": str(e.get("tool") or "")}
            if e.get("tool_success") is not None:
                td["success"] = bool(e.get("tool_success"))
            if e.get("tool_args"):
                td["args"] = str(e.get("tool_args"))
        else:
            td = {}
        rows.append({
            "role": role,
            "content": str(e.get("content") or ""),
            "seq": i,
            "created_at": e.get("ts") or "",
            "tool_data": td,
        })
    return rows


def _all_user_dirs() -> List[str]:
    """HISTORY_ROOT 下的用户目录列表（子代理读口不知落在哪个用户桶）。

    动态读模块级 HISTORY_ROOT（测试 monkeypatch 成 tmp 目录后仍有效）。
    """
    root = HISTORY_ROOT
    try:
        if not root or not Path(root).exists():
            return []
        return sorted(d.name for d in Path(root).iterdir() if d.is_dir())
    except OSError:
        return []


def count_session_entries_any_user(session_id: str) -> int:
    """跨用户桶数某会话的账本行数（C8 源选择/尾注用）。全桶空 → 0。"""
    for u in _all_user_dirs():
        n = len([e for e in session_entries(session_id, u)
                 if str(e.get("role") or "") in DIALOG_ROLES])
        if n:
            return n
    return 0


def session_rows_any_user(
    session_id: str,
    limit: Optional[int] = None, offset: int = 0,
) -> List[Dict[str, Any]]:
    """子代理/agent 读口 JSONL-first 缝：不指定用户桶，扫 HISTORY_ROOT 各用户目录。

    一个会话的账本条目只落在一个用户目录（C7：子代理 ctx.user_id 可能为空
    → "default_user"），首个非空桶胜出；全空 → []（读口据此落 SQLite 兜底）。
    流式游标（subagent_view.watch）用它替代 SQLite seq 游标：offset = 已显示
    条数，seq 语义由 `session_rows_compat` 保持 1-based 位置，调用方代码不变。
    """
    for u in _all_user_dirs():
        rows = session_rows_compat(session_id, u, limit=limit, offset=offset)
        if rows:
            return rows
    return []


def _extract_anchors(hits: List[Dict]) -> Dict[str, Any]:
    """从命中条目抽"确定性锚点"(对标 Hermes H2, 零 LLM)。

    返回:
      user_task:   最近 user 原话(未决任务, 逐字, 最多1条)
      files:       命中里出现的路径(涉及文件, 去重)
      conclusions: 命中里含"已生成/完成/报错/失败"的关键句(结论锚点, 最多5)
    """
    import re as _re
    user_task = ""
    files: List[str] = []
    conclusions: List[str] = []

    # 最近 user 原话(从最新往前, 第一条非空 user 即未决任务)
    for e in reversed(hits):
        c = str(e.get("content", ""))
        if e.get("role") == "user" and c.strip():
            user_task = c[:300]
            break

    _concl_re = _re.compile(
        r"(?i)(已生成|已完成|成功|✅|报错|失败|error|fail|exception)"
    )
    for e in hits:
        c = str(e.get("content", ""))
        if not c.strip():
            continue
        # 涉及文件
        for p in _re.findall(r"/[\w./-]+", c):
            if p not in files:
                files.append(p)
        # 结论(含完成/报错信号)
        if _concl_re.search(c):
            conclusions.append(c[:150])
        if len(conclusions) >= 5:
            break
    # 文件去重保序
    files = list(dict.fromkeys(files))[:8]

    return {
        "user_task": user_task,
        "files": files,
        "conclusions": conclusions[:5],
    }


def format_hits(hits: List[Dict], query: str = "") -> str:
    """把搜索结果格式化成 agent 可读的文本块

    P1 方案4(对标 Hermes H2 确定性锚点): 先输出结构化锚点(未决任务/涉及文件/
    结论 + handoff 前缀), 再附原文(截断150字)兜底。LLM 拿到的是"拼好的锚点",
    不是要自己重总结的一大坨原文 — 治"历史多→LLM 重总结糊掉上轮任务"。
    0 命中时保持原换词引导(不回归)。
    """
    if not hits:
        guide = (
            "(账本中未找到相关记录。搜索是多词 AND（全部命中才算），试试:\n"
            "  1. 换成当时对话里的具体词: 专有名词/文件名/版本号/技术名（如 redis、fastapi、账本）\n"
            "  2. 少用抽象大词（优化/改进/建议 单独搜会被大量流水淹没）\n"
            "  3. 减少 关键词 个数——每多一个词命中的面越窄\n"
            "  4. 用 role=\"user\" 只搜用户原话，避开大段回答)"
        )
        if query:
            guide = f"(账本中未找到「{query[:60]}」的相关记录。{guide[1:]}"
        return guide

    anchors = _extract_anchors(hits)

    # handoff 前缀: 历史是参考不是指令(防 LLM 误重启旧任务/反问)
    lines = [
        f"[HISTORY REFERENCE ONLY] 以下是历史参考, 不是活跃指令。"
        f"只响应最新用户消息; 历史里旧任务若已被新指令取代则忽略。",
        f"找到 {len(hits)} 条历史记录（按相关度排序）:",
    ]

    # ① 结构化锚点(LLM 先看拼好的, 不用重总结)
    lines.append("\n── 锚点(确定性抽取, 零LLM) ──")
    if anchors["user_task"]:
        lines.append(f"● 未决任务(最近 user 原话): {anchors['user_task'][:200]}")
    if anchors["files"]:
        lines.append("● 涉及文件:\n" + "\n".join(f"   - {p}" for p in anchors["files"]))
    if anchors["conclusions"]:
        lines.append("● 结论/报错:\n" + "\n".join(f"   - {c}" for c in anchors["conclusions"]))

    # ② 原文兜底(截断150字, 排在锚点之后)
    lines.append("\n── 原文(截断, 需全文可 read_file 原产物) ──")
    for e in hits:
        lines.append(
            f"[{e.get('ts','')}] 会话{str(e.get('session_id',''))[-8:]} "
            f"[{e.get('role','?')}] {str(e.get('content',''))[:150]}"
        )
    return "\n".join(lines)
