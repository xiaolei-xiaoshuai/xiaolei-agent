"""启动重扫 — 进程重启后 re-admit 后台子代理终态 (对标 OpenCode kv marker 机制)。

背景:
  后台子代理 (spawn_background) 跑起来时, 终态信号靠 mailbox TRIGGER 投递给
  wait_agent / list_agents。但 mailbox 是进程内 in-memory 的 — 进程崩溃/重启后,
  所有 mailbox 全丢, 主代理再也无法 wait 到这些子代理的终态。

  子代理 JSON (~/.xiaolei/subagent_sessions/{sid}.json) 是落盘的, 状态/结果/错误
  都在。本模块在启动时重扫该目录, 把"已有终态但 mailbox 没重建"的子代理的终态
  重新投进一个轻量 re-admit mailbox, 让 wait_agent / list_agents 在新进程里仍能
  查到它们。

设计 (对齐 OpenCode Job.pendingBackground + kv marker 的 re-admit 语义):
  - 只重投"终态" (completed / error / idle_timeout / interrupted) 的会话;
    running/pending 的会话在重启后已不可能在跑, 留给 _reclaim_if_stale 的崩溃回收
    (1 小时 TTL), 不在这里强行判定。
  - 每个重投会话挂一个一次性 mailbox: enqueue 一条 kind=<终态> 的 TRIGGER 消息
    (与 _bg_run 的终态信号同款形态), 主代理 wait_agent 命中即可见。
  - 只读 JSON, 不写盘, 不碰 SQLite; 永不抛。
  - gate: XIAOLEI_RESCAN_SUBAGENT=0 可关 (默认开); 非 CLI/服务启动入口 (如测试)
    调 rescan_terminal_sessions 也安全 (幂等, 无副作用)。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

# 终态集合 — 与 types.py 的 _TERMINAL_STATES 对齐 (这里独立定义避免循环 import)
_TERMINAL_STATES = frozenset({"completed", "error", "idle_timeout", "interrupted"})


def _gated() -> bool:
    """env gate: XIAOLEI_RESCAN_SUBAGENT=0 关, 其余 (含未设) 开。"""
    return os.environ.get("XIAOLEI_RESCAN_SUBAGENT", "1") != "0"


def rescan_terminal_sessions() -> Dict[str, Any]:
    """启动重扫: 把落盘 JSON 里"已有终态"的后台子代理 re-admit 进新进程 mailbox。

    幂等 — 重复调用会按 sid 覆盖 mailbox (get_mailbox 幂等), 不累积。
    永不抛; 任何异常都静默降级为"跳过该会话", 不影响启动。

    Returns:
        {"rescanned": int, "terminal": int, "skipped": int, "errors": [str]}
        - rescanned: 成功重投的终态会话数
        - terminal:  扫到的终态会话总数 (含跳过)
        - skipped:   非终态 (running/pending) 或解析失败的会话数
        - errors:    逐条原因 (短文本, 便于排查)
    """
    out: Dict[str, Any] = {"rescanned": 0, "terminal": 0, "skipped": 0, "errors": []}
    if not _gated():
        out["gated_off"] = True
        return out

    from core.paths import state_dir
    from core.multi_agent_v2.agents.subagent import mailbox as _mb

    try:
        base = state_dir() / "subagent_sessions"
    except Exception as e:
        out["errors"].append(f"state_dir 解析失败: {e}")
        return out

    if not base.is_dir():
        # 目录不存在 = 首次运行 / 纯测试环境, 无会话可扫 (不是错误)
        return out

    import glob
    json_files = glob.glob(str(base / "*.json"))
    if not json_files:
        return out

    for path in json_files:
        sid = os.path.basename(path)[:-5]  # 去掉 .json
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            out["skipped"] += 1
            out["errors"].append(f"{sid}: JSON 解析失败 {e}")
            continue

        state = str(data.get("state", ""))
        if state not in _TERMINAL_STATES:
            # 非终态 (running/pending) — 重启后已不可能在跑, 留给崩溃回收, 不重投
            out["skipped"] += 1
            continue

        # 终态会话 — 重投 mailbox (与 _bg_run 终态信号同款形态)
        out["terminal"] += 1
        try:
            mb = _mb.get_mailbox(sid)
            err = data.get("error")
            result = (data.get("result") or "")
            _kind = state if state != "idle_timeout" else "error"
            mb.enqueue(
                _mb.InterAgentMessage(
                    author_session=sid,
                    content=(f"{state}: session_id={sid} | "
                             f"{(str(result) or str(err) or '')[:200]}"),
                    kind=_kind,
                ),
                mode=_mb.DeliveryMode.TRIGGER,
            )
            out["rescanned"] += 1
        except Exception as e:
            out["skipped"] += 1
            out["errors"].append(f"{sid}: mailbox 重投失败 {e}")

    if out["rescanned"]:
        logger.info(
            "subagent 启动重扫: re-admit %d/%d 个终态后台子代理 (目录 %s)",
            out["rescanned"], out["terminal"], base,
        )
    return out


__all__ = ["rescan_terminal_sessions"]
