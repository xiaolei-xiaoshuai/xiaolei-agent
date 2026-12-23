"""运行痕迹（run state）—— 把"干到哪了"落到磁盘上（2026-10-27 环境即记忆·第一步）

为什么要有这个模块
------------------
代码 agent 断了不怕，因为产物文件 + diff + 测试本身就在磁盘上，重读环境即可
恢复状态。我们的任务（搜索/调研/写报告）中途什么都不落盘，一断就只剩对话，
所以必须自己留痕。

本模块是 `runs/<session_id>/` 的**唯一读写入口**：

    runs/<sid>/
        task.md       原任务（开工写一次，之后不改 —— 不变的锚）
        notes.md      进度快照（每轮末覆盖；轮次/工具数/已写文件/最近几步）
        evidence.md   工具流水（每次工具一行，保留末 100 行）
        done          收尾标记（**只**在任务真的完成时创建）

纪律
----
- 只做 IO，不做判定：什么算"完成"由调用方（react_core._goal_completed）决定，
  这里只落盘。
- 永不抛：任何异常只 logger.debug。痕迹是兜底设施，不允许挡住主流程。
- 子代理不建目录（`ctx._is_subagent`）：每个子代理都建一份会让 runs/ 爆炸。
- 不复制工具结果原文：原文在 SQLite messages 里（主源），evidence.md 只是索引。

读取侧（`list_unfinished`）由 task_continuation 使用。

C10 翻转点（2026-11-18）：sessions 表停写后新 agent 会话不再有 SQLite 行，
旧「SQLite 主源」推导会静默漏掉 C10 之后的未完成会话。新读侧单一来源 =
`runs/<sid>/` 磁盘痕迹（exit_reason 写在 done 文件 / notes.md 里）+ JSONL
账本（补 task / last_ts），SQLite `unfinished_candidates` 降级为兼容兜底
（C10 之前的老会话 + web 桥会话仍走此路，已出现的 sid 不重复进）。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.paths import state_dir

logger = logging.getLogger(__name__)

_TASK_FILE = "task.md"
_NOTES_FILE = "notes.md"
_EVIDENCE_FILE = "evidence.md"
_DONE_FILE = "done"

_EVIDENCE_MAX_LINES = 100
_ARG_BRIEF_CHARS = 80

# 明显不是"用户的活"的会话 —— 不列进 `-c list`（否则真任务会被测试残渣埋掉）:
#   ex_* / democont* / ui_e2e* : 压测与 e2e 造的假会话 id
#   <workflow_context> / "You are a" : workflow 子阶段 + 子代理系统提示词
_NOISE_SID_PREFIXES = ("ex_", "democont", "ui_e2e", "test_", "sim_")
_NOISE_TASK_PREFIXES = (
    "<workflow_context>", "<之前的对话", "You are a", "You are an",
)



# ── 路径 ────────────────────────────────────────────────────────────────────

def runs_root() -> Path:
    return state_dir() / "runs"


def run_dir(sid: str) -> Path:
    return runs_root() / str(sid)


def is_run_dir(sid: str) -> bool:
    if not sid:
        return False
    try:
        return run_dir(sid).is_dir()
    except Exception:
        return False


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _writable(ctx) -> str:
    """返回可用于落盘的 sid；不该写（子代理/无会话）时返回空串。"""
    if ctx is None or getattr(ctx, "_is_subagent", False):
        return ""
    return str(getattr(ctx, "_session_id", "") or "")


# ── 小工具 ──────────────────────────────────────────────────────────────────

def _brief_args(arguments: Any) -> str:
    """把工具参数压成一句人话（路径/命令优先，其余取第一个非空值）。"""
    if isinstance(arguments, dict):
        for key in ("path", "file_path", "filepath", "command", "query", "url", "task"):
            val = arguments.get(key)
            if val:
                return str(val)[:_ARG_BRIEF_CHARS].replace("\n", " ")
        for val in arguments.values():
            if isinstance(val, (str, int, float)) and str(val).strip():
                return str(val)[:_ARG_BRIEF_CHARS].replace("\n", " ")
        return ""
    if arguments is None:
        return ""
    return str(arguments)[:_ARG_BRIEF_CHARS].replace("\n", " ")


def _brief_result(result: Any, max_chars: int = 300) -> str:
    """把工具结果压成一句可读预览（截断，不抛），供 evidence.md 写入。

    原文仍在会话库 messages 表；evidence.md 只留一条可直接肉眼核对的
    结果摘要，避免续接时必须翻 SQLite 才能知道这步到底跑出了什么。
    """
    try:
        text = json.dumps(result, ensure_ascii=False, default=str)
    except Exception:
        text = str(result)
    text = " ".join(str(text).split())
    if len(text) > max_chars:
        text = text[:max_chars] + "…"
    return text


def _files_written(ctx) -> List[str]:
    """从 TaskProgress 取"真实写过的文件"（与 goal 快照同源）。"""
    out: List[str] = []
    tp = getattr(ctx, "task_progress", None)
    for cap in (getattr(tp, "completed_capabilities", None) or []):
        if getattr(cap, "kind", "") != "file_written":
            continue
        path = (getattr(cap, "metadata", None) or {}).get("path")
        if path and path not in out:
            out.append(str(path))
    return out[:20]


def _recent_steps(ctx, n: int = 5) -> List[str]:
    rows: List[str] = []
    for rec in (getattr(ctx, "tool_results", None) or [])[-n:]:
        if not isinstance(rec, dict):
            continue
        call = rec.get("tool_call") or {}
        name = str(call.get("name") or "?")
        mark = "✅" if rec.get("success") else "❌"
        brief = _brief_args(call.get("arguments"))
        rows.append(f"{name} {mark}{(' ' + brief) if brief else ''}".strip())
    return rows


def _tool_counts(ctx) -> tuple:
    ok = fail = 0
    for rec in (getattr(ctx, "tool_results", None) or []):
        if not isinstance(rec, dict):
            continue
        if rec.get("success"):
            ok += 1
        else:
            fail += 1
    return ok, fail


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _render_notes(ctx, exit_reason: str = "") -> str:
    rounds_done = int(getattr(ctx, "react_depth", 0) or 0)
    max_rounds = int(getattr(ctx, "max_iterations", 0) or 0)
    ok, fail = _tool_counts(ctx)
    files = _files_written(ctx)
    note = str(getattr(ctx, "_goal_progress_note", "") or "").strip()

    lines = [
        "# 进度快照",
        f"- 更新: {_now()}",
        f"- 轮次: {rounds_done}/{max_rounds}",
        f"- 工具: 成功 {ok} / 失败 {fail}",
    ]
    if files:
        lines.append("- 已写文件: " + ", ".join(files[:5]))
    if note:
        lines.append(f"- 模型备注: {note[:300]}")
    if exit_reason:
        lines.append(f"- 收尾原因: {exit_reason}")
    steps = _recent_steps(ctx)
    if steps:
        lines.append("- 最近 5 步:")
        for i, step in enumerate(steps, 1):
            lines.append(f"  {i}. {step}")
    lines.append("")
    lines.append("（这是自动进度快照，供续接时先读它再动手；不要据此假设任务已完成。）")
    return "\n".join(lines)


# ── 写侧 ────────────────────────────────────────────────────────────────────

def init_run(task: str, sid: str) -> bool:
    """开工：写 task.md（幂等，已存在不覆盖 —— 原任务是不变的锚）+ 初始 notes.md。

    为什么初始 notes 也要写 (2026-10-27 真机): 以前 notes.md 只在"每轮跑完"才写，
    如果第 0 轮就被 Ctrl-C / 崩掉，续接时只有 task.md、看不到任何进度线索。
    现在开工就落一份"第 0 轮、还没动手"的快照 —— 有总比没有强，且不会被后续覆盖丢失。
    """
    if not sid:
        return False
    try:
        d = run_dir(sid)
        d.mkdir(parents=True, exist_ok=True)
        path = d / _TASK_FILE
        if not path.exists():
            _write_text(path, f"# 原任务\n\n{str(task or '').strip()}\n\n- 会话: {sid}\n- 开始: {_now()}\n")
        notes = d / _NOTES_FILE
        if not notes.exists():
            _write_text(notes, "\n".join([
                "# 进度快照",
                f"- 更新: {_now()}",
                "- 轮次: 0",
                "- 工具: 成功 0 / 失败 0",
                "- 状态: 刚开工（第 0 轮），还没有任何工具调用",
                "",
                "（这是自动进度快照，供续接时先读它再动手；不要据此假设任务已完成。）",
            ]) + "\n")
        return True
    except Exception as e:
        logger.debug(f"run_state.init_run skipped: {e}")
        return False


def checkpoint(ctx) -> bool:
    """每轮末落一次进度（覆盖写 notes.md + 合并 meta 里的机器字段）。"""
    sid = _writable(ctx)
    if not sid:
        return False
    try:
        d = run_dir(sid)
        d.mkdir(parents=True, exist_ok=True)
        _write_text(d / _NOTES_FILE, _render_notes(ctx))
    except Exception as e:
        logger.debug(f"run_state.checkpoint(notes) skipped: {e}")

    # 机器字段进 SQLite（读侧主源）——与 notes.md 由同一次调用写，天然同源
    try:
        from core.memory.session_db_standard import StandardSessionDB
        StandardSessionDB().patch_meta(
            sid,
            rounds_done=int(getattr(ctx, "react_depth", 0) or 0),
            max_rounds=int(getattr(ctx, "max_iterations", 0) or 0),
            files_written=_files_written(ctx),
            progress_note=str(getattr(ctx, "_goal_progress_note", "") or "")[:300],
        )
    except Exception as e:
        logger.debug(f"run_state.checkpoint(meta) skipped: {e}")
    return True


def append_evidence(ctx, tool_name: str, ok: bool, arguments: Any, result: Any) -> bool:
    """工具流水一行（追加；末 100 行截断）。记调用/参数/结果预览，原文在 SQLite。"""
    sid = _writable(ctx)
    if not sid:
        return False
    try:
        d = run_dir(sid)
        d.mkdir(parents=True, exist_ok=True)
        path = d / _EVIDENCE_FILE
        mark = "✅" if ok else "❌"
        brief = _brief_args(arguments)
        preview = _brief_result(result)
        line = f"- [{datetime.now().strftime('%H:%M:%S')}] {tool_name} {mark}"
        if brief:
            line += f" {brief}"
        if preview:
            line += f" | 结果: {preview}"
        line += "（原文见会话库）"

        old = []
        if path.exists():
            try:
                old = path.read_text(encoding="utf-8").splitlines()
            except Exception:
                old = []
        if not old:
            old = ["# 工具流水（调用 + 参数 + 结果预览；原文在会话库 messages 表）", ""]
        old.append(line)
        if len(old) > _EVIDENCE_MAX_LINES + 2:
            head, body = old[:2], old[2:]
            old = head + body[-_EVIDENCE_MAX_LINES:]
        _write_text(path, "\n".join(old) + "\n")
        return True
    except Exception as e:
        logger.debug(f"run_state.append_evidence skipped: {e}")
        return False


def finalize(ctx, exit_reason: str, completed: bool) -> bool:
    """收尾：notes.md 终版 + 状态/元数据落库。**同步**实现（取消路径不能 await）。"""
    sid = _writable(ctx)
    if not sid:
        return False
    try:
        _write_text(run_dir(sid) / _NOTES_FILE, _render_notes(ctx, exit_reason=exit_reason))
    except Exception as e:
        logger.debug(f"run_state.finalize(notes) skipped: {e}")
    try:
        from core.memory.session_db_standard import StandardSessionDB
        db = StandardSessionDB()
        db.patch_meta(
            sid,
            exit_reason=str(exit_reason or ""),
            rounds_done=int(getattr(ctx, "react_depth", 0) or 0),
            max_rounds=int(getattr(ctx, "max_iterations", 0) or 0),
            files_written=_files_written(ctx),
            progress_note=str(getattr(ctx, "_goal_progress_note", "") or "")[:300],
        )
        db.set_status(sid, "complete" if completed else "interrupted")
    except Exception as e:
        logger.debug(f"run_state.finalize(meta) skipped: {e}")
    return True


def mark_done(sid: str, exit_reason: str = "") -> bool:
    """建 done 标记 —— 清单读侧据此排除（"完成即消失"）。"""
    if not sid:
        return False
    try:
        _write_text(run_dir(sid) / _DONE_FILE, f"exit_reason: {exit_reason or ''}\nat: {_now()}\n")
        return True
    except Exception as e:
        logger.debug(f"run_state.mark_done skipped: {e}")
        return False


def is_done(sid: str) -> bool:
    if not sid:
        return False
    try:
        return (run_dir(sid) / _DONE_FILE).exists()
    except Exception:
        return False


# ── 读侧 ────────────────────────────────────────────────────────────────────

def is_noise_session(sid: str, task: str) -> bool:
    """这条会话是不是"明显不是用户的活"（测试残渣 / workflow 子阶段 / 子代理提示词）。

    只影响**清单展示与匹配**，不删任何数据。
    """
    if sid and str(sid).startswith(_NOISE_SID_PREFIXES):
        return True
    t = str(task or "").strip()
    if not t:
        return True
    return t.startswith(_NOISE_TASK_PREFIXES)


def list_unfinished(
    days: int = 14,
    limit: int = 50,
    reason_ok: Optional[Callable[[str], bool]] = None,
    project_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """把"没做完的会话"推导成 goal 快照形状（供 `-c` 复用）。

    C10 翻转（2026-11-18）：sessions 表停写后新 agent 会话（urandom sid）
    不再有 SQLite 行；旧「SQLite 主源」对新会话会静默漏掉。
    新读侧三源合并（去重以 sid 为准，先到先得）：

    ① runs/ 枚举（主源）：每个 `runs_root()` 子目录 = 有过运行痕迹的会话；
      exit_reason 从 done 文件 / notes.md `- 收尾原因:` 行取，没有则 "interrupted"；
      跳过 is_done(sid) / is_noise_session / btw_ 前缀 sid。
    ② 账本补 task / last_ts：`conversation_ledger.list_all_sessions()` 对
      ① 里没有的 sids 也扫一遍（账本有但 runs 无痕迹的老会话仍可列）。
    ③ SQLite `unfinished_candidates`（兼容兜底）：C10 之前有 sessions 行的老
      会话 + web 桥会话；已在 ①② 出现的不重复进，避免同一会话两条。

    `reason_ok` 由调用方注入（task_continuation._is_unfinished_exit_reason），
    避免本模块与它循环依赖。
    """
    out: List[Dict[str, Any]] = []
    seen_sids: set = set()

    # ── ① runs/ 枚举（主源）─────────────────────────────────────────────
    # exit_reason 来源优先级:
    #   a) done 文件里的 `exit_reason: xxx` 行（is_done=True 才读，排除完成类）
    #   b) notes.md `- 收尾原因: xxx` 行（finalize 写的）
    #   c) 都没有 → "interrupted"（中断硬杀，notes 没有收尾原因）
    try:
        from core.memory.conversation_ledger import list_all_sessions as _ledger_sessions
        ledger = _ledger_sessions()  # {sid: {task, last_ts, count}}
    except Exception:
        ledger = {}

    # 对账本里出现的每个 sid，检查是否有 runs/ 痕迹（① 源）
    # 账本扫全量 sids；runs 子目录扫 sids 不在账本里的（罕见，但保险）
    import os as _os
    _runs_root = runs_root()
    _all_sids: set = set(ledger.keys())
    if _runs_root.is_dir():
        try:
            for _sub in _runs_root.iterdir():
                if _sub.is_dir():
                    _all_sids.add(_sub.name)
        except Exception:
            pass

    for sid in sorted(_all_sids, key=lambda s: ledger.get(s, {}).get("last_ts", ""), reverse=True):
        if not sid or sid in seen_sids:
            continue
        # 排除: btw_ 前缀（btw 插话不是用户的活）/ 噪声 / 已 done
        if str(sid).startswith("btw_"):
            continue
        if is_done(sid):
            continue
        task_md_text = ""
        try:
            _p = run_dir(sid) / _TASK_FILE
            if _p.exists():
                task_md_text = _p.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            task_md_text = ""
        # task: 优先账本 task（最新），回退 task.md 首行（去掉 "# 原任务" 标题行）
        task = str((ledger.get(sid) or {}).get("task") or "").strip()
        if not task and task_md_text:
            # 取第一行非空非标题行
            for _line in task_md_text.splitlines():
                _l = _line.strip()
                if _l and not _l.startswith("#"):
                    task = _l
                    break
        # exit_reason: done 文件有 exit_reason 但 is_done=True 已排除（完成类）
        # 所以这里只读 notes.md 的收尾原因
        reason = ""
        try:
            _notes_p = run_dir(sid) / _NOTES_FILE
            if _notes_p.exists():
                for _line in _notes_p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if _line.startswith("- 收尾原因:"):
                        reason = _line.split(":", 1)[1].strip()
                        break
        except Exception:
            reason = ""
        if not reason:
            reason = "interrupted"
        if reason_ok is not None and not reason_ok(reason):
            continue
        # 噪声检测（task 可能为空 → 用 sid 判）
        if is_noise_session(sid, task):
            continue
        seen_sids.add(sid)
        last_ts = str((ledger.get(sid) or {}).get("last_ts") or "")
        out.append({
            "task": task,
            "exit_reason": reason,
            "rounds_done": 0,
            "max_rounds": 0,
            "progress_note": "",
            "files_written": [],
            "spill_refs": [],
            "session_id": sid,
            "saved_at": last_ts,
            "source": "ledger",
        })
        if len(out) >= limit:
            break

    # ── ② 账本补 task / last_ts（① 已处理，此处仅对「账本有、runs 无痕迹」补进）──
    # 逻辑已在 ① 的 for 循环里做了（`_all_sids` 含 ledger + runs 两边 sids，
    # 有 runs 痕迹的读 notes/done，没有的走 ledger last_ts），此处不重复。

    # ── ③ SQLite 兼容兜底（C10 之前的老会话）─────────────────────────
    # 老会话有 sessions 行、可能没有 runs/ 痕迹 → 走 SQLite 主源（旧路径），
    # 但已在 ①② 出现的不重复进（去重 by sid）。
    try:
        from core.memory.session_db_standard import StandardSessionDB
        rows = StandardSessionDB().unfinished_candidates(
            days=days, limit=limit, project_id=project_id)
    except Exception:
        rows = []

    for row in rows:
        sid = str(row.get("id") or "")
        if not sid or sid in seen_sids:
            continue
        meta = row.get("meta") or {}
        flags = row.get("flags") or {}
        if str(meta.get("source") or "") == "web":
            continue
        if flags.get("hidden"):
            continue
        if int(row.get("n_msgs") or 0) <= 0:
            continue
        if is_done(sid):
            continue
        task = str(meta.get("task") or "").strip()
        if is_noise_session(sid, task):
            continue
        reason = str(meta.get("exit_reason") or "").strip()
        if not reason:
            status = str(row.get("status") or "")
            reason = "interrupted" if status in ("running", "interrupted") else ""
        if not reason:
            continue
        if reason_ok is not None and not reason_ok(reason):
            continue
        seen_sids.add(sid)
        note = ""
        try:
            p = run_dir(sid) / _NOTES_FILE
            if p.exists():
                for _line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    if _line.startswith("- 模型备注:"):
                        note = _line.split(":", 1)[1].strip()
                        break
        except Exception:
            note = ""
        out.append({
            "task": task,
            "exit_reason": reason,
            "rounds_done": int(meta.get("rounds_done") or 0),
            "max_rounds": int(meta.get("max_rounds") or 0),
            "progress_note": str(meta.get("progress_note") or note or ""),
            "files_written": list(meta.get("files_written") or []),
            "spill_refs": list(meta.get("spill_refs") or []),
            "session_id": sid,
            "saved_at": str(row.get("updated_at") or ""),
            "source": "sqlite",
            "project_id": str(meta.get("project_id") or ""),
        })
        if len(out) >= limit:
            break
    return out
