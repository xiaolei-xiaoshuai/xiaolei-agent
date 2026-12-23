"""LLM 自动路由 decider（BOT 大圈 P0 T3）— 独立模块，未接主链路。

对齐 OpenMausBot group-routing 的 P1 auto 位：无显式 @ 时可选让 LLM 判定
该派给谁。设计红线（与 routing.py 注释一致）：「快速、可失败、有退路」
——本模块任何路径（无凭据 / LLM 报错 / 超时 / 低置信）一律返回 None，
绝不抛异常，调用方（route(auto_router=...)）回退 lead。

输入上下文结构参考 OpenMausBot roomRoutingInput：
  room(群名) / humans_in_room / bots_in_room / recent_messages / new_message。

接线位置：`api/routes/group.py` 的 `GroupMessageReq.auto_router` 参数
（P0 保持 None）；由协调方把 `make_auto_router()` 的产物传进去。
本文件不 import 主链路，主链路也不 import 本文件。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from .routing import Group

logger = logging.getLogger(__name__)

# 门槛：6s 超时（⑦ 2026-11-01：默认 1.5s 时真实 LLM 几乎必超时 → "默认开"
# ≡ 永远回落 lead，智能路由形同虚设；提到 6s 给真 LLM 喘息空间）。
# env XIAOLEI_GROUP_DECIDER_TIMEOUT 可覆盖（收紧排障 / 放宽慢模型）。
DEFAULT_TIMEOUT_S = 6.0
# 置信度 < 0.6 → None（宁可不路由，不误派给错误成员）。
CONFIDENCE_GATE = 0.6
# 进 LLM 上下文的最近消息条数（控制 prompt 长度，路由判定只看尾部足够）
HISTORY_TAIL = 5

_MENTION_RE = re.compile(r"@(\S+)")


def _build_routing_input(
    group: Group,
    text: str,
    members: Sequence[Dict[str, str]],
    recent: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """roomRoutingInput 结构：room / humans_in_room / bots_in_room /
    recent_messages / new_message。

    本仓库的群成员全部是 bot 会话（Group.member_sids = session ids），
    没有人类成员概念 → humans_in_room 恒为 []，bots_in_room = 成员表。
    recent 行来自群消息流（store.read_messages 行）：{role, text, ...}。
    """
    ids = {m.get("id") for m in members if isinstance(m, dict) and m.get("id")}
    lines: List[str] = []
    for row in list(recent)[-HISTORY_TAIL:]:
        if not isinstance(row, dict):
            continue
        who = "user" if row.get("role") == "user" else (row.get("from_sid") or "bot")
        t = str(row.get("text") or "").strip()
        if t:
            lines.append(f"{who}: {t[:200]}")
    return {
        "room": group.name,
        "humans_in_room": [],
        "bots_in_room": [
            {"id": m.get("id"), "name": m.get("name") or m.get("id")}
            for m in members if isinstance(m, dict) and m.get("id") in ids
        ],
        "recent_messages": lines,
        "new_message": text,
    }


def _routing_prompt(ri: Dict[str, Any]) -> str:
    lines = "\n".join(f"- [{b['id']}] {b['name']}" for b in ri["bots_in_room"]) or "- (无成员)"
    hist = "\n".join(ri["recent_messages"]) or "(无历史)"
    return (
        "你是群消息路由器。根据群名、成员和最近对话，判断这条新消息应该派给哪个成员。\n"
        f"群名: {ri['room']}\n"
        f"成员:\n{lines}\n"
        f"最近对话:\n{hist}\n"
        f"新消息: {ri['new_message']}\n\n"
        "输出且仅输出一个 JSON 对象，不要任何解释：\n"
        '{"target": "成员id" 或 "all", "confidence": 0.0到1.0之间的小数}\n'
        "confidence < 0.6 表示你不确定，应选 'none'。\n"
        "仅当新消息明确是全员广播/点名所有人时才选 \"all\"；"
        "仅当消息明显在回复某个成员的上一条输出时才选那个成员 id；"
        "否则选 \"none\"。"
    )


def _first_json_object(s: str) -> Optional[Dict[str, Any]]:
    """从 LLM 回复里抠出第一个合法 JSON 对象（容忍前后多余文本/代码块）。"""
    s = (s or "").strip()
    if not s:
        return None
    if s.startswith("```"):
        s = s.strip("`")
        nl = s.find("\n")
        if nl != -1:
            s = s[nl + 1:]
    m = re.search(r"\{.*\}", s, re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _make_coro(llm: Any, prompt: str) -> Any:
    """轻量 LLM 通道（复用项目现有 chat_structured 用法，同 core/tools/text_matcher.py）。

    - 有 chat_structured → 走它（同 provider_health FIFO 队列，不占额外通道）
    - 只有 chat → 走 chat 字符串
    - 都没有 → 返回 None（调用方当作无 LLM 通道 → None，绝不抛）
    """
    if hasattr(llm, "chat_structured"):
        return llm.chat_structured([{"role": "user", "content": prompt}], temperature=0.0)
    if hasattr(llm, "chat"):
        return llm.chat([{"role": "user", "content": prompt}], temperature=0.0)
    return None


def _run_async(coro: Any, timeout_s: float) -> Any:
    """把 LLM 协程在门槛内跑完（asyncio.wait_for）。

    默认路径：无运行中事件循环 → `asyncio.run(wait_for(coro, timeout_s))`。
    事件循环内（route() 被异步上下文同步调用）：`asyncio.run` 会抛
    RuntimeError → 回退「一次性子线程跑新 loop + 等结果」（子线程内
    wait_for 超时抛 asyncio.TimeoutError，跨线程转成 TimeoutError 上抛）。
    子线程等待也套同样门槛（双保险，防 handler 挂死）。
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        return asyncio.run(asyncio.wait_for(coro, timeout=timeout_s))
    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(
            lambda: asyncio.run(asyncio.wait_for(coro, timeout=timeout_s))
        )
        return fut.result(timeout=timeout_s)


def _response_text(resp: Any) -> Optional[str]:
    """LLMResponse/str → 文本；mock 占位（is_mock=True）视为无结果 → None。"""
    if resp is None:
        return None
    if getattr(resp, "is_mock", False):
        return None
    content = getattr(resp, "content", None)
    if content is None and isinstance(resp, str):
        content = resp
    return content if isinstance(content, str) else None


def make_auto_router(
    llm: Any = None,
    timeout_s: Union[float, None] = None,
    load_recent: Optional[Callable[[Group, int], List[Dict[str, Any]]]] = None,
) -> Callable[..., Optional[Dict[str, Any]]]:
    """构造 auto_router callable(group, text, members) -> {"sid": ...} | {"all": True} | None。

    - llm: 带 `chat_structured`/`chat` 的 LLM 后端（默认 get_llm_backend() 单例）；
      无凭据/报错/LLM_MOCK 占位 → None。
    - timeout_s: asyncio.wait_for 硬超时，默认 6s（env XIAOLEI_GROUP_DECIDER_TIMEOUT 可覆盖）。
    - load_recent: 取群最近历史的注入点（默认读群消息流 store.read_messages，
      测试可传入 fake；读取失败一律 []）。
    """
    _timeout = float(
        timeout_s if timeout_s is not None
        else _env_timeout()
    )

    def _router(group: Group, text: str, members: Sequence[Dict[str, str]]) -> Optional[Dict[str, Any]]:
        try:
            try:
                recent = (load_recent or _load_recent)(group, HISTORY_TAIL)
            except Exception:
                recent = []
            if not isinstance(recent, list):
                recent = []

            backend = llm if llm is not None else _default_backend()
            if backend is None:
                return None

            ri = _build_routing_input(group, text, members, recent)
            prompt = _routing_prompt(ri)
            coro = _make_coro(backend, prompt)
            if coro is None:
                return None
            try:
                raw = _run_async(coro, _timeout)
            except (TimeoutError, asyncio.TimeoutError):
                # T5: 拿 LLM 失败打 INFO 落 8001 日志便于排查；回落 lead 行为不变
                logger.info(
                    "group decider: LLM 调用超时(%.1fs 门槛) → 回落 lead", _timeout
                )
                return None
            except Exception as e:
                logger.info("group decider: LLM 调用失败 → 回落 lead (%s)", e)
                return None

            text_out = _response_text(raw)
            if text_out is None:
                # T5: LLM 拿到的是 mock 占位（[LLM_MOCK]，API 全挂）→ INFO 排查线索
                logger.info("group decider: LLM 无有效响应(mock 占位) → 回落 lead")
                return None
            obj = _first_json_object(text_out)
            if obj is None:
                # T5: 模型没吐 JSON（无法判定目标）→ INFO 排查线索
                logger.info("group decider: LLM 响应无 JSON 结构 → 回落 lead")
                return None
            target = str(obj.get("target") or "").strip()
            try:
                conf = float(obj.get("confidence", 0.0))
            except (TypeError, ValueError):
                conf = 0.0
            if conf < CONFIDENCE_GATE:
                # T5: 低置信 → 宁可不路由不误派，回落 lead
                logger.info(
                    "group decider: 置信度 %.2f < 门槛 %.2f → 回落 lead",
                    conf, CONFIDENCE_GATE,
                )
                return None
            known = {m.get("id") for m in members if isinstance(m, dict)}
            if target == "all":
                return {"all": True}
            if target in known:
                return {"sid": target}
            # T5: 模型点了群外 id → 拒派，回落 lead
            logger.info("group decider: 目标 %r 不在群成员 → 回落 lead", target)
            return None
        except Exception:
            # 红线：绝不抛异常，任何异常 → None（调用方回退 lead）
            logger.debug("group decider: 异常 → None", exc_info=True)
            return None

    return _router


def _env_timeout() -> float:
    import os

    try:
        return float(os.environ.get("XIAOLEI_GROUP_DECIDER_TIMEOUT", str(DEFAULT_TIMEOUT_S)))
    except ValueError:
        return DEFAULT_TIMEOUT_S


def _default_backend() -> Any:
    """默认 LLM 通道：项目共享单例（同 text_matcher P0-2，不新开实例放大 RPM）。"""
    try:
        from core.engine.llm_backend import get_llm_backend

        return get_llm_backend()
    except Exception:
        return None


def _load_recent(group: Group, limit: int) -> List[Dict[str, Any]]:
    """默认历史注入：群消息流（store 懒 import，读取失败静默 []）。"""
    try:
        from . import store as group_store

        return group_store.read_messages(group.gid, limit=limit)
    except Exception:
        return []
