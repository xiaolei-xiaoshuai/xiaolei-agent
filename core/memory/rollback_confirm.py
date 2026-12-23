"""核对确认/回滚弹窗数据模块 — core 零 UI，只挂 ctx 数据。

当验证证据门/契约门拦截（_attach_verification_blocked / 契约门兜底）且
存在可用检查点时，在 ctx 上挂 rollback_confirm 载体，供 CLI 弹窗渲染
「回滚续做」选项。用户选中后，CLI 侧调用 rollback_action_selected 把
文件恢复到检查点状态，再续跑任务。

架构红线：core 不 import 任何 UI (curses/prompt_toolkit/cli.*)，
只产结构化数据，零 UI。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from core.memory.compaction_checkpoint import (
    CompactionCheckpoint,
    FileSnapshot,
    get_compaction_manager,
)
from core.paths import data_path
from core.patches import restore as _patches_restore
from core.services.checkpoints import list_checkpoints as _ckpt_list_checkpoints

logger = logging.getLogger(__name__)

__all__ = [
    "RollbackConfirmPayload",
    "maybe_mount_rollback_confirm",
    "rollback_action_selected",
    "list_available_checkpoints",
    "find_checkpoint",
    "list_all_checkpoints",
    "find_latest_failure_checkpoint",
]


@dataclass
class RollbackConfirmPayload:
    """回滚确认载体：挂到 ctx.rollback_confirm，CLI 侧读取渲染弹窗。

    checkpoint_id — 回滚目标检查点 ID（支持前缀匹配）
    checkpoint_summary — 该检查点的摘要（供弹窗描述显示）
    files_to_rollback — 将被回滚的文件路径列表
    reason — 为什么要回滚（验证/契约失败的归因）
    action — 固定 "rollback"
    """

    checkpoint_id: str
    checkpoint_summary: str
    files_to_rollback: list[str] = field(default_factory=list)
    reason: str = ""
    action: str = "rollback"


def list_available_checkpoints() -> list[CompactionCheckpoint]:
    """列出当前 compaction manager 的所有历史检查点（可供回滚），新→旧。"""
    cm = get_compaction_manager()
    return sorted(cm.checkpoints, key=lambda cp: cp.timestamp, reverse=True)


def find_checkpoint(checkpoint_id: str) -> Optional[CompactionCheckpoint]:
    """按精确 ID 或前缀查找检查点。"""
    cm = get_compaction_manager()
    for cp in cm.checkpoints:
        if cp.checkpoint_id == checkpoint_id or cp.checkpoint_id.startswith(checkpoint_id):
            return cp
    return None


# ── 跨会话/跨 sid 检查点目录扫描（断点续跑自动找回用）──────────────────────

_CHECKPOINTS_ROOT = data_path("checkpoints")

# 非完成类 exit_reason（与 task_continuation._COMPLETED_EXIT_REASONS 口径一致）：
# 这类状态下才值得断点续跑；完成类不列入“可续跑断点”。
_NONCOMPLETED_EXIT_REASONS = {
    "round_limit", "idle_round_limit", "quality_check_failed",
    "completion_contract_unmet", "data_reference_missing",
    "missing_deliverable", "agent_declared_blocked", "user_aborted",
    "interrupted", "loop_detected", "no_progress_8_rounds",
    "llm_timeout", "llm_error", "llm_empty_response",
    "middleware_kill_round_limit", "middleware_kill_idle",
    "middleware_kill_data_ref", "middleware_kill_plan",
    "subagent_verification_missing", "verification_failed",
    "plan_not_written", "verification_claim_unbacked",
    "verification_selftest_failed",
}


def _parse_exit_from_label(label: str) -> str:
    """从 checkpoint label 里解析 exit_reason，如 "turn exit=quality_check_failed"。"""
    if not label:
        return ""
    idx = label.find("exit=")
    if idx < 0:
        return ""
    return label[idx + len("exit="):].strip().split()[0]


def _is_noncompleted_exit(reason: str) -> bool:
    r = str(reason or "").strip()
    if not r:
        return True  # 无原因也视为未完成（可续跑）
    if r in _NONCOMPLETED_EXIT_REASONS:
        return True
    # 前缀匹配 middleware_kill_* 等
    for prefix in ("middleware_kill_", "llm_"):
        if r.startswith(prefix):
            return True
    return False


def list_all_checkpoints(sid: Optional[str] = None) -> list[dict[str, Any]]:
    """扫描检查点目录，返回扁平列表（新→旧）。

    每项: {sid, id, label, ts, workdir, exit_reason, is_noncompleted}
    失败静默返回 []，绝不抛。
    sid 给定时只扫描该会话的检查点目录（避免跨会话误恢复）；
    未给定时扫描全部 sid（保留向后兼容，供回滚面板与测试使用）。
    """
    out: list[dict[str, Any]] = []
    try:
        root = _CHECKPOINTS_ROOT
        if not root.is_dir():
            return out
        if sid:
            sid_dirs = [root / sid]
        else:
            sid_dirs = [d for d in root.iterdir() if d.is_dir()]
        for sid_dir in sid_dirs:
            if not sid_dir.is_dir():
                continue
            sid_name = sid if sid else sid_dir.name
            try:
                rows = _ckpt_list_checkpoints(sid_name)
            except Exception:
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                exit_reason = str(row.get("exit_reason") or _parse_exit_from_label(str(row.get("label", ""))))
                out.append({
                    "sid": sid_name,
                    "id": str(row.get("id", "")),
                    "label": str(row.get("label", "")),
                    "ts": str(row.get("ts", "")),
                    "workdir": str(row.get("workdir", "")),
                    "exit_reason": exit_reason,
                    "is_noncompleted": _is_noncompleted_exit(exit_reason),
                })
    except Exception:  # noqa: BLE001 — 目录扫描旁路，绝不阻断
        logger.debug("list_all_checkpoints 扫描失败", exc_info=True)
    out.sort(key=lambda x: x.get("ts", ""), reverse=True)
    return out


def find_latest_failure_checkpoint(sid: Optional[str] = None) -> Optional[dict[str, Any]]:
    """找最新的一次非完成类（失败）检查点，供断点续跑自动恢复。

    sid 给定时只在该会话的检查点中查找，避免跨会话误恢复另一会话的断点
    （即：会话 A 失败后，会话 B 说"继续"不应自动恢复会话 A 的断点）。
    未给定 sid 时扫描全部会话（保留向后兼容，供回滚面板与测试使用）。

    返回 {sid, id, label, ts, workdir, exit_reason, is_noncompleted} 或 None。
    """
    all_cps = list_all_checkpoints(sid=sid)
    for cp in all_cps:
        if cp.get("is_noncompleted"):
            return cp
    return None


def maybe_mount_rollback_confirm(ctx, reason: str) -> bool:
    """若存在可用检查点，在 ctx 上挂 rollback_confirm 载体。

    核心零 UI：只设 ctx.rollback_confirm，不碰 clarification_options
    （由调用方决定是否追加「回滚续做」选项）。

    返回 True 表示已挂载，False 表示无可用检查点。
    """
    cps = list_available_checkpoints()
    if not cps:
        return False
    target = cps[0]  # 列表已按 timestamp 降序，cps[0] 为最新检查点
    files = [s.path for s in target.file_snapshots]
    ctx.rollback_confirm = RollbackConfirmPayload(
        checkpoint_id=target.checkpoint_id,
        checkpoint_summary=target.summary,
        files_to_rollback=files,
        reason=reason,
    )
    return True


def rollback_action_selected(ctx, checkpoint_id: Optional[str] = None) -> dict:
    """执行回滚：将文件恢复到检查点记录的状态。

    回滚依据 core.patches.restore（基于 .orig 改前快照，而非反向 diff，
    避免 diff 格式不规范导致的还原失败）。

    返回 dict:
        {"ok": bool, "rolled_back": [paths], "checkpoint_id": str, "error": str|None}
    """
    cm = get_compaction_manager()
    target = None
    for cp in cm.checkpoints:
        if cp.checkpoint_id == checkpoint_id or (
            checkpoint_id and cp.checkpoint_id.startswith(checkpoint_id)
        ):
            target = cp
            break
    if target is None:
        rc = getattr(ctx, "rollback_confirm", None)
        if rc:
            target = find_checkpoint(rc.checkpoint_id)
    if target is None:
        return {
            "ok": False,
            "rolled_back": [],
            "checkpoint_id": checkpoint_id or "",
            "error": "未找到指定检查点",
        }

    rolled_back: list[str] = []
    errors: list[str] = []
    for snap in target.file_snapshots:
        try:
            patch_path = getattr(snap, "patch_path", None)
            if not patch_path:
                errors.append(f"{snap.path}: 无关联补丁，无法回滚")
                continue
            from pathlib import Path

            patch_file = Path(patch_path)
            if not patch_file.exists():
                errors.append(f"{snap.path}: .patch 文件已不存在")
                continue
            r = _patches_restore(str(patch_file), force=True)
            if r.get("ok"):
                rolled_back.append(snap.path)
                logger.info(f"回滚文件: {snap.path} -> 检查点 {target.checkpoint_id[:12]}")
            else:
                errors.append(
                    f"{snap.path}: {r.get('message', '未知错误')}"
                )
        except Exception as e:  # noqa: BLE001 — 旁路，单个文件失败不阻断其它
            errors.append(f"{snap.path}: {e}")
            logger.warning(f"回滚文件异常: {snap.path}: {e}")

    # 消费 ctx 上的 rollback_confirm（已处理，避免重复回滚）
    if hasattr(ctx, "rollback_confirm"):
        delattr(ctx, "rollback_confirm")

    ok = len(errors) == 0
    return {
        "ok": ok,
        "rolled_back": rolled_back,
        "checkpoint_id": target.checkpoint_id,
        "error": "; ".join(errors) if errors else None,
    }


def _files_for_checkpoint(cp: CompactionCheckpoint) -> list[str]:
    """返回检查点关联的文件路径列表（供弹窗描示用）。"""
    return [s.path for s in (cp.file_snapshots or [])]
