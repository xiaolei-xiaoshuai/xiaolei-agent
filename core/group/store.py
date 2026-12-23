"""群与群消息流持久化（state_dir, 测试用 XIAOLEI_STATE_DIR 覆盖即时生效）。

对齐 session_adapter 的 ui_sessions.json 口径：
  - state_dir()/ui_groups.json            群定义 {gid: {name, member_sids, lead_sid}}
  - state_dir()/ui_group_messages/{gid}.jsonl  群消息流（append-only）
  - state_dir()/ui_group_messages/{gid}/blackboard.jsonl
                                            群专属黑板（T6 swarm, append-only）

消息行：{ts, role, from_sid?, text, routed_to?, mode?, seq, meta?}
  role="user"（人发的）/ "bot"（成员 session 写回的）
  meta（可选 dict，T4 起）：{relay_depth?} —— 接力 hop 深度记在消息上；
  旧行没有 meta 键 → 一律按 0 处理（向后兼容）。

群定义行（ui_groups.json）：
  {gid, name, member_sids, lead_sid, created, member_names?, auto_chat?}
  auto_chat（T4 起，默认 False）：无 @ 消息触发 lead + 轮转下一位成员各一句自讨论。
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from .routing import Group


def _groups_file() -> Path:
    from core.paths import state_dir  # 懒解析（import 期固化会被测试 hermetic 击穿）

    return state_dir() / "ui_groups.json"


# ── T6 swarm 写回群流的哨兵 from_sid（正文交付不落盘，写回时用此哨兵标记）──
# 群消息行 from_sid=GROUP_SYNTHESIZER 表示"群 swarm synthesizer 产出的结论段"。
GROUP_SYNTHESIZER = "__group_synth__"


def _msg_file(gid: str) -> Path:
    from core.paths import state_dir

    return state_dir() / "ui_group_messages" / f"{gid}.jsonl"


def _blackboard_file(gid: str) -> Path:
    """群专属黑板落盘位置（同消息流口径：state_dir()/ui_group_messages/{gid}/blackboard.jsonl）。

    行：{ts, author, key, value}（append-only，同 T3/T1 store 落盘口径）。
    """
    from core.paths import state_dir

    return state_dir() / "ui_group_messages" / gid / "blackboard.jsonl"


def _load_groups() -> Dict[str, Dict[str, Any]]:
    p = _groups_file()
    if not p.exists():
        return {}
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
        return rows if isinstance(rows, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_groups(rows: Dict[str, Dict[str, Any]]) -> None:
    p = _groups_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def create_group(
    name: str,
    member_sids: List[str],
    lead_sid: Optional[str] = None,
    member_names: Optional[Dict[str, str]] = None,
    topic: Optional[str] = None,
    auto_chat: bool = False,
) -> Dict[str, Any]:
    name = (name or "").strip()
    sids = [s for s in member_sids if s and s not in (member_sids[: member_sids.index(s)] if s in member_sids else [])]
    if not name or not sids:
        raise ValueError("群需要名字且至少一个成员会话")
    rows = _load_groups()
    gid = uuid.uuid4().hex[:8]
    row = {
        "gid": gid,
        "name": name,
        "member_sids": sids,
        "lead_sid": lead_sid if lead_sid in sids else sids[0],
        "created": time.time(),
        "auto_chat": bool(auto_chat),
    }
    if topic:
        # T6: 群主题（可选）。topic 在才允许 run_swarm（群 swarm 编排入口前置条件）。
        row["topic"] = (topic or "").strip() or None
    if member_names:
        # 显示名（sid → 名）随群定义落库：detail/list 端点原样回带，
        # 前端说话人标签 / @ 补全候选名靠它（缺省时前端用 sid 兜底）
        row["member_names"] = {s: n for s, n in member_names.items() if s in sids and n}
    rows[gid] = row
    _save_groups(rows)
    return row


def list_groups() -> List[Dict[str, Any]]:
    return sorted(_load_groups().values(), key=lambda r: r.get("created", 0.0))


def get_group(gid: str) -> Optional[Dict[str, Any]]:
    return _load_groups().get(gid)


def delete_group(gid: str) -> bool:
    rows = _load_groups()
    if gid not in rows:
        return False
    del rows[gid]
    _save_groups(rows)
    _msg_file(gid).unlink(missing_ok=True)
    _blackboard_file(gid).unlink(missing_ok=True)  # T6: 群专属黑板一并清
    return True


def group_of(gid: str) -> Optional[Group]:
    row = get_group(gid)
    if row is None:
        return None
    sids: List[str] = row.get("member_sids", [])
    members = [
        {"id": s, "name": (row.get("member_names") or {}).get(s, s)}
        for s in sids
    ]
    return Group(
        gid=gid,
        name=row.get("name", gid),
        member_sids=sids,
        lead_sid=row.get("lead_sid"),
        members=members,
        auto_chat=bool(row.get("auto_chat", False)),  # T4：旧群定义无此键 → False（零影响）
    )


def add_message(
    gid: str,
    role: str,
    text: str,
    from_sid: Optional[str] = None,
    routed_to: Optional[List[str]] = None,
    mode: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if get_group(gid) is None:
        raise KeyError(gid)
    p = _msg_file(gid)
    p.parent.mkdir(parents=True, exist_ok=True)
    seq = sum(1 for _ in p.open(encoding="utf-8")) if p.exists() else 0
    row = {
        "seq": seq,
        "ts": time.time(),
        "role": role,
        "text": text,
        "from_sid": from_sid,
        "routed_to": routed_to,
        "mode": mode,
    }
    if meta is not None:
        row["meta"] = dict(meta)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def next_autochat_speaker(
    gid: str,
    lead_sid: str,
) -> Optional[str]:
    """auto_chat 轮转：无 @ 消息的第二位发言者 = lead 之后最近一位 bot 说话人
    （user 消息不参与轮转）；没有 bot 发言过 → 取 lead 之后的下一位成员。

    纯读：只依赖群消息流 + 群定义（调用方在路由前调，行序稳定）。
    """
    g = group_of(gid)
    if g is None:
        return None
    sids = g.member_sids
    lead = lead_sid if lead_sid in sids else sids[0]
    last_bot_sid: Optional[str] = None
    rows = read_messages(gid, limit=200)
    for r in rows:
        if r.get("role") == "bot" and r.get("from_sid"):
            last_bot_sid = r.get("from_sid")
    start = lead
    if last_bot_sid in sids:
        start = last_bot_sid
    try:
        idx = sids.index(start)
    except ValueError:
        idx = 0
    if len(sids) == 1:
        return None  # 单人群没有"下一位"
    return sids[(idx + 1) % len(sids)]


def read_messages(gid: str, limit: int = 200) -> List[Dict[str, Any]]:
    p = _msg_file(gid)
    if not p.exists():
        return []
    rows = []
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    pass
    return rows[-limit:]
