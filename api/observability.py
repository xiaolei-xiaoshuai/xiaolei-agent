"""observability.py — M1.7 provider 健康 / 子代理活动的薄观测层（零 core 改动）

数据源全部是**已有事实**：
- LLM 健康：`log_llm_call` 落账的 `llm_latency.jsonl`（core/engine/llm_backend.py，
  env XIAOLEI_LLM_LATENCY_LOG 可覆盖，测试走 tmp_path hermetic）——本构建按
  **model 名**分桶（日志无 provider 字段；主 checkout 的 provider_health 全量
  分桶心跳需合入后替换，接口形状不变）。
- 子代理活动：`subagent/spawn.list_agents`（live mailbox + phase）∩
  `SubagentSessionManager.get_children(sid)`（父子登记）+ `mailbox.peek()`（非破坏性）。

本构建语义近似（如实标注，UI 不假装精确）：
- `inflight` = 本进程在飞 agent 回合数（build 无 per-provider inflight 闸）
- `queue_depth` = 0（build 无 FIFO 队列闸；有闸的 build 接真值）
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def latency_log_path() -> Path:
    """与 core/engine/llm_backend._llm_latency_log_path 同口径（env 可覆盖）。"""
    return Path(os.environ.get("XIAOLEI_LLM_LATENCY_LOG") or
                str(Path(__file__).resolve().parents[1] / "core" / "data" / "llm_latency.jsonl"))


def _parse_ts(line: Dict[str, Any]) -> Optional[float]:
    """JSONL ts 形如 2026-10-23T19:37:14 → epoch 秒；坏行 None。"""
    raw = line.get("ts")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def provider_health_snapshot(
    log_path: Optional[Path] = None,
    window_s: float = 180.0,
    now: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """按 model 分桶的健康快照（协议 XlbSseEventFuture['provider.health'] 形状）。

    返回 [{provider(=model), success_3min, rpm_eff, inflight: 0, queue_depth: 0}]
    inflight/queue_depth 由调用方（路由层）用进程事实填充，这里只算日志窗口。
    """
    p = log_path or latency_log_path()
    if not p.exists():
        return []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()[-400:]
    except OSError:
        return []
    now = now if now is not None else time.time()
    buckets: Dict[str, Dict[str, int]] = {}
    for raw in lines:
        try:
            d = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        ts = _parse_ts(d)
        if ts is None or now - ts > window_s:
            continue
        model = str(d.get("model") or "unknown")
        b = buckets.setdefault(model, {"success_3min": 0, "last_60s": 0})
        if d.get("outcome") == "ok":
            b["success_3min"] += 1
        if now - ts <= 60.0:
            b["last_60s"] += 1
    return [
        {
            "provider": model,
            "success_3min": b["success_3min"],
            "rpm_eff": b["last_60s"],  # 本 build 无 AIMD 有效速率，按近 60s 逻辑请求数
            "inflight": 0,  # 路由层用进程在飞回合数覆盖
            "queue_depth": 0,  # 本 build 无 FIFO 队列闸
        }
        for model, b in sorted(buckets.items())
    ]


def session_live_agents(sid: str) -> List[Dict[str, Any]]:
    """会话在飞**后台**子代理（live mailbox ∩ 父子登记），协议 agent 事件形状。

    每项 {task_id, phase, mailbox_digest}（+ depth/task 附加，UI 自由）。
    父登记在 SubagentSessionManager（types.py get_children），活动事实源 =
    spawn.list_agents 的 live 集合 + mailbox.peek()（非破坏性，不 drain）。
    异常（模块缺失/会话不存在）→ 空列表，不炸薄路由。
    """
    try:
        from core.multi_agent_v2.agents.subagent import mailbox as _mb
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        from core.multi_agent_v2.agents.subagent.spawn import list_agents
    except Exception:  # noqa: BLE001 — 薄路由对 core 缺失保持优雅
        return []
    try:
        live = list_agents(include_completed=False)
        live_ids = {a["session_id"] for a in live.get("agents", [])}
        live_map = {a["session_id"]: a for a in live.get("agents", [])}
        children = get_session_manager().get_children(sid)
        rows: List[Dict[str, Any]] = []
        for child in children:
            cid = child.session_id
            if cid not in live_ids:
                continue
            entry = live_map[cid]
            digest = ""
            mb = _mb.get_mailbox(cid)
            peek = mb.peek()
            if peek is not None:
                digest = str(peek.content)[:120]
            rows.append({
                "task_id": cid,
                "phase": entry.get("phase", "exploring"),
                "mailbox_digest": digest,
                "mailbox_depth": mb.depth,
                "task": entry.get("task", ""),
                "profile": entry.get("profile", ""),
                "ts": time.time(),  # 2026-10-26 additive: last_seen 秒级定位（前端"在飞 Ns"基准）
            })
        rows.sort(key=lambda r: r["task_id"])
        return rows
    except Exception:  # noqa: BLE001 — 薄路由永不把 core 异常抛给 UI
        return []
