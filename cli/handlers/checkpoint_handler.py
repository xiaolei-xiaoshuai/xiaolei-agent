"""cli/handlers/checkpoint_handler.py — /checkpoint 命令处理器（shadow git 回滚）。

/checkpoint save [标签]        当前工作树存一版快照（默认 cwd）
/checkpoint list               列出该会话快照（新→旧）
/checkpoint diff <id>          查看该快照之后工作树的变化
/checkpoint restore <id>       回滚已跟踪文件到该快照（需二次 --yes 确认）
/checkpoint status             影子仓库/自动快照开关状态

安全：影子 git 用 GIT_DIR/GIT_WORK_TREE 覆盖，绝不碰用户 .git；restore 不 clean 新文件。
自动快照默认关（XIAOLEI_CHECKPOINTS=1 开），显式 save 不受开关限制。
"""

from __future__ import annotations

import os
import shlex

from cli.colors import print_error, print_info, print_success, print_warning
from core.services import checkpoints

__all__ = ["handle_checkpoint"]

_USAGE = (
    "用法:\n"
    "  /checkpoint save [标签]      存一版当前工作树快照\n"
    "  /checkpoint list             列出快照\n"
    "  /checkpoint diff <id>        查看该快照之后的变化\n"
    "  /checkpoint restore <id>     回滚（需再输一次 /checkpoint restore <id> --yes）\n"
    "  /checkpoint status           影子仓库/自动快照开关状态\n"
)


def _session_id(cli) -> str:
    for attr in ("session_id", "_session_id", "current_session_id"):
        v = getattr(cli, attr, None)
        if isinstance(v, str) and v:
            return v
    return "default_user"


def _short(cid: str) -> str:
    return cid[:12] if cid else "—"


def handle_checkpoint(parsed_cmd, cli) -> None:
    action = (getattr(parsed_cmd, "action", "") or "").strip()
    try:
        tokens = shlex.split(action)
    except ValueError as e:
        print_error(f"参数解析失败: {e}")
        return
    if not tokens:
        print_warning(_USAGE)
        return

    sid = _session_id(cli)
    sub = tokens[0].lower()
    rest = tokens[1:]

    if sub == "save":
        label = " ".join(rest)
        row = checkpoints.snapshot(sid, label=label)
        if row is None:
            print_error("快照失败（git 不可用或工作树异常）；请检查 git 是否在 PATH 中。")
            return
        print_success(f"已存快照 {_short(row['id'])}  label={row['label']}")
    elif sub == "list":
        rows = checkpoints.list_checkpoints(sid)
        if not rows:
            print_info("该会话暂无快照。用 /checkpoint save 存一版。")
            return
        print_info(f"该会话 {len(rows)} 版快照（新→旧）:")
        for r in rows:
            print_info(f"  {_short(r.get('id',''))}  {r.get('ts','')}  {r.get('label','')}")
    elif sub == "diff":
        if not rest:
            print_warning("缺少快照 id：" + _USAGE.splitlines()[3])
            return
        d = checkpoints.diff(sid, rest[0])
        if not d.get("ok"):
            print_error(f"diff 失败: {d.get('note') or '无影子仓库'}")
            return
        print_info(f"快照 {_short(rest[0])} 之后的变化:")
        for ln in d.get("lines", [])[:100]:
            print_info(f"  {ln}")
        if not d.get("lines"):
            print_info("  （无变更）")
    elif sub == "restore":
        if not rest:
            print_warning("缺少快照 id：" + _USAGE.splitlines()[4])
            return
        cid, yes = rest[0], "--yes" in rest[1:]
        if not yes:
            print_warning(
                f"将把当前工作树的**已跟踪文件**恢复到快照 {_short(cid)}（不删除后来新建的文件）。\n"
                f"确认请再输一次: /checkpoint restore {cid} --yes"
            )
            return
        if checkpoints.restore(sid, cid):
            print_success(f"已恢复到快照 {_short(cid)}")
        else:
            print_error("回滚失败（快照不存在 / git 不可用）")
    elif sub == "status":
        on = os.environ.get("XIAOLEI_CHECKPOINTS", "").strip().lower() in {"1", "on", "true", "yes"}
        print_info(f"自动快照: {'开' if on else '关（XIAOLEI_CHECKPOINTS=1 开）'}")
        print_info(f"影子仓库: {checkpoints._repo(sid)}")
    else:
        print_warning(_USAGE)
