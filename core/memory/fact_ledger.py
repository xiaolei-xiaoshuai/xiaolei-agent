"""事实账本 — 把「客观事实」聚合成单一权威，供完成门与续接记录读取。

## 为什么 (2026-12-17, oil-pipe session 9c50ab1e)

agent 从没启动服务，却在 final_answer 写「9200 ✅ 9300 ✅」；框架把这句自述写进
turn_summary 标「✅ 已完成」，下一轮又读回当真相 —— **自述既是记录源又是判据，
谎言自我传播**。本模块把散落在各处的客观事实源聚合成一本账，让完成判定和便签
投影都读事实、不读自述。

## 复用的客观源（不重复采集，全部 best-effort）

- `fact_receipt`      : 每条工具的结构化回执（命令/退出码/成功失败）—— 工具真值
- `spec_evidence`     : `git_changed_files()` 真实 git diff —— 文件真值
- `verify_claim`      : `verification_runs/latest_verification/_last_write_idx` —— 测试真值
- `run_state`         : `_files_written/_write_text/run_dir` —— 行为真值 + 原子写

## 开关

`XIAOLEI_CHECKPOINT_TRUTH`（默认 1/开，2026-12-18 P0-B；显式设 0/off 回滚旧行为）。关闭时所有入口短路。

## 红线

账本任何失败都不阻断主流程（全部 try/except 吞）；写盘用 tmp + os.replace 原子写。
纯函数式聚合，`build_ledger` 不依赖开关，便于单测直接验证。
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_LEDGER_FILE = "facts.json"

# final_answer 里的「端口已开」声称：9200 ✅ / 9300 已启动 / 9400 监听中 / 9500 可访问
_PORT_CLAIM_RE = re.compile(
    r"(\d{4,5})\s*(?:✅|✔|已开|已启动|已监听|监听中|可访问|可测|开放)",
    re.U,
)
# 完成类自述（仅作参考，不驱动判定）
_DONE_CLAIM_RE = re.compile(r"已完成|已补齐|已打开|已启动|已修复|全部完成|已拉起", re.U)

# 真实探活命令（echo / 写文件不算）
_PROBE_CMD_RE = re.compile(
    r"\b(lsof|ss|netstat|curl|nc|ping|kubectl|systemctl)\b", re.I
)


def enabled() -> bool:
    """总开关，**默认开**（2026-12-18 P0-B：账本对账是 checkpoint 战略主链路，
    默认关会导致 mismatch 连日志都不打、弹窗判词全空）。
    显式设 0/off/false/no 回滚旧行为。"""
    return os.environ.get("XIAOLEI_CHECKPOINT_TRUTH", "1").strip().lower() in {
        "1", "on", "true", "yes",
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sid(ctx: Any) -> str:
    return str(getattr(ctx, "_session_id", "") or "") if ctx is not None else ""


def _ledger_path(sid: str) -> Optional[Path]:
    if not sid:
        return None
    try:
        from core.memory import run_state as _rs
        return _rs.run_dir(sid) / _LEDGER_FILE
    except Exception:
        return None


# ── 聚合（纯函数，无副作用）────────────────────────────────────────────────

def _files_facts(ctx: Any, repo_root: Optional[str], include_git: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "written": [], "written_abs": [], "git_changed": [],
        "verified": [], "shadow_changed": [],
    }
    try:
        from core.memory import run_state as _rs
        out["written"] = list(_rs._files_written(ctx) or [])
    except Exception:
        pass
    try:
        out["written_abs"] = sorted(str(p) for p in (getattr(ctx, "_written_file_paths", None) or set()))
    except Exception:
        pass
    try:
        out["verified"] = [str(p) for p in (getattr(ctx, "_verified_deliverable_paths", None) or [])]
    except Exception:
        pass
    if include_git and repo_root:
        try:
            from core.multi_agent_v2.agents.spec_evidence import git_changed_files
            out["git_changed"] = sorted(git_changed_files(repo_root) or [])
        except Exception:
            pass
    return out


def _tools_facts(ctx: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "total": 0, "ok": 0, "fail": 0,
        "exec_receipts": [], "last_exit": None, "last_did_pass": None,
    }
    results = list(getattr(ctx, "tool_results", None) or [])
    out["total"] = len(results)
    try:
        from core.multi_agent_v2.tools.fact_receipt import (
            receipt_of, exit_code_of, did_pass,
        )
    except Exception:
        receipt_of = exit_code_of = did_pass = lambda _r: None  # type: ignore
    for r in results:
        if not isinstance(r, dict):
            continue
        if r.get("success"):
            out["ok"] += 1
        else:
            out["fail"] += 1
        tc = r.get("tool_call") or {}
        if tc.get("name") not in ("execute_shell", "execute_python"):
            continue
        receipt = receipt_of(r) or {}
        if receipt.get("kind") != "exec" and not receipt:
            continue
        code = exit_code_of(r)
        out["exec_receipts"].append({
            "target": str(receipt.get("target") or "")[:300],
            "exit": code,
            "did_pass": did_pass(r),
            "ok": bool(r.get("success")),
        })
        if code is not None:
            out["last_exit"] = code
        dp = did_pass(r)
        if dp is not None:
            out["last_did_pass"] = bool(dp)
    return out


def _tests_facts(ctx: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "runs": [], "last": None, "verdict": "unknown",
        "pass_after_last_write": False,
    }
    try:
        from core.multi_agent_v2.agents.verify_claim import (
            verification_runs, latest_verification, _last_write_idx,
        )
        results = list(getattr(ctx, "tool_results", None) or [])
        runs = verification_runs(results) or []
        out["runs"] = [
            {"idx": r.get("idx"), "command": r.get("command"), "verdict": r.get("verdict")}
            for r in runs
        ]
        last = latest_verification(results)
        out["last"] = last
        out["verdict"] = (last or {}).get("verdict") or "unknown"
        last_write = _last_write_idx(results)
        last_pass = -1
        for r in runs:
            if r.get("verdict") == "pass":
                last_pass = max(last_pass, int(r.get("idx", -1)))
        out["pass_after_last_write"] = bool(last_pass > last_write)
    except Exception:
        pass
    return out


def _progress_facts(ctx: Any) -> Dict[str, Any]:
    todos = []
    try:
        for t in (getattr(ctx, "active_todos", None) or []):
            if isinstance(t, dict):
                todos.append({
                    "content": str(t.get("content", "") or "").strip(),
                    "status": str(t.get("status", "pending") or "pending"),
                })
    except Exception:
        pass
    done = sum(1 for t in todos if t["status"].lower() in ("completed", "done"))
    return {
        "todos": todos, "done": done, "total": len(todos),
        "rounds": int(getattr(ctx, "react_depth", 0) or 0),
        "max_rounds": int(getattr(ctx, "max_iterations", 0) or 0),
        "exit_reason": str(getattr(ctx, "exit_reason", "") or ""),
    }


def _claim_facts(ctx: Any, final_answer: str) -> Dict[str, Any]:
    ports = sorted(set(_PORT_CLAIM_RE.findall(final_answer or "")))
    return {
        "declared_complete": bool(getattr(ctx, "_agent_declared_complete", False)),
        "final_answer": str(final_answer or "")[:200],
        "self_reported_ports": ports,
        "has_done_claim": bool(_DONE_CLAIM_RE.search(final_answer or "")),
    }


def build_ledger(
    ctx: Any,
    sid: Optional[str] = None,
    repo_root: Optional[str] = None,
    include_git: bool = True,
) -> Dict[str, Any]:
    """聚合账本（纯函数）。include_git=False 走廉价分支，供每步 touch。"""
    _sid_v = sid if sid is not None else _sid(ctx)
    fa = str(getattr(ctx, "final_answer", "") or "") if ctx is not None else ""
    ledger: Dict[str, Any] = {
        "schema": 1,
        "sid": _sid_v,
        "ts": _now(),
        "truth_on": enabled(),
        "files": _files_facts(ctx, repo_root, include_git),
        "tests": _tests_facts(ctx),
        "tools": _tools_facts(ctx),
        "progress": _progress_facts(ctx),
        "claim": _claim_facts(ctx, fa),
        "verdict": {
            "by_facts": False, "claim_matches_facts": True,
            "mismatch": False, "reasons": [],
        },
    }
    matches, mismatch, reasons = reconcile_claim(ledger, fa)
    ledger["verdict"]["claim_matches_facts"] = matches
    ledger["verdict"]["mismatch"] = mismatch
    ledger["verdict"]["reasons"] = reasons
    ledger["verdict"]["by_facts"] = _by_facts(ledger)
    return ledger


def reconcile_claim(ledger: Dict[str, Any], final_answer: str) -> Tuple[bool, bool, List[str]]:
    """对账 agent 声称的状态 vs 工具客观事实。

    返回 (matches, mismatch, reasons)。只对「端口已开」这类可核对的具体声称判定；
    没有具体声称时不误报 mismatch（纯问答/分析任务照常）。
    """
    reasons: List[str] = []
    claim = ledger.get("claim") or {}
    ports = list(claim.get("self_reported_ports") or [])
    tools = ledger.get("tools") or {}
    # 只有「跑绿 + 真实探活命令」才算证据：echo "9200 LISTEN" / 写文件都不算。
    receipts = [
        r for r in (tools.get("exec_receipts") or [])
        if r.get("did_pass") is True and _PROBE_CMD_RE.search(str(r.get("target") or ""))
    ]
    if not ports:
        return True, False, reasons

    # 每条声称的端口，都要有一条「跑绿的探活命令」证据覆盖它。
    evidence_targets = " ".join(str(r.get("target") or "") for r in receipts)
    missing = [p for p in ports if p not in evidence_targets]
    if missing:
        reasons.append(
            "端口声称无成功探活回执: " + ",".join(missing)
            + ("（无 did_pass 的执行证据）" if not receipts else "")
        )
        return False, True, reasons
    return True, False, reasons


def _by_facts(ledger: Dict[str, Any]) -> bool:
    """门按客观事实算出的完成判定（不读 agent 自述）。

    注意：这只是账本侧的「事实充分性」信号，最终完成仍由 react_core 完成门结合
    任务类型/契约决定。无 todo 的纯问答不在此处判死（返回 True 表示「事实未否定」）。
    """
    progress = ledger.get("progress") or {}
    if int(progress.get("total", 0)) > 0 and int(progress.get("done", 0)) < int(progress.get("total", 0)):
        return False
    if (ledger.get("verdict") or {}).get("mismatch"):
        return False
    return True


# ── 写入 / 读取 ─────────────────────────────────────────────────────────────

def touch(ctx: Any) -> Optional[Dict[str, Any]]:
    """每步轻量刷新：只重算 tools/progress/claim，不跑 git。更新 ctx._fact_ledger。"""
    if ctx is None or not enabled():
        return None
    try:
        ledger = build_ledger(ctx, include_git=False)
        ctx._fact_ledger = ledger
        return ledger
    except Exception as e:
        logger.debug(f"fact_ledger.touch skipped: {e}")
        return None


def write(ctx: Any) -> Optional[Dict[str, Any]]:
    """每轮全量落盘：build(含 git/verify) + 原子写 facts.json。"""
    if ctx is None or not enabled():
        return None
    sid = _sid(ctx)
    path = _ledger_path(sid)
    if not path:
        return None
    try:
        repo_root = str(getattr(ctx, "_cwd", None) or os.getcwd())
        ledger = build_ledger(ctx, sid=sid, repo_root=repo_root, include_git=True)
        ctx._fact_ledger = ledger
        from core.memory import run_state as _rs
        _rs._write_text(path, json.dumps(ledger, ensure_ascii=False, indent=2))
        return ledger
    except Exception as e:
        logger.debug(f"fact_ledger.write skipped: {e}")
        return None


def load(sid: str) -> Optional[Dict[str, Any]]:
    """读回 facts.json（续接/渲染用）。无账本 → None。"""
    path = _ledger_path(sid)
    if not path or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def current(ctx: Any) -> Optional[Dict[str, Any]]:
    """取当前内存账本（收尾投影用），无则按开关补 build 一次。"""
    if ctx is None or not enabled():
        return None
    mem = getattr(ctx, "_fact_ledger", None)
    if isinstance(mem, dict) and mem:
        return mem
    return touch(ctx)


__all__ = [
    "enabled", "build_ledger", "reconcile_claim", "touch", "write", "load", "current",
]
