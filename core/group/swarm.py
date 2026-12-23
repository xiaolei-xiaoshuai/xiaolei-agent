"""群「命题→并行 worker→verifier→synthesizer」阶段化编排（BOT 大圈 T6, Hermes kanban_swarm 对齐, 分期 1）。

独立模块，**不接线主投递流**（与 T3 decider 同款模式）：
  - 本文件不 import api/ 主链路，主链路也不 import 本文件；
    - 端点文件 `api/routes/swarm.py` 提供 POST /groups/{gid}/swarm + /swarm/resume
      （默认不注册，接线位留好，协调方 T4 合入后引入 main.py）；
  - env 开关 `XIAOLEI_GROUP_SWARM=1` 才允许调 `run_swarm` 入口（默认关，入口不可达）；
  - 群定义必须带可选 `topic` 字段（`store.create_group(..., topic=...)`）才允许 run_swarm
    （无 topic → 400 语义，见 `SwarmNoTopicError`）。

拓扑镜像 Hermes kanban_swarm.create_swarm（kanban_swarm.py）：
  planning root（即时完成，当共享黑板）
    ├─ 并行/顺序 specialist worker（parents=[root]）
    ├─ verifier（独立子代理，完成语义 = "evidence 足够才 gate:pass，
    │   否则输出 blocked + 缺失清单"）
    └─ synthesizer（GENERAL 子代理，输入 = 各 worker 产出 + 黑板，
       产出 = 结论段，正文交付不落盘，写回群流 from_sid=store.GROUP_SYNTHESIZER）

黑板协议（对照 kanban_swarm.latest_blackboard 的「后写覆盖同键 + _authors 留痕」）：
  - 群专属黑板 JSONL 落 `state_dir()/ui_group_messages/{gid}/blackboard.jsonl`
    （同 T3/T1 store 落盘口径，XIAOLEI_STATE_DIR 覆盖即时生效）；
  - 行：{ts, author, key, value}（append-only）；
  - `blackboard_latest(gid)` 合并语义 = 同键后写覆盖，`_authors` 记录每个键
    的写入者留痕（对照 kanban_swarm 的 `_authors[key]=comment.author`）；
  - 完成元数据带机器可读事实（kind / goal / worker_count / 各节点状态），
    崩溃后按黑板事实恢复拓扑（`swarm_resume`，对照 task_continuation「只补抓缺的」口径）。

红线（不许回退）：
  - 不改 `react_core.py` / `spawn.py` 内部 —— worker / verifier / synthesizer
    全部走 `spawn.spawn_subagent` 公共 API（restricted 工具面 + 禁递归用 spawn
    现有参数，同 delivery._default_wake 的口径）；
  - verifier blocked → 不启动 synthesizer，missing work 写回群流后终止；
  - 正文交付不落盘：synthesizer 的结论段经群消息流写回（from_sid=哨兵），
    不要求子代理 write_file 落盘。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

from . import store as group_store

logger = logging.getLogger(__name__)

# 对外 re-export 哨兵常量（定义在 store.py，统一从 swarm 模块引用）
GROUP_SYNTHESIZER = group_store.GROUP_SYNTHESIZER

# env 开关：=1 才启用 run_swarm 入口（默认关）。
ENV_GROUP_SWARM = "XIAOLEI_GROUP_SWARM"

# swarm 黑板 kind（机器可读事实，崩溃恢复按它认拓扑）
SWARM_KIND = "xlb_swarm_v1"

# worker 子代理执行预算（秒），传给 spawn_subagent 内层执行上限
_WORKER_TIMEOUT_S = int(os.environ.get("XIAOLEI_GROUP_SWARM_WORKER_TIMEOUT", "300") or 300)
# 写回群流的正文上限（群流是指路牌，与 delivery._GROUP_TEXT_CAP 同口径）
_GROUP_TEXT_CAP = 1500


class SwarmNoTopicError(ValueError):
    """群定义无 topic → run_swarm 拒绝（400 语义，端点层转 HTTP 400）。"""


class SwarmEnvDisabledError(RuntimeError):
    """XIAOLEI_GROUP_SWARM != 1 → 入口不可达（默认关）。"""


# ════════════════════════════════════════════════════════════════════
# 黑板（JSONL append-only，同 store 落盘口径）
# ════════════════════════════════════════════════════════════════════

def _bb_file(gid: str):
    from core.group.store import _blackboard_file

    return _blackboard_file(gid)


def blackboard_post(
    gid: str,
    key: str,
    value: Any,
    author: str,
    *,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """向群专属黑板追加一条 {ts, author, key, value}（append-only JSONL）。

    - 群不存在 → KeyError（同 store.add_message 口径）；
    - key / author 必须非空文本（对照 kanban_swarm._require_text）；
    - value 必须 JSON 可序列化（序列化失败拒绝，不静默丢事实）。
    """
    if group_store.get_group(gid) is None:
        raise KeyError(gid)
    key = str(key or "").strip()
    author = str(author or "").strip()
    if not key:
        raise ValueError("blackboard key 不能为空")
    if not author:
        raise ValueError("blackboard author 不能为空")
    try:
        json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as e:
        raise ValueError(f"blackboard value 不可 JSON 序列化: {e}") from e

    p = _bb_file(gid)
    p.parent.mkdir(parents=True, exist_ok=True)
    row = {"ts": time.time(), "author": author, "key": key, "value": value}
    if extra:
        row.update(extra)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def _blackboard_rows(gid: str) -> List[Dict[str, Any]]:
    p = _bb_file(gid)
    if not p.exists():
        return []
    rows: List[Dict[str, Any]] = []
    with p.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if isinstance(row, dict) and row.get("key"):
                    rows.append(row)
            except Exception:  # noqa: BLE001 — 坏行跳过（对照 store.read_messages 口径）
                continue
    return rows


def blackboard_latest(gid: str) -> Dict[str, Any]:
    """合并群黑板（对照 kanban_swarm.latest_blackboard 语义）。

    - 同键后写覆盖（append-only 顺序即时间序）；
    - `_authors` 记录每个键**胜出值**的写入者留痕（只保留合法键的写入者，
      对照 kanban_swarm：`_authors` 不覆盖业务键名 —— 业务键恰叫 `_authors`
      时以 `_authors` 本身为准，与 hermes 同取舍）。
    """
    merged: Dict[str, Any] = {}
    authors: Dict[str, str] = {}
    for row in _blackboard_rows(gid):
        key = str(row.get("key") or "").strip()
        if not key:
            continue
        merged[key] = row.get("value")
        authors[key] = str(row.get("author") or "")
    if authors:
        merged["_authors"] = authors
    return merged


def _swarm_facts(gid: str) -> Dict[str, Any]:
    """黑板里已落地的机器可读事实（kind=SWARM_KIND 的拓扑/节点状态键）。

    事实键（全部由本模块 post，崩溃恢复只读这些键）：
      - topology   = {kind, goal, worker_count, worker_sids, verifier_sid,
                     synthesizer_sid, idempotency_key}   root 即时完成时写
      - worker_<i> = {status: "done"|"error", session_id, output_cap, ts}
      - verifier   = {gate: "pass"|"blocked", missing, session_id, ts}
      - synthesizer= {status: "done", session_id, ts}
    """
    bb = blackboard_latest(gid)
    topo = bb.get("topology")
    if not isinstance(topo, dict) or topo.get("kind") != SWARM_KIND:
        return {}
    facts: Dict[str, Any] = {"topology": dict(topo)}
    sids = [str(s) for s in (topo.get("worker_sids") or [])]
    for i, _sid in enumerate(sids):
        node = bb.get(f"worker_{i}")
        if isinstance(node, dict):
            facts[f"worker_{i}"] = node
    for key in ("verifier", "synthesizer"):
        node = bb.get(key)
        if isinstance(node, dict):
            facts[key] = node
    return facts


# ════════════════════════════════════════════════════════════════════
# 子代理跑法（走 spawn_subagent 公共 API，不改 spawn/react_core 内部）
# ════════════════════════════════════════════════════════════════════

# 注入点（测试可 monkeypatch）：默认走真 spawn_subagent。
# 签名 (task_text, profile, parent_sid, *, timeout_s, fork_turns="none") -> dict
# 返回与 spawn_subagent 同构 {success, output, session_id, error, state}


def _run_one(
    task_text: str,
    profile: str,
    parent_sid: str,
    *,
    timeout_s: int,
    fork_turns: str = "none",
) -> Dict[str, Any]:
    """跑一个子代理（runner 注入点，测试可 patch 本函数换 fake）。"""
    from core.multi_agent_v2.agents.subagent.spawn import spawn_subagent
    from core.multi_agent_v2.agents.subagent.types import AgentProfile

    # AgentProfile 是 str enum: 直接 AgentProfile(profile)（值即字符串）
    prof = AgentProfile(profile)
    result = asyncio.run(
        spawn_subagent(
            task_description=task_text,
            profile=prof,
            parent_id=parent_sid,
            timeout=timeout_s,
            fork_turns=fork_turns,
            allow_recursion=False,  # 群 swarm 子代理禁递归（spawn 现有参数，勿改内部）
        )
    )
    return result if isinstance(result, dict) else {"success": False, "output": "", "error": str(result)}


# ════════════════════════════════════════════════════════════════════
# 任务书
# ════════════════════════════════════════════════════════════════════

def _worker_task(topic: str, worker_index: int, brief: str) -> str:
    return (
        "## 群 swarm 分工任务（xlb_swarm_v1 worker）\n"
        f"群主题/目标（goal）: {topic}\n"
        f"你是 worker#{worker_index}，只做下面这一小片：\n\n{brief or '(未给分工说明，按 goal 自己聚焦一个小面)'}\n\n"
        "## 硬约束\n"
        "1. 只把自己这一小面做完，不揽别人分工；\n"
        "2. 把结论写在正文里返回（会进入群 swarm 黑板），不要写文件落盘；\n"
        "3. 完成时在正文最后附一行机器可读标记: `worker_done: ok`（失败写 `worker_done: <原因>`）。"
    )


def _verifier_task(goal: str, worker_outputs: List[str], blackboard: Dict[str, Any]) -> str:
    """verifier 硬口径（对照 kanban_swarm verifier_body）：证据足够才 gate:pass，否则 blocked + 缺失清单。"""
    lines = []
    for i, out in enumerate(worker_outputs):
        lines.append(f"### worker#{i} 产出\n{out[:_GROUP_TEXT_CAP]}")
    bb_text = json.dumps(
        {k: v for k, v in (blackboard or {}).items() if k not in ("_authors",)},
        ensure_ascii=False, indent=2,
    )
    return (
        "## 群 swarm 验证（verifier，xlb_swarm_v1）\n"
        f"目标（goal）: {goal}\n\n"
        "## 各 worker 产出与黑板\n" + "\n\n".join(lines) + f"\n\n### 黑板（合并后）\n{bb_text}\n\n"
        "## 完成语义（硬口径，必须照做）\n"
        "1. 逐个核对 worker 产出与目标要求的证据；\n"
        "2. 证据足够 → 正文最后附一行 `gate: pass`；\n"
        "3. 证据不足 → 正文最后附一行 `gate: blocked`，并写明 exact missing work"
        "（逐条列缺什么、缺在哪，不许只写「有问题」）；\n"
        "4. 只输出核对结论，不重做 worker 的活，不落盘。"
    )


def _synth_task(goal: str, worker_outputs: List[str], blackboard: Dict[str, Any]) -> str:
    lines = []
    for i, out in enumerate(worker_outputs):
        lines.append(f"### worker#{i}\n{out[:_GROUP_TEXT_CAP]}")
    bb_text = json.dumps(
        {k: v for k, v in (blackboard or {}).items() if k not in ("_authors",)},
        ensure_ascii=False, indent=2,
    )
    return (
        "## 群 swarm 综合（synthesizer，xlb_swarm_v1）\n"
        f"目标（goal）: {goal}\n\n"
        "## 输入：各 worker 产出（已验证通过）\n" + "\n\n".join(lines) + f"\n\n### 黑板（合并后）\n{bb_text}\n\n"
        "## 硬约束\n"
        "1. 只综合，不重做；把各 worker 结论合成一段「群结论段」写在正文返回；\n"
        "2. **正文交付不落盘**：不要 write_file，回复正文就是交付物（系统直接写回群流）。"
    )


def _tail_line(text: str, *needles: str) -> str:
    """取正文最后一行非空文本（verifier gate 判定只看结尾机器可读标记）。"""
    for line in (text or "").splitlines()[::-1]:
        s = line.strip()
        if s:
            return s
    return ""


def _gate_from_output(output: str) -> str:
    """verifier 输出 → gate 判定（宁缺勿误放，对照 verifier 完成语义）。

    - 输出最后一行含 `gate: pass` → "pass"（机器可读标记写在正文末尾）；
    - 含 `gate: blocked`（尾行或正文任意位置）→ "blocked"；
    - 无标记 / verifier 自身失败 → "blocked"（证据不足默认不放行）。
    """
    tail = _tail_line(output)
    if "gate: pass" in tail:
        return "pass"
    if "gate: blocked" in tail:
        return "blocked"
    body = (output or "").lower()
    if "gate: blocked" in body:
        return "blocked"
    return "blocked"


def _missing_from_output(output: str) -> List[str]:
    """从 verifier 正文抽 missing work 清单（行级，容错）。"""
    out: List[str] = []
    for line in (output or "").splitlines():
        s = line.strip()
        low = s.lower()
        if low.startswith("- missing") or s.startswith("缺失") or "missing work" in low:
            out.append(s.lstrip("- ").strip())
    return out


# ════════════════════════════════════════════════════════════════════
# 主入口
# ════════════════════════════════════════════════════════════════════

def swarm_enabled() -> bool:
    """env 开关判定（XIAOLEI_GROUP_SWARM=1 才启用入口，默认关）。"""
    return os.environ.get(ENV_GROUP_SWARM) == "1"


def _require_enabled() -> None:
    if not swarm_enabled():
        raise SwarmEnvDisabledError(
            f"{ENV_GROUP_SWARM} 未开（=1 才启用群 swarm 入口，默认关）"
        )


def _require_topic(gid: str) -> str:
    """topic 在才允许 run_swarm（400 语义）。"""
    row = group_store.get_group(gid)
    if row is None:
        raise KeyError(gid)
    topic = str(row.get("topic") or "").strip()
    if not topic:
        raise SwarmNoTopicError(f"群 {gid} 无 topic，不允许 run_swarm（400）")
    return topic


def run_swarm(
    gid: str,
    topic: Optional[str],
    workers: Sequence[str],
    verifier_sid: str,
    *,
    idempotency_key: Optional[str] = None,
    runner: Optional[Any] = None,
    timeout_s: Optional[int] = None,
) -> Dict[str, Any]:
    """跑一整轮群 swarm（planning root → workers → verifier → synthesizer）。

    Args:
        gid: 群 id（必须存在且带 topic）。
        topic: 群主题（None → 取群定义里的 topic；都没有 → SwarmNoTopicError）。
        workers: 分工 worker 的 sid/bot 列表（顺序跑，各 worker 一个子代理；
                 并发是 T4 relay 的事，分期 1 顺序跑不踩 session 状态）。
        verifier_sid: verifier 会话 sid（独立子代理跑，证据门槛）。
        idempotency_key: 崩溃恢复幂等键（对照 kanban_swarm idempotency_key）。
        runner: 注入跑子代理的 callable（测试 fake 用）；默认走 spawn_subagent 公共 API。
        timeout_s: 单 worker/verifier/synthesizer 执行预算覆盖（默认 _WORKER_TIMEOUT_S）。

    Returns:
        {
          "ok": bool,                     # synthesizer 写回成功才算 ok
          "gate": "pass" | "blocked",
          "missing": [..],                # blocked 时缺失清单
          "worker_sids": [..],            # 拓扑（机器可读）
          "verifier_sid": str,
          "synthesizer_sid": str,
          "idempotency_key": str,
          "facts": {..},                 # 黑板机器可读事实（崩溃恢复读它）
        }

    红线:
      - verifier blocked → 不启动 synthesizer，missing work 写回群流后终止；
      - 入口默认关（XIAOLEI_GROUP_SWARM != 1 时 SwarmEnvDisabledError）；
      - 无 topic 拒绝（SwarmNoTopicError，端点层转 400）。
    """
    _require_enabled()
    topic = str(topic or "").strip()
    _require_topic(gid)  # 群定义必须带 topic 才放行（400 语义）
    if not topic:
        topic = str(group_store.get_group(gid).get("topic") or "").strip()
    workers = [str(s) for s in (workers or []) if str(s).strip()]
    if not workers:
        raise ValueError("workers 不能为空（swarm 至少 1 个 worker）")
    verifier_sid = str(verifier_sid or "").strip()
    if not verifier_sid:
        raise ValueError("verifier_sid 必填")
    key = str(idempotency_key or uuid.uuid4().hex[:12])

    run = runner or _run_one
    timeout_s = timeout_s or _WORKER_TIMEOUT_S

    # planning root 即时完成 + 黑板拓扑（kind 机器可读事实，崩溃恢复认它）
    blackboard_post(
        gid, "topology",
        {
            "kind": SWARM_KIND,
            "goal": topic,
            "worker_count": len(workers),
            "worker_sids": workers,
            "verifier_sid": verifier_sid,
            "synthesizer_sid": "synth",
            "idempotency_key": key,
        },
        author="planning-root",
    )

    # workers（顺序跑，每个写黑板 worker_<i> 事实 + 产出进黑板）
    worker_outputs: List[str] = []
    worker_facts: List[Dict[str, Any]] = []
    for i, sid in enumerate(workers):
        brief = str(sid).split("::", 1)[1] if "::" in str(sid) else ""
        task_text = _worker_task(topic, i, brief)
        result = run(task_text, "general", sid, timeout_s=timeout_s)
        ok = bool((result or {}).get("success"))
        output = str((result or {}).get("output") or "").strip()
        session_id = str((result or {}).get("session_id") or "")
        worker_outputs.append(output if output else "(该 worker 无产出)")
        worker_facts.append({
            "status": "done" if ok else "error",
            "session_id": session_id,
            "output_cap": output[:_GROUP_TEXT_CAP] if ok else "",
            "ts": time.time(),
        })
        blackboard_post(gid, f"worker_{i}", worker_facts[i], author=sid)

    # verifier（独立子代理，硬口径 gate）
    bb_now = blackboard_latest(gid)
    ver_task = _verifier_task(topic, worker_outputs, bb_now)
    ver_result = run(ver_task, "general", verifier_sid, timeout_s=timeout_s)
    ver_ok = bool((ver_result or {}).get("success"))
    ver_output = str((ver_result or {}).get("output") or "").strip()
    ver_sid_run = str((ver_result or {}).get("session_id") or "")
    gate = _gate_from_output(ver_output) if ver_ok else "blocked"
    missing = _missing_from_output(ver_output) if gate == "blocked" else []
    ver_fact = {
        "gate": gate,
        "missing": missing,
        "session_id": ver_sid_run,
        "ts": time.time(),
    }
    blackboard_post(gid, "verifier", ver_fact, author=verifier_sid)

    facts = _swarm_facts(gid)
    base = {
        "worker_sids": workers,
        "verifier_sid": verifier_sid,
        "synthesizer_sid": "synth",
        "idempotency_key": key,
        "facts": facts,
        "gate": gate,
        "missing": missing,
    }

    if gate == "blocked":
        # 红线: blocked → 不启动 synthesizer，missing work 写回群流后终止
        missing_text = "\n".join(
            [f"⚠️ 群 swarm 验证未通过（gate: blocked），synthesizer 未启动"]
            + [f"- {m}" for m in missing] or ["- （verifier 未给出具体缺失项，请重跑 verifier）"]
        )
        try:
            group_store.add_message(gid, role="bot", text=missing_text,
                                    from_sid=verifier_sid, mode="swarm_blocked")
        except Exception as e:  # noqa: BLE001 — 群已删不该炸编排
            logger.warning("swarm blocked 写回群 %s 失败: %s", gid, e)
        base["ok"] = False
        base["blocked"] = True
        return base

    # pass → synthesizer（GENERAL 子代理，正文交付不落盘）
    bb_now = blackboard_latest(gid)
    synth_task = _synth_task(topic, worker_outputs, bb_now)
    synth_result = run(synth_task, "general", "synth", timeout_s=timeout_s)
    synth_ok = bool((synth_result or {}).get("success"))
    synth_output = str((synth_result or {}).get("output") or "").strip()
    synth_sid_run = str((synth_result or {}).get("session_id") or "synth")
    synth_fact = {"status": "done" if synth_ok else "error",
                  "session_id": synth_sid_run, "ts": time.time()}
    blackboard_post(gid, "synthesizer", synth_fact, author="synth")

    conclusion = synth_output or "(synthesizer 无正文产出)"
    try:
        group_store.add_message(
            gid, role="bot",
            text=f"【群结论】{conclusion[:_GROUP_TEXT_CAP]}",
            from_sid=group_store.GROUP_SYNTHESIZER,
            mode="swarm_synth",
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("swarm synthesizer 写回群 %s 失败: %s", gid, e)
        base["ok"] = False
        base["synth_write_failed"] = True
        return base

    base["ok"] = True
    base["conclusion"] = conclusion
    base["facts"] = _swarm_facts(gid)
    return base


def swarm_resume(
    gid: str,
    idempotency_key: str,
    *,
    runner: Optional[Any] = None,
    timeout_s: Optional[int] = None,
) -> Dict[str, Any]:
    """崩溃恢复：按黑板里已落地的机器可读事实跳过已完成节点，不从头重做。

    对照 task_continuation 的「只补抓缺的 / 不从头重做」硬约束口径：
      - 黑板无拓扑（kind=SWARM_KIND 的 topology 键不存在）→ 无从恢复，报不可恢复；
      - 拓扑里 idempotency_key 对不上 → 不是同一轮 swarm，拒绝（防串场）；
      - 哪些 worker_<i> / verifier / synthesizer 已 done → 跳过；
      - 补跑缺的 worker / verifier，再按 gate 决定 synthesizer。

    Returns: 与 run_swarm 同构的 dict（ok/gate/missing/facts/...）。
    """
    _require_enabled()
    key = str(idempotency_key or "").strip()
    if not key:
        raise ValueError("swarm_resume 必须给 idempotency_key")
    facts = _swarm_facts(gid)
    if not facts:
        return {"ok": False, "unrecoverable": True,
                "reason": "黑板无 topology 事实（kind=xlb_swarm_v1），不可恢复"}
    topo = facts["topology"]
    if str(topo.get("idempotency_key") or "") != key:
        return {"ok": False, "unrecoverable": True,
                "reason": f"idempotency_key 不匹配（黑板 {topo.get('idempotency_key')} != 请求 {key}），拒绝恢复"}

    run = runner or _run_one
    timeout_s = timeout_s or _WORKER_TIMEOUT_S
    sids: List[str] = [str(s) for s in (topo.get("worker_sids") or [])]
    n = int(topo.get("worker_count") or len(sids))
    goal = str(topo.get("goal") or "")

    worker_outputs: List[str] = []
    for i in range(n):
        fact = facts.get(f"worker_{i}")
        if isinstance(fact, dict) and fact.get("status") == "done":
            worker_outputs.append(str(fact.get("output_cap") or "(worker 已 done，正文在黑板)"))
            continue
        sid = sids[i] if i < len(sids) else f"worker_{i}"
        brief = str(sid).split("::", 1)[1] if "::" in str(sid) else ""
        task_text = _worker_task(goal, i, brief)
        result = run(task_text, "general", sid, timeout_s=timeout_s)
        ok = bool((result or {}).get("success"))
        out = str((result or {}).get("output") or "").strip()
        worker_outputs.append(out if out else "(该 worker 无产出)")
        blackboard_post(gid, f"worker_{i}", {
            "status": "done" if ok else "error",
            "session_id": str((result or {}).get("session_id") or ""),
            "output_cap": out[:_GROUP_TEXT_CAP] if ok else "",
            "ts": time.time(),
        }, author=sid)

    verifier_sid = str(topo.get("verifier_sid") or "verifier")
    ver_fact = facts.get("verifier")
    if isinstance(ver_fact, dict) and ver_fact.get("gate") in ("pass", "blocked"):
        gate = ver_fact["gate"]
        missing = [str(m) for m in (ver_fact.get("missing") or [])]
    else:
        bb_now = blackboard_latest(gid)
        ver_task = _verifier_task(goal, worker_outputs, bb_now)
        ver_result = run(ver_task, "general", verifier_sid, timeout_s=timeout_s)
        ver_ok = bool((ver_result or {}).get("success"))
        ver_output = str((ver_result or {}).get("output") or "").strip()
        gate = _gate_from_output(ver_output) if ver_ok else "blocked"
        missing = _missing_from_output(ver_output) if gate == "blocked" else []
        blackboard_post(gid, "verifier", {
            "gate": gate, "missing": missing,
            "session_id": str((ver_result or {}).get("session_id") or ""),
            "ts": time.time(),
        }, author=verifier_sid)

    base = {
        "worker_sids": sids,
        "verifier_sid": verifier_sid,
        "synthesizer_sid": "synth",
        "idempotency_key": key,
        "gate": gate,
        "missing": missing,
        "facts": _swarm_facts(gid),
        "resumed": True,
    }

    if gate == "blocked":
        try:
            missing_text = "\n".join(
                ["⚠️ 群 swarm 验证未通过（gate: blocked），synthesizer 未启动"]
                + [f"- {m}" for m in missing] or ["- （verifier 未给出具体缺失项）"]
            )
            group_store.add_message(gid, role="bot", text=missing_text,
                                    from_sid=verifier_sid, mode="swarm_blocked")
        except Exception as e:  # noqa: BLE001
            logger.warning("swarm resume blocked 写回群 %s 失败: %s", gid, e)
        base["ok"] = False
        base["blocked"] = True
        return base

    synth_fact = facts.get("synthesizer")
    if isinstance(synth_fact, dict) and synth_fact.get("status") == "done":
        base["ok"] = True
        base["conclusion"] = "(synthesizer 已 done，正文在群流)"
        base["facts"] = _swarm_facts(gid)
        return base

    bb_now = blackboard_latest(gid)
    synth_task = _synth_task(goal, worker_outputs, bb_now)
    synth_result = run(synth_task, "general", "synth", timeout_s=timeout_s)
    synth_ok = bool((synth_result or {}).get("success"))
    synth_output = str((synth_result or {}).get("output") or "").strip()
    blackboard_post(gid, "synthesizer", {
        "status": "done" if synth_ok else "error",
        "session_id": str((synth_result or {}).get("session_id") or "synth"),
        "ts": time.time(),
    }, author="synth")
    try:
        group_store.add_message(
            gid, role="bot",
            text=f"【群结论】{synth_output[:_GROUP_TEXT_CAP]}",
            from_sid=group_store.GROUP_SYNTHESIZER,
            mode="swarm_synth",
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("swarm resume synthesizer 写回群 %s 失败: %s", gid, e)
        base["ok"] = False
        base["synth_write_failed"] = True
        return base
    base["ok"] = True
    base["conclusion"] = synth_output
    base["facts"] = _swarm_facts(gid)
    return base


__all__ = [
    "ENV_GROUP_SWARM",
    "SWARM_KIND",
    "GROUP_SYNTHESIZER",
    "SwarmNoTopicError",
    "SwarmEnvDisabledError",
    "swarm_enabled",
    "blackboard_post",
    "blackboard_latest",
    "run_swarm",
    "swarm_resume",
]
