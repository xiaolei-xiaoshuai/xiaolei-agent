"""写文件"撤销备份" (patch history) — 读取 / 回滚侧 (2026-10-19 补全).

## 为什么要有这个模块

写侧 (`core/multi_agent_v2/tools/tool_registry.py::_save_patch`) 从 P3-遗留2 起
就把每次 `write_file` / `edit_file` 的 unified diff 落盘 —— 但**只有写没有读**:
没有列表、没有回滚入口, "撤销备份"名不副实。而且落点写死相对路径, 按**进程 CWD**
解析 → pytest 的 CWD 是仓库根, 每跑一次全量测试就往仓库堆几百个 .patch
(实测累积 509 个, 真实会话只占 5 个)。

本模块补上另一半:

    落点  state_dir()/patches/        (用户态, 不再污染任何项目仓库)
    命名  <YYYYmmdd_HHMMSS_ffffff>_<session>_<path_sha8>.patch
          <YYYYmmdd_HHMMSS_ffffff>_<session>_<path_sha8>.orig

    .patch  人类可读的 unified diff (审计 / 展示用)
    .orig   **改前快照** —— 回滚的唯一依据 (精确还原, 见下)

测试隔离: `patch_dir()` 每次调用都读 `state_dir()`, 后者认 `XIAOLEI_STATE_DIR`
环境变量; `tests/conftest.py::_hermetic_environment` 每测试把它指到临时目录,
于是补丁天然落在 tmp 里, 不需要额外夹具。

## 为什么回滚不用 diff 反向应用

那个 .patch 是 `"\\n".join(diff_lines)` 写的 (`difflib.unified_diff(lineterm="")`),
而内容行自带换行 → 磁盘上 diff 的相邻行之间会**多一个空行**, 不是 `patch(1)` /
`git apply` 能直接吃的规范格式。所以回滚靠同名的 `.orig` 精确快照, 而不是反向打补丁。

## 命令行

    python -m core.patches list [N] [路径片段]       查看最近 N 组改动
    python -m core.patches restore <最新|1|名字前缀> [--force]
"""
from __future__ import annotations

import difflib
import hashlib
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.paths import state_dir

logger = logging.getLogger(__name__)

PATCH_SUFFIX = ".patch"
ORIG_SUFFIX = ".orig"

# 保留最新多少组 (patch + orig 为一组), 更旧的按时间淘汰 —— 防止无限堆积
KEEP_GROUPS = 500

# "回滚"这个动作本身也会落一组补丁 (改前 = 回滚前的当前内容), 让回滚也可回滚
RESTORE_SESSION = "restore"

_NAME_RE = re.compile(
    r"^(?P<ts>\d{8}_\d{6}(?:_\d{6})?)_(?P<session>.+)_(?P<sha>[0-9a-f]{8})$")
# `@@ -0,0 +1,N @@` = 改前是空文件 → 这组补丁记录的是"新建文件"
_CREATE_RE = re.compile(r"^@@ -0,0 ", re.M)


# ── 路径 ────────────────────────────────────────────────────────────

def patch_dir() -> Path:
    """补丁目录 (用户态): `state_dir()/patches`。

    **惰性解析** —— 每次调用读 `state_dir()`。勿改成 import 期固化: 测试靠
    `XIAOLEI_STATE_DIR` 重定向, import 期算出来就会固到真实家目录。
    """
    return state_dir() / "patches"


def path_sha8(path: str) -> str:
    """文件路径的 8 位指纹 (补丁文件名用, 避免路径里的字符进文件名)"""
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:8]


def _orig_of(patch_file: Path) -> Path:
    return Path(str(patch_file)[: -len(PATCH_SUFFIX)] + ORIG_SUFFIX)


def _groups() -> List[Path]:
    """全部 .patch, 按文件名倒序 (时间戳前缀天然字典序 = 时间序)"""
    d = patch_dir()
    if not d.is_dir():
        return []
    return sorted(d.glob(f"*{PATCH_SUFFIX}"), key=lambda p: p.name, reverse=True)


# ── 写侧 (由 tool_registry._save_patch 调) ──────────────────────────

def save_patch(path: str, old_content: str, new_content: str,
               session_id: str = "") -> Optional[Path]:
    """落盘一组补丁: `.patch` (人类可读 diff) + `.orig` (改前快照)。

    无变化 → 返回 None (不写)。任何异常都吞掉 (只记 debug) —— 记录改动是
    写文件主流程的**旁路**, 绝不能因为它失败而让写文件失败。
    """
    try:
        diff_lines = list(difflib.unified_diff(
            old_content.splitlines(keepends=True),
            new_content.splitlines(keepends=True),
            fromfile=path, tofile=path + " (edited)", lineterm="",
        ))
        if not diff_lines:
            return None

        d = patch_dir()
        d.mkdir(parents=True, exist_ok=True)
        # 时间戳带微秒 —— 只到秒的话, 同一秒内对同一文件的两次改动会算出同一个
        # 文件名, 后一次直接把前一次的备份**覆盖掉**(实测: 连改两次只剩 1 组)。
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        stem = f"{ts}_{session_id or 'nosession'}_{path_sha8(path)}"
        patch_file = d / f"{stem}{PATCH_SUFFIX}"
        patch_file.write_text("\n".join(diff_lines), encoding="utf-8")
        _orig_of(patch_file).write_text(old_content, encoding="utf-8")
        prune()
        logger.info(f"Patch saved: {patch_file}")
        return patch_file
    except Exception as e:  # noqa: BLE001 — 旁路, 永不外抛
        logger.debug(f"Patch save failed: {e}")
        return None


def prune(keep: Optional[int] = None) -> int:
    """只留最新 `keep` 组, 更旧的连同 `.orig` 一起删。返回删掉的组数。

    `keep=None` → 用模块级 `KEEP_GROUPS` (运行时读, 便于测试/用户压小保留数)。
    """
    keep = KEEP_GROUPS if keep is None else keep
    removed = 0
    for p in _groups()[keep:]:
        try:
            p.unlink(missing_ok=True)
            _orig_of(p).unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return removed


# ── 读侧 ────────────────────────────────────────────────────────────

def _read_target(patch_file: Path) -> str:
    """从 diff 首行 `--- <绝对路径>` 取被改文件路径"""
    try:
        with patch_file.open("r", encoding="utf-8", errors="replace") as f:
            first = f.readline()
    except OSError:
        return ""
    return first[4:].rstrip("\n") if first.startswith("--- ") else ""


def describe(patch_file: Path) -> Dict[str, Any]:
    """把一个补丁文件解析成给人看的字典"""
    m = _NAME_RE.match(patch_file.stem)
    orig = _orig_of(patch_file)
    adds = dels = 0
    is_create = False
    try:
        text = patch_file.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if line.startswith("+") and not line.startswith("+++"):
                adds += 1
            elif line.startswith("-") and not line.startswith("---"):
                dels += 1
        is_create = bool(_CREATE_RE.search(text))
    except OSError:
        pass

    ts = m.group("ts") if m else ""
    human = ts
    for fmt in ("%Y%m%d_%H%M%S_%f", "%Y%m%d_%H%M%S"):
        try:
            human = datetime.strptime(ts, fmt).strftime("%Y-%m-%d %H:%M:%S")
            break
        except ValueError:
            continue

    return {
        "name": patch_file.name,
        "stem": patch_file.stem,
        "patch": patch_file,
        "orig": orig if orig.exists() else None,
        "target": _read_target(patch_file),
        "session": m.group("session") if m else "?",
        "time": human,
        "adds": adds,
        "dels": dels,
        "is_create": is_create,
        "restorable": orig.exists(),
    }


def list_patches(limit: int = 10, path_filter: str = "") -> List[Dict[str, Any]]:
    """最近 `limit` 组改动 (新→旧); `path_filter` 按目标路径片段过滤"""
    out: List[Dict[str, Any]] = []
    for p in _groups():
        if path_filter and path_filter not in _read_target(p):
            continue
        out.append(describe(p))
        if len(out) >= limit:
            break
    return out


def stats() -> Dict[str, Any]:
    """目录概况 (给 /patches 抬头用)"""
    groups = _groups()
    restorable = sum(1 for p in groups if _orig_of(p).exists())
    return {"dir": str(patch_dir()), "count": len(groups), "restorable": restorable}


def resolve(selector: str) -> Optional[Path]:
    """把用户给的定位串解析成补丁文件。

    支持: 空/`latest`/`最新` → 最新一组; 纯数字 → 列表序号 (1 = 最新);
    文件名/序号前缀; 名字子串。
    """
    sel = (selector or "").strip()
    groups = _groups()
    if not groups:
        return None
    if sel in ("", "latest", "last", "-1", "最新"):
        return groups[0]
    if sel.isdigit():
        i = int(sel)
        return groups[i - 1] if 1 <= i <= len(groups) else None

    d = patch_dir()
    direct = d / (sel if sel.endswith(PATCH_SUFFIX) else sel + PATCH_SUFFIX)
    if direct.is_file():
        return direct
    if sel.endswith(PATCH_SUFFIX):
        direct = d / sel
        if direct.is_file():
            return direct

    hits = [p for p in groups if p.name.startswith(sel)]
    if hits:
        return hits[0]                      # groups 已倒序 → 取最新
    hits = [p for p in groups if sel in p.name]
    return hits[0] if hits else None


# ── 回滚 ────────────────────────────────────────────────────────────

def restore(selector: str, force: bool = False) -> Dict[str, Any]:
    """把目标文件回滚到某组补丁记录的"改前"状态。

    安全阀:
      - 目标文件在该补丁之后又被改过 → 必须 `force=True` 才覆盖;
      - 回滚本身会先落一组新补丁 (改前 = 回滚前的当前内容) → 回滚也可回滚;
      - 记录"新建"的补丁 → 回滚 = 删除该文件。
    """
    patch_file = resolve(selector)
    if patch_file is None:
        return {"ok": False,
                "message": f"没找到匹配的补丁: {selector!r}（用 `list` 看有哪些）"}

    info = describe(patch_file)
    target = info["target"]
    if not target:
        return {"ok": False, "info": info, "message": f"{patch_file.name} 读不到目标路径"}
    if info["orig"] is None:
        return {"ok": False, "info": info,
                "message": f"{patch_file.name} 没有 .orig 快照（补丁格式早于本功能），无法回滚"}

    tp = Path(target)
    if tp.exists() and not force:
        try:
            if tp.stat().st_mtime > patch_file.stat().st_mtime + 1:
                return {"ok": False, "needs_force": True, "info": info,
                        "message": (f"{target} 在这组补丁之后又被改过 —— 回滚会覆盖那些改动。\n"
                                    f"确认请加 --force")}
        except OSError:
            pass

    try:
        old_content = info["orig"].read_text(encoding="utf-8", errors="replace")
        current = tp.read_text(encoding="utf-8", errors="replace") if tp.exists() else None
    except OSError as e:
        return {"ok": False, "info": info, "message": f"读取失败: {e}"}

    # 让"回滚"本身也可回滚
    if current is not None:
        save_patch(target, current, "" if info["is_create"] else old_content,
                   session_id=RESTORE_SESSION)

    try:
        if info["is_create"]:
            if current is None:
                return {"ok": True, "action": "absent", "info": info,
                        "message": f"{target} 已不存在（无需回滚）"}
            tp.unlink()
            return {"ok": True, "action": "deleted", "info": info,
                    "message": f"已回滚: 这组补丁记录的是**新建** → 删除 {target}"}
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(old_content, encoding="utf-8")
    except OSError as e:
        return {"ok": False, "info": info, "message": f"写入失败: {e}"}

    return {"ok": True, "action": "restored", "info": info,
            "message": (f"已回滚 {target} 到 {info['time']} 之前的内容"
                        f"（回滚前的内容已另存为一组新补丁，可再回滚）")}


# ── 命令行入口 ─────────────────────────────────────────────────────

def _format_entry(i: int, e: Dict[str, Any]) -> str:
    mark = "" if e["restorable"] else "  ⚠ 无快照(不可回滚)"
    kind = "新建" if e["is_create"] else "改动"
    return (f"  [{i:>2}] {e['time']}  {kind}  +{e['adds']}/-{e['dels']}"
            f"  {e['target']}  ({e['session']}){mark}")


def _main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "list"

    if cmd in ("list", "ls"):
        rest = argv[1:]
        limit = 10
        flt = ""
        for a in rest:
            if a.isdigit():
                limit = int(a)
            else:
                flt = a
        s = stats()
        print(f"补丁目录: {s['dir']}（{s['count']} 组, 其中 {s['restorable']} 组可回滚）")
        entries = list_patches(limit, flt)
        if not entries:
            print("  （没有匹配的记录）")
        for i, e in enumerate(entries, 1):
            print(_format_entry(i, e))
        print("\n回滚: python -m core.patches restore <序号|latest|名字前缀> [--force]")
        return 0

    if cmd == "restore":
        rest = [a for a in argv[1:] if a != "--force"]
        force = "--force" in argv[1:]
        sel = rest[0] if rest else "latest"
        r = restore(sel, force=force)
        print(("✔ " if r.get("ok") else "✘ ") + str(r.get("message", "")))
        return 0 if r.get("ok") else 1

    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
