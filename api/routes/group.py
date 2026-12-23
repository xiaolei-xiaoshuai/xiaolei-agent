"""group.py — BOT 大圈（群）API：群 CRUD + 群消息流 + @ 定向路由。

P0 基础层（我）：数据模型 / 纯函数解析 / 路由策略 / 落群流 / 投递钩子槽位。
T1 任务（OpenCode）：实现唤醒 + mailbox 投递后调 `set_dispatch_hook` 注册；
T2 任务（Hermes）：群视图渲染 + 输入 @ 成员补全（读 GET 端点即可）；
T3 任务（OpenCode）：core/group/decider.py 的 LLM auto 路由（T5 起经
`_effective_auto_router` 默认接入：env 未设=开 / =0 显式关 / =1 显式开，
回落语义见 core/group/__init__.py 的 env 三态表）。
T4 任务（OpenCode）：群内 bot 接力（hop 上限 + 回声抑制）+ auto_chat 自讨论。
"""
import logging
from typing import Any, Dict, List, Optional

import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.group import dispatch as group_dispatch
from core.group import delivery as group_delivery
from core.group import store as group_store
from core.group.routing import route

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["groups"])


class GroupReq(BaseModel):
    name: str
    member_sids: List[str]
    lead_sid: Optional[str] = None
    member_names: Optional[Dict[str, str]] = None
    auto_chat: bool = False  # T4：自讨论开关（默认关，旧群定义零影响）
    topic: Optional[str] = None  # T6：群主题（建群时可选；有 topic 才允许 swarm 编排入口）


class GroupMessageReq(BaseModel):
    text: str
    auto_router: Optional[Any] = None  # P1: T3 的 decider 接线位（默认 None=lead 兜底）


class GroupResultReq(BaseModel):
    sid: str
    text: str


# ════════════════════════════════════════════════════════════════════
# T4 接力解析（delivery._try_relay 的接线位）
# ════════════════════════════════════════════════════════════════════

def _prev_bot_speaker(gid: str, seq: Any) -> Optional[str]:
    """seq 之前最近一条 bot 行的 from_sid（回声抑制的"上一说话人"）。"""
    try:
        rows = group_store.read_messages(gid, limit=200)
    except Exception:  # noqa: BLE001
        return None
    if seq is None:
        return None
    # read_messages 返回旧→新（jsonl 顺序取末尾 limit 条）；旧→新走，
    # 取当前行之前最后一条 bot 行。用 reversed 会从"当前行"起步立即 break → None。
    prev = None
    for r in rows:
        if r.get("seq") == seq:
            break
        if r.get("role") == "bot" and r.get("from_sid"):
            prev = r.get("from_sid")
    return prev


def analyze_relay(
    gid: str,
    sender_sid: str,
    bot_row: Dict[str, Any],
    hop_cap: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """纯函数（除读群定义）：bot 回话 @ 到的群成员 → 接力目标列表。

    回声抑制：@ 自己 / @ 上一说话人 / @all 都不算（routing.relay_targets）。
    深度：本条消息已用的 hop 数（routing.relay_depth_of）+ 1 = 下一跳的 hop；
    超过 XIAOLEI_GROUP_RELAY_HOPS（默认 2，env）→ 标记 ``capped=True`` 返回
    （调用方据此追加一行说明终止，不起新轮）。

    每项：{"target", "relay_depth", "text", "prev_speaker", "capped"}。
    """
    from core.group import routing as g_routing

    g = group_store.group_of(gid)
    if g is None:
        return []
    text = str(bot_row.get("text") or "")
    if not text:
        return []
    prev = _prev_bot_speaker(gid, bot_row.get("seq"))
    targets = g_routing.relay_targets(g, text, sender_sid, prev_speaker_sid=prev)
    if not targets:
        return []
    cap = g_routing.relay_hop_cap() if hop_cap is None else int(hop_cap)
    depth = g_routing.relay_depth_of(bot_row) + 1
    capped = depth > cap
    return [
        {"target": t, "relay_depth": depth, "text": text,
         "prev_speaker": prev, "capped": capped}
        for t in targets
    ]


def _install_relay_analyzer() -> None:
    """把 analyze_relay 装进 delivery（幂等）。main 启动 / 测试夹具调用。"""
    group_delivery.set_relay_analyzer(analyze_relay)


_install_relay_analyzer()  # import 即装（模块加载期装一次，main.py 无需再接线）


@router.get("/groups")
def list_groups() -> List[Dict[str, Any]]:
    return group_store.list_groups()


@router.post("/groups")
def create_group(req: GroupReq) -> Dict[str, Any]:
    try:
        # member_names 随群定义落库（说话人标签/@ 补全候选名的数据源），
        # 不再只在响应上贴 —— detail/list 端点要能回带
        row = group_store.create_group(
            req.name, req.member_sids, req.lead_sid, req.member_names,
            topic=req.topic,
            auto_chat=req.auto_chat,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return row


@router.get("/groups/{gid}")
def get_group(gid: str) -> Dict[str, Any]:
    row = group_store.get_group(gid)
    if row is None:
        raise HTTPException(status_code=404, detail="群不存在")
    row["messages"] = group_store.read_messages(gid)
    return row


@router.delete("/groups/{gid}")
def delete_group(gid: str) -> Dict[str, Any]:
    if not group_store.delete_group(gid):
        raise HTTPException(status_code=404, detail="群不存在")
    return {"ok": True}


@router.get("/groups/{gid}/messages")
def group_messages(gid: str, limit: int = 200) -> List[Dict[str, Any]]:
    if group_store.get_group(gid) is None:
        raise HTTPException(status_code=404, detail="群不存在")
    return group_store.read_messages(gid, limit=limit)


def _effective_auto_router(req_router: Optional[Any]) -> Optional[Any]:
    """auto_router 解析：请求注入（测试/fake）> env 开关 > None（lead 兜底）。

    XIAOLEI_GROUP_LLM_ROUTING 三态（T5 起默认开）：
      未设      → 默认开：走 T3 的 LLM decider（make_auto_router）
      =0        → 显式关：回退 P0 行为，无 @ 一律 lead 单点
      =1        → 显式开：与「未设」同路径（保留 env 仅为向后兼容/文档可读）
    超时/低置信/LLM 异常/decider import 失败等回落 lead 的行为全在 decider
    内部（「快速、可失败、有退路」），本层只决定「是否接 decider」；
    群消息永不因路由失败而丢。
    """
    if req_router is not None:
        return req_router
    if os.environ.get("XIAOLEI_GROUP_LLM_ROUTING") == "0":
        return None
    try:
        from core.group.decider import make_auto_router  # 懒 import（显式关时零依赖）
    except Exception:
        # decider 模块残缺（群模块部分部署）→ 静默回落 lead，路由不炸
        logger.warning("group router: decider 不可用 → 回落 lead", exc_info=True)
        return None
    return make_auto_router()


@router.post("/groups/{gid}/messages")
def post_group_message(gid: str, req: GroupMessageReq) -> Dict[str, Any]:
    g = group_store.group_of(gid)
    if g is None:
        raise HTTPException(status_code=404, detail="群不存在")
    decision = route(g, req.text, auto_router=_effective_auto_router(req.auto_router))
    msg = group_store.add_message(
        gid,
        role="user",
        text=req.text,
        from_sid=None,
        routed_to=decision.targets,
        mode=decision.mode,
    )
    # T4 auto_chat：群定义开 auto_chat 且本条无 @（mode=lead/auto 单点，含 decider
    # 选中的单点）→ 把群开关透传给投递钩子；delivery 据此另起轮给轮转到的下一位。
    dispatch_msg: Dict[str, Any] = dict(msg)
    if g.auto_chat and decision.mode in ("lead", "auto"):
        dispatch_msg["auto_chat"] = True
    group_dispatch.dispatch(gid, decision, dispatch_msg)
    return {"message": msg, "targets": decision.targets, "mode": decision.mode}


@router.post("/groups/{gid}/results")
def post_group_result(gid: str, req: GroupResultReq) -> Dict[str, Any]:
    """T1 唤醒的 session 跑完后，把结果写回群流（说话人 = req.sid）。

    T4：写回后自动接力 —— 若正文 @ 了其他群成员且深度未超
    XIAOLEI_GROUP_RELAY_HOPS（默认 2），delivery 会给被 @ 的成员各起一轮
    续写（hop 深度记在 meta.relay_depth）；超限时追加一行说明终止。
    """
    g = group_store.group_of(gid)
    if g is None:
        raise HTTPException(status_code=404, detail="群不存在")
    if req.sid not in g.member_sids:
        raise HTTPException(status_code=409, detail="该会话不是本群成员")
    msg = group_store.add_message(gid, role="bot", text=req.text, from_sid=req.sid)
    _maybe_relay_after_result(gid, req.sid, msg)
    # T6-W：lead 回复收尾（带 topic 的群）→ 自动跑一轮 swarm（env 门控，不阻断）
    group_delivery._maybe_auto_swarm(gid, req.sid)
    return {"message": msg}


def _maybe_relay_after_result(gid: str, sender_sid: str, bot_row: dict) -> None:
    """results 端点写回后的接力收尾（与 delivery._try_relay 同一解析器）。

    - 有未超限的接力目标 → 起续写轮；
    - 正文 @ 了别人但深度已超 → 追加一行说明终止（delivery._add_cap_note）。
    """
    relays = analyze_relay(gid, sender_sid, bot_row)
    if not relays:
        return
    if any(not r.get("capped") for r in relays):
        group_delivery._try_relay(gid, sender_sid, bot_row)
    elif any(r.get("capped") for r in relays):
        group_delivery._add_cap_note(gid, group_delivery.group_routing.relay_hop_cap(), sender_sid)
