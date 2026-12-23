"""P0 群路由策略（纯函数）。

优先级（对齐 OpenMausBot group-routing）：
  ① 显式 @成员 → 定向（多个 @ 全记）
  ② @all / @所有人 → 扇出全员
  ③ 都没写 → 群 lead（default_responder=lead）

P1 预留 auto 位：无 @ 时可选走 LLM decider（6s 默认超时 + 置信度门槛，
失败回退 lead）—— 由 T3 任务的 core/group/decider.py 实现，本文件只留
接线位 `route(..., auto_router=None)`，不 import decider（避免基础层耦合）。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

from .mentions import mentioned_targets

ALL = "ALL"


@dataclass
class Group:
    gid: str
    name: str
    member_sids: List[str]
    lead_sid: Optional[str] = None  # None = 取成员首位
    members: List[Dict[str, str]] = field(default_factory=list)  # [{id,name}]
    auto_chat: bool = False  # T4：自讨论开关（旧群定义无此键 → False）


@dataclass
class RouteDecision:
    targets: List[str]
    mode: str  # "mention" | "all" | "lead" | "auto" | "none" | "relay" | "autochat"
    decided_at: float = field(default_factory=time.time)
    meta: Dict[str, Any] = field(default_factory=dict)  # 接力/自讨论元数据（relay_depth、relay_from 等）

    @property
    def empty(self) -> bool:
        return not self.targets


def route(
    group: Group,
    text: str,
    auto_router: Optional[Any] = None,
) -> RouteDecision:
    """纯策略：text → 该派给哪些成员（P0）。

    auto_router（P1，T3 任务实现）：callable(group, text, members) ->
    {"sid": ...} | {"all": True} | None（超时/低置信 → None → 回退 lead）。
    仅 无显式 @ 时调用；调用失败/返回 None 一律静默回退 lead（对齐
    OpenMausBot "快速、可失败、有退路" 设计）。
    """
    known: Set[str] = set(group.member_sids)
    members = group.members or [{"id": s, "name": s} for s in group.member_sids]

    hits = mentioned_targets(text, members, all_token_sentinel=ALL)
    if ALL in hits:
        return RouteDecision(targets=[s for s in group.member_sids if s in known], mode="all")

    explicit = [h for h in hits if h != ALL]
    if explicit:
        # 只保留仍在群里的成员（被移除的 @ 忽略）
        return RouteDecision(targets=[s for s in explicit if s in known], mode="mention")

    # 无显式 @ → P1 auto 位（失败回退 lead）
    if auto_router is not None:
        try:
            pick = auto_router(group, text, members)
        except Exception:
            pick = None
        if isinstance(pick, dict):
            if pick.get("all"):
                return RouteDecision(targets=list(group.member_sids), mode="auto")
            sid = pick.get("sid")
            if sid in known:
                return RouteDecision(targets=[sid], mode="auto")

    lead = group.lead_sid or (group.member_sids[0] if group.member_sids else None)
    if lead is None:
        return RouteDecision(targets=[], mode="none")
    return RouteDecision(targets=[lead], mode="lead")


def relay_depth_of(row: dict) -> int:
    """这条消息已用的接力深度（meta.relay_depth，旧行缺省 0）。"""
    try:
        return int((row.get("meta") or {}).get("relay_depth") or 0)
    except (TypeError, ValueError):
        return 0


def relay_hop_cap() -> int:
    """接力深度上限（env XIAOLEI_GROUP_RELAY_HOPS，默认 2，<0 视为 0 全关）。"""
    import os

    try:
        n = int(os.environ.get("XIAOLEI_GROUP_RELAY_HOPS", "2"))
    except (TypeError, ValueError):
        n = 2
    return max(n, 0)


def relay_targets(
    group: Group,
    text: str,
    sender_sid: str,
    prev_speaker_sid: Optional[str] = None,
) -> List[str]:
    """接力解析（纯函数）：sender 的群回话 @ 到的**其他**群成员 = 续写目标。

    回声抑制：@ 自己（sender）、@ 上一说话人（prev_speaker）、@all 扇出哨兵
    都不算接力 → []。只保留仍在群里的成员（被移除的 @ 忽略，同 P0 口径）。
    """
    known = set(group.member_sids)
    members = group.members or [{"id": s, "name": s} for s in group.member_sids]
    hits = mentioned_targets(text, members, all_token_sentinel=ALL)
    out: List[str] = []
    seen = set()
    for h in hits:
        if h == ALL:
            continue
        if h not in known:
            continue
        if h == sender_sid or h == prev_speaker_sid:
            continue
        if h not in seen:
            seen.add(h)
            out.append(h)
    return out


__all__ = ["Group", "RouteDecision", "route", "relay_targets", "relay_depth_of", "relay_hop_cap"]
