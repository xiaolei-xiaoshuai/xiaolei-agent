"""统一断点装订层 — 2026-12-18 P0-C（checkpoint 战略：单一断点对象）

## 为什么有这一层

checkpoint 普查（Hermes 2026-12-19 全景普查）发现三套系统各记各的：
A 影子 git（`core/services/checkpoints.py`，活）、D 任务段（turn_summary 便签）、
E 事实账本（`fact_ledger.facts.json`）。读侧（`/resume`/自动续跑）只吃 A，
而"哪条没通过 / 剩哪些没做"的判词散落在 E 和 D 里 —— 断点真相没装订在一起。

本模块是**薄装订层，不造新数据**：把同一 run 的 A git sha + D 任务段 + E
事实账本 + 对话账本 offset 打进一份 `runs/<sid>/checkpoints/cp_<N>.json`。
读侧本轮先不迁移（`/resume` 仍走 A 的影子 git，24 例守卫在），下一轮 P1
再做 B/C 退役 + 读侧切到统一对象。

## 字段（`cp_N.json`）

```
{
  "cp": N,                     # 本会话递增序号（扫描目录定 N+1）
  "ts": "...",                 # UTC ISO
  "exit_reason": "...",
  "git_sha": "abc123…" | null, # A 影子 git 的 checkpoint id（同源 snapshot() 返回 row.id）
  "git_label": "turn exit=...",
  "task": { "task": "...", "exit_reason": "...", "completed": bool,
            "summary": "...", "todos": [...] },   # D：turn_summary 当前段（含 facts 投影）
  "facts": {...} | null,       # E：fact_ledger.current(ctx)（开关关时 null）
  "ledger_offset": N,          # 对话账本（conversation_ledger）本会话已落条目数
                               # 读侧据此"只补读断点之后的流水"，不必重扫全账本
  "workdir": "..."
}
```

## 红线（best-effort，对齐 A 的降级口径）

- 主代理才写（`_is_subagent` 跳过）；sid 缺失跳过；
- 任何子环节（git / turn_summary / fact_ledger / conversation_ledger）失败 →
  该字段 null/缺省，**装订本身永不抛**、绝不影响 `_persist_run_state` 收尾；
- 原子写（tmp + replace），半成品 cp_N.json 不会出现在读侧。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

_CP_DIR = "checkpoints"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sid_of(ctx: Any) -> str:
    return str(getattr(ctx, "_session_id", "") or "").strip()


def _is_subagent(ctx: Any) -> bool:
    return bool(getattr(ctx, "_is_subagent", False))


def _cp_dir(sid: str) -> Optional[Path]:
    try:
        from core.memory import run_state as _rs
        d = _rs.run_dir(sid) / _CP_DIR
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        return None


def _next_cp_no(d: Path) -> int:
    """扫描目录里既有 cp_<N>.json 定 max(N)+1（原子写 + 单进程收尾，无竞态面）。"""
    try:
        best = 0
        for p in d.glob("cp_*.json"):
            stem = p.stem[3:]
            if stem.isdigit():
                best = max(best, int(stem))
        return best + 1
    except Exception:
        return 1


def _git_sha_row(ctx: Any, exit_reason: str) -> Optional[dict]:
    """A 影子 git 的最近一行（run_state 收尾 ④ 已 snapshot 过，这里只读 meta，
    保证与 A 同源、不重复 commit）。"""
    try:
        from core.services.checkpoints import list_checkpoints

        _stable_sid = _stable_checkpoint_sid(ctx)
        rows = list_checkpoints(_stable_sid)
        if rows:
            row = rows[0]
            return {"sha": str(row.get("id") or ""), "label": str(row.get("label") or ""),
                    "ts": str(row.get("ts") or "")}
    except Exception:
        pass
    return None


def _stable_checkpoint_sid(ctx: Any) -> str:
    """与 react_core._stable_checkpoint_sid 同口径（稳定值=解析后 cwd 的 sid），
    读不到就退回会话 sid。"""
    try:
        from core.multi_agent_v2.agents.react_core import _stable_checkpoint_sid as _f
        return str(_f(ctx))
    except Exception:
        return _sid_of(ctx)


def _task_segment(sid: str) -> Optional[dict]:
    """D 任务段：turn_summary 便签的当前段（含 12-17 起的 facts 投影）。"""
    try:
        from core.multi_agent_v2.agents.turn_summary import load_turn_summary

        loaded = load_turn_summary(sid)
        if not loaded:
            return None
        # load_turn_summary 返回 {"body", "meta"}；段在 meta.tasks（最后一段=当前）
        tasks = (loaded.get("meta") or {}).get("tasks") or []
        if not tasks:
            return None
        seg = tasks[-1]
        if not isinstance(seg, dict):
            return None
        return {
            "task": str(seg.get("task") or "")[:200],
            "exit_reason": str(seg.get("exit_reason") or ""),
            "completed": bool(seg.get("completed", False)),
            "summary": str(seg.get("summary") or "")[:400],
            "todos": seg.get("todos") or [],
            "facts": seg.get("facts"),
        }
    except Exception:
        return None


def _facts_now(ctx: Any) -> Optional[dict]:
    """E 事实账本当前帧（开关关时 current() 本身返回 None，照实 null）。"""
    try:
        from core.memory import fact_ledger as _fl
        return _fl.current(ctx)
    except Exception:
        return None


def _ledger_count(sid: str) -> int:
    """对话账本（conversation_ledger）本会话已落条目数（读侧"只补读断点之后"用）。"""
    try:
        from core.memory import conversation_ledger as _cl
        return len(_cl.session_entries(sid, ""))
    except Exception:
        return 0


def record_checkpoint(ctx: Any, exit_reason: str = "") -> Optional[Path]:
    """装订一份统一断点 → `runs/<sid>/checkpoints/cp_<N>.json`，返回路径。

    子代理 / 无 sid / run_dir 建不出来 → None（不写）。全程不抛。
    """
    sid = _sid_of(ctx)
    if not sid or _is_subagent(ctx):
        return None
    d = _cp_dir(sid)
    if d is None:
        return None

    _exit = str(exit_reason or getattr(ctx, "exit_reason", "") or "")
    rec: dict = {
        "cp": _next_cp_no(d),
        "ts": _now(),
        "exit_reason": _exit,
        "workdir": str(getattr(ctx, "_cwd", None) or os.getcwd() or ""),
        "git_sha": None,
        "git_label": "",
        "git_ts": "",
        "task": None,
        "facts": None,
        "ledger_offset": 0,
    }
    g = _git_sha_row(ctx, _exit)
    if g:
        rec["git_sha"] = g.get("sha") or None
        rec["git_label"] = g.get("label") or ""
        rec["git_ts"] = g.get("ts") or ""
    try:
        rec["task"] = _task_segment(sid)
    except Exception:
        rec["task"] = None
    try:
        rec["facts"] = _facts_now(ctx)
    except Exception:
        rec["facts"] = None
    try:
        rec["ledger_offset"] = _ledger_count(sid)
    except Exception:
        rec["ledger_offset"] = 0

    p = d / f"cp_{rec['cp']}.json"
    try:
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
        return p
    except Exception as e:
        logger.debug("checkpoint_unified 装订失败: %s", e)
        return None


def list_checkpoints(sid: str) -> list:
    """读侧：`runs/<sid>/checkpoints/` 下全部断点（cp 升序），全 best-effort。"""
    out: list = []
    try:
        from core.memory import run_state as _rs
        d = _rs.run_dir(sid) / _CP_DIR
        if not d.is_dir():
            return []
        for p in sorted(d.glob("cp_*.json")):
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue
    except Exception:
        pass
    return out


__all__ = ["record_checkpoint", "list_checkpoints"]
