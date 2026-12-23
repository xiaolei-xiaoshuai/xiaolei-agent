"""状态与数据目录 — 路径单一来源 (O3: 家目录归一)

两层目录 (2026-09-20 归一前并存):
  STATE_DIR  (~/.xiaolei)         V2 运行时状态: sessions / goals / roles / session_standard.db
  LEGACY_DIR (~/.小雷版小龙虾)     V1 数据层:   history / vector_db / memory / profiles /
                                     notes / skills / plugins

O3 归一 (方案 A): 数据层迁到 STATE_DIR 下, 统一走 data_path():
  1. `python scripts/migrate_home_dirs.py` 先 --dry-run 再实跑 (移动 + 清单 + 软链兜底)
  2. 未迁移运行时: data_path(name) 新位不存在且旧位存在 → 回退旧位 (行为与迁移前一致)
  3. 迁移完成后: STATE_DIR/.migrated_from_legacy 标记存在 → 一律读新位

env 覆盖 (测试 hermetic):
  XIAOLEI_STATE_DIR        → STATE_DIR
  XIAOLEI_LEGACY_DATA_DIR  → LEGACY_DIR
"""
from __future__ import annotations

import os
from pathlib import Path

MIGRATION_MARKER = ".migrated_from_legacy"
MANIFEST_NAME = ".migration_manifest.json"


def state_dir() -> Path:
    """V2 状态目录 (~/.xiaolei), XIAOLEI_STATE_DIR 可覆盖"""
    return Path(os.environ.get("XIAOLEI_STATE_DIR") or
                os.path.expanduser("~/.xiaolei"))


def legacy_data_dir() -> Path:
    """V1 数据目录 (~/.小雷版小龙虾), XIAOLEI_LEGACY_DATA_DIR 可覆盖"""
    return Path(os.environ.get("XIAOLEI_LEGACY_DATA_DIR") or
                os.path.expanduser("~/.小雷版小龙虾"))


def is_migrated() -> bool:
    """迁移脚本是否已跑过 (标记文件在 STATE_DIR 下)"""
    return (state_dir() / MIGRATION_MARKER).exists()


def data_path(name: str) -> Path:
    """数据子目录的单一解析入口 (history / vector_db / memory / ...)。

    优先级: 已迁移 → STATE_DIR/name; 否则新位存在 → 新位;
    否则旧位存在 → 旧位 (迁移前回退, 行为不变); 都不存在 → 新位 (新建时落新位)。
    调用方自行 makedirs。
    """
    new = state_dir() / name
    if new.exists() or is_migrated():
        return new
    old = legacy_data_dir() / name
    if old.exists():
        return old
    return new


# ── 工作目录健壮性 (2026-11-11) ────────────────────────────────────────
# 现场: 用户在已失效的目录里敲 `xiaolei` (目录被删 / 移动 / 外接盘重新挂载后
# shell 还停在旧 inode), `os.getcwd()` 直接抛 FileNotFoundError:
#   Plugin webserver_mcp 加载失败: FileNotFoundError: [Errno 2] ...
# filesystem MCP 于是静默缺席, 后续所有「相对路径 → 工作区」推导也全歪。
# 这里给一个单一来源的兜底, 启动时把 cwd 修好, 让下游的 os.getcwd() 正常。

def _usable_dir(path: str) -> bool:
    try:
        return bool(path) and os.path.isdir(path)
    except OSError:
        return False


def safe_cwd(fallback: str = "") -> str:
    """返回当前工作目录; cwd 已失效时回退到 fallback (缺省家目录)。

    os.getcwd() 在 cwd 的 inode 已不存在时抛 FileNotFoundError (见上)。
    回退顺序: fallback → 家目录 → "/"。永不抛异常。
    """
    try:
        return os.getcwd()
    except OSError:
        pass
    for cand in (fallback, os.path.expanduser("~")):
        if _usable_dir(cand):
            return os.path.abspath(cand)
    return os.sep


def ensure_usable_cwd(fallback: str = "") -> str:
    """启动守卫: cwd 已失效时切到可用目录 (fallback 优先, 缺省家目录)。

    Returns:
        切换后的目录 (str) — 已发生切换;
        空串 "" — cwd 正常, 未做任何改动。
    """
    try:
        os.getcwd()
        return ""
    except OSError:
        pass
    target = safe_cwd(fallback)
    try:
        os.chdir(target)
    except OSError:
        return ""
    return target
