"""DAG 状态机的磁盘持久化层（唯一碰磁盘的地方）。

设计红线对齐 state_machine.py:9-11 —— 状态机核心纯逻辑、零磁盘 I/O；
本模块是它唯一的磁盘边界：把 to_dict() 的快照落盘、读回喂 from_dict()。

路径约定（AGENTS.md 硬规则）：
  - 用户态：~/.xiaolei/workflow_runs/<run_id>/dag_sm.json（expanduser）
  - 测试：显式传 base_dir=tmp_path，绝不写生产目录（conftest 写保护会拦截）

崩溃恢复语义：
  - save() 原子写（tmp + os.replace），不让半截 JSON 毒丸化恢复路径；
  - load() 读取失败/损坏 → 返回 None（宁可从头跑，不带着坏快照起步）。
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from .state_machine import DAGStateMachine

logger = logging.getLogger(__name__)

_SNAPSHOT_FILE = "dag_sm.json"


def _default_snapshots_dir() -> Path:
    """默认快照根目录 —— 独立出来供测试 monkeypatch（测试不得写真实生产目录）。"""
    return Path("~/.xiaolei/workflow_runs").expanduser()


def dag_snapshots_dir() -> Path:
    """DAG 状态机快照根目录 —— writer 的单一来源（reader 端搜索见 snapshot_search_dirs）。

    默认 ~/.xiaolei/workflow_runs（与历史 writer 行为一致，跨进程共享）。
    **刻意不读 XIAOLEI_STATE_DIR**：那是测试/CLI 的通用状态沙盒，可能只在
    API 服务进程里被设成临时目录（Electron 启动的服务继承了测试 env），
    而写快照的 CLI 进程用的是真实 ~/.xiaolei —— 两端就分叉，监控页显示
    "暂无 DAG 数据"（2026-11-21 国际象棋现场）。

    测试用专用 XIAOLEI_DAG_SNAPSHOTS_DIR 重定向（conftest 设置），既隔离
    生产目录，又保证读写两端走同一路径。
    """
    override = os.environ.get("XIAOLEI_DAG_SNAPSHOTS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return _default_snapshots_dir()


# 兼容旧引用：仍指向默认根目录（动态路径请用 dag_snapshots_dir()）。
_DEFAULT_BASE = Path("~/.xiaolei/workflow_runs").expanduser()


def _safe_run_dir(run_id: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(run_id))[:120]


def _snapshot_path(run_id: str, base_dir: Optional[Path] = None) -> Path:
    root = Path(base_dir).expanduser() if base_dir is not None else dag_snapshots_dir()
    return root / _safe_run_dir(run_id) / _SNAPSHOT_FILE


def _override_has_data(override_dir: Path) -> bool:
    try:
        if not override_dir.is_dir():
            return False
        for _ in override_dir.glob("*/dag_sm.json"):
            return True
        return False
    except Exception:  # noqa: BLE001
        return False


# 进程级一次性 WARNING 标记（union 回退只告警一次，测试用 _reset_union_warned 复位）
_union_warned = False


def _reset_union_warned() -> None:
    global _union_warned
    _union_warned = False


def snapshot_search_dirs() -> list:
    """reader 端快照搜索目录列表（writer 仍是 dag_snapshots_dir() 单目录，语义不变）。

    动机（2026-12-06 8001 监控 tab 全空现场）：监控服务泄漏了 hermetic 测试 env
    （XIAOLEI_DAG_SNAPSHOTS_DIR 指到空的 /tmp 临时目录）→ reader 只读 override 目录
    → 快照 API 恒 has_data=False，而 CLI 写端落在真实默认目录 → 两端劈叉。
    reader 端做「override 优先、默认目录兜底」的 union 读取消除劈叉。

    语义分派：
      - 无 XIAOLEI_DAG_SNAPSHOTS_DIR → [默认目录]（与历史行为一致）；
      - override 目录 + hermetic 测试环境（XIAOLEI_STATE_DIR 已设 = conftest 沙盒
        标记）→ 仅 [override]，**绝不读生产目录**（既有 hermetic 断言
        「空目录 → has_data=False」不破，零生产数据泄漏）；
      - override 有 */dag_sm.json 数据 → 仅 [override]（正常隔离部署语义不变）；
      - override 无数据（空/不存在）且非测试环境 → [override, 默认目录] union
        （override 优先），进程级一次性 WARNING。
    """
    global _union_warned
    default_dir = _default_snapshots_dir()
    override = os.environ.get("XIAOLEI_DAG_SNAPSHOTS_DIR", "").strip()
    if not override:
        return [default_dir]
    odir = Path(override).expanduser()
    if os.environ.get("XIAOLEI_STATE_DIR", "").strip():
        return [odir]  # hermetic 测试环境：生产目录出局
    if odir == default_dir or _override_has_data(odir):
        return [odir]
    if not _union_warned:
        _union_warned = True
        logger.warning(
            "XIAOLEI_DAG_SNAPSHOTS_DIR=%s 无 dag_sm.json 数据（非测试环境），"
            "reader 端回退 union 读取默认目录 %s；若这是测试/服务 env 泄漏，"
            "请以干净 env 重启该服务", odir, default_dir,
        )
    return [odir, default_dir]


def find_snapshot(run_id: str, base_dir: Optional[Path] = None) -> Optional[Path]:
    """找指定 run 的快照文件路径（存在才返回, 否则 None —— 与「find」语义一致）。

    reader 语义（base_dir=None）：按 snapshot_search_dirs() union 搜索，override
    优先（同 run_id 两侧都有时取 override 那份）。
    显式 base_dir（writer / 崩溃恢复 load）：只查那一个目录（不参与 union），
    但同样存在才返回 —— 找不到即 None。
    """
    if base_dir is not None:
        p = _snapshot_path(run_id, base_dir)
        return p if p.is_file() else None
    for d in snapshot_search_dirs():
        p = d / _safe_run_dir(run_id) / _SNAPSHOT_FILE
        if p.is_file():
            return p
    return None


def save(sm: DAGStateMachine, run_id: str, base_dir: Optional[Path] = None) -> bool:
    """把状态机当前态原子落盘。成功 True，任何失败 False（不抛）。"""
    try:
        p = _snapshot_path(run_id, base_dir)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(sm.to_dict(), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)  # 原子替换：崩溃不会留下半截文件
        return True
    except Exception as e:
        logger.debug(f"dag_sm.save skipped: {e}")
        return False


def load(run_id: str, base_dir: Optional[Path] = None) -> Optional[DAGStateMachine]:
    """从磁盘恢复状态机。文件不存在/损坏/版本不符 → None（安全放弃恢复）。"""
    try:
        p = _snapshot_path(run_id, base_dir)
        if not p.exists():
            return None
        data: Dict[str, Any] = json.loads(p.read_text(encoding="utf-8"))
        if int(data.get("version", 0) or 0) != 1:
            logger.debug("dag_sm.load: unsupported snapshot version")
            return None
        return DAGStateMachine.from_dict(data)
    except Exception as e:
        logger.debug(f"dag_sm.load skipped: {e}")
        return None
