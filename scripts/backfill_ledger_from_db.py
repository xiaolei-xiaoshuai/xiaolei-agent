#!/usr/bin/env python3
"""C5 / JSONL 单一真相源 — 一次性 backfill：把 SQLite-only 会话抬进 JSONL 账本。

C10 退役 (2026-11-18): 不再需要把 SQLite 数据回灌进 JSONL。SQLite 数据仅用于
web 桥（ui_session_bridge）和老会话兼容 —— 老会话读口走「账本零条目 → SQLite
兜底」（C2/C8 口径）即可自洽，backfill 退役。`backfill_from_db` / `main` 保留
签名（可 import 的墓碑），一律 no-op + retired 统计，零 IO。回滚 = git 恢复
C10 前的函数体。

────────────────────────────────────────────────────────────
以下为 C10 前的历史说明（保留作回滚参考）
────────────────────────────────────────────────────────────
背景
----
C1-C4 后账本(JSONL)是**新会话**的单一真相源，但 C1 之前产生的老会话只写进了
SQLite `messages`、没进账本。`/switch` JSONL-first 遇到这种老会话会拿不到 JSONL
视图、回落 SQLite（行为正确但账本永远空着）。本脚本一次性把 SQLite 里**账本还没有
的会话**的消息抬进 JSONL，让单一真相源覆盖历史。

语义
----
- 逐个 `StandardSessionDB.list()` 会话 → 若该 sid 在账本里**已有任何条目则跳过**
  （幂等：跑过一次的不会重复抬）。
- 每个要抬的会话：`get_messages(sid)` 全量行，按 `created_at` 落到**对应月**的
  账本文件（`YYYY-MM.jsonl`），保留原 `ts` + 打 `"full": true` 标记（全量真相源口径）。
- 工具行带 `tool/tool_success/tool_args` 元数据（从 SQLite `tool_data` 映射），
  对齐 C1 的账本工具流水。
- 成功抬完后写 `history/<user>/.backfilled` 标记；再跑（非 --force）直接短路。

用法（CLI 命令，shell 直接调）
----
    python scripts/backfill_ledger_from_db.py --dry-run   # 预览要抬多少，不写
    python scripts/backfill_ledger_from_db.py            # 真抬（幂等，可重复跑）
    python scripts/backfill_ledger_from_db.py --force    # 无视 .backfilled 标记重扫
    python scripts/backfill_ledger_from_db.py --db <path> --user default_user

守卫: tests/regress/test_regress_backfill_ledger_idempotent.py
"""
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

_PROJECT = Path(__file__).resolve().parent.parent
if str(_PROJECT) not in sys.path:
    sys.path.insert(0, str(_PROJECT))

from core.memory import conversation_ledger as cl
from core.memory.session_db_standard import StandardSessionDB

logger = logging.getLogger(__name__)

MARKER_NAME = ".backfilled"
_MSG_FETCH_LIMIT = 100000


def _parse_dt(ts: str) -> Optional[datetime]:
    """SQLite created_at 是本地 ISO（timespec=seconds）；解析失败返回 None。"""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts))
    except ValueError:
        return None


def _tool_data_dict(msg: Dict) -> Dict:
    """get_messages 已 best-effort 把 tool_data JSON 解成 dict；坏 JSON 留原串。"""
    td = msg.get("tool_data")
    return td if isinstance(td, dict) else {}


def _session_task(row: Dict) -> str:
    """会话 meta_json 里的任务原文（backfill 行的 task 字段，截 200）。"""
    mj = row.get("meta_json")
    if not mj:
        return ""
    try:
        meta = json.loads(mj) if isinstance(mj, str) else mj
    except (ValueError, TypeError):
        return ""
    if not isinstance(meta, dict):
        return ""
    return str(meta.get("task") or meta.get("task_summary") or meta.get("display_name") or "")


def _append_to_month(user_id: str, sid: str, role: str, content: str,
                     created_at: str, task: str = "", tool: str = "",
                     tool_success: Optional[bool] = None,
                     tool_args: str = "") -> None:
    """写一条账本行到 created_at 对应月文件（保留原 ts + full 标记 + 工具元数据）。"""
    dt = _parse_dt(created_at)  # None → 落当前月（兜底）
    content = str(content)
    cap = cl._content_cap(role, full=True)  # canonical 不截断 / tool 封顶 8000 / llm_round 2000
    if cap is not None:
        content = content[:cap]
    entry: Dict = {
        "ts": created_at or datetime.now().isoformat(timespec="seconds"),
        "session_id": sid,
        "role": role,
        "content": content,
        "task": str(task)[:200],
        "full": True,
    }
    if tool:
        entry["tool"] = str(tool)[:64]
        if tool_success is not None:
            entry["tool_success"] = bool(tool_success)
        if tool_args:
            entry["tool_args"] = str(tool_args)[:200]
    fp = cl._month_file(user_id, dt)
    fp.parent.mkdir(parents=True, exist_ok=True)
    with open(fp, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _existing_sids(user_id: str) -> set:
    """扫一遍账本收齐所有已有条目的 session_id（幂等判据，一次全扫而非每会话一查）。"""
    seen = set()
    for e in cl._iter_entries(user_id):
        s = e.get("session_id")
        if s:
            seen.add(str(s))
    return seen


def backfill_from_db(db_path: Optional[str] = None, user_id: str = "default_user",
                     dry_run: bool = False, force: bool = False) -> Dict[str, int]:
    """C10 退役 (2026-11-18): 不再把 SQLite 数据回灌进 JSONL — 纯 no-op。

    C10 拍板：JSONL 账本是会话流水唯一真相源，但 SQLite 数据仅用于 **web 桥
    （ui_session_bridge）和老会话兼容** —— 不抬进账本了。老会话读口照旧走
    「账本零条目 → SQLite 兜底」（C2/C8 口径），行为不靠 backfill 也能自洽。
    本函数保留签名（守卫可 import），一律返回 retired 统计、零 IO。
    回滚 = 从 git 恢复 C10 前的函数体（.backfilled 标记 + 按 sid 跳过 + 按月抬）。
    """
    del db_path, dry_run, force  # 签名保留（调用点/守卫不变），参数不再使用
    return {"status": "retired_c10", "user_id": user_id,
            "sessions": 0, "messages": 0, "skipped": 0}


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(
        description="（C10 已退役）SQLite 数据不再回灌 JSONL 账本；"
                    "仅保留给 web 桥和老会话兼容读口")
    p.add_argument("--db", default=None,
                   help="（退役参数, 不再生效）SQLite 路径")
    p.add_argument("--user", default="default_user", help="（退役参数, 不再生效）")
    p.add_argument("--dry-run", action="store_true", help="（退役参数, 不再生效）")
    p.add_argument("--force", action="store_true", help="（退役参数, 不再生效）")
    p.parse_args(argv)
    print(json.dumps(backfill_from_db(None, "default_user"),
                     ensure_ascii=False, indent=2))
    print("C10 (2026-11-18): backfill 已退役 —— SQLite 仅留 web 桥 + 老会话兼容, "
          "不再抬进 JSONL 账本。")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(main())
