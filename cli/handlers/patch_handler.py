"""Patch handlers — 写文件"撤销备份"的查看 / 回滚命令。

命令:
    /patches [N] [路径片段]   看最近 N 组改动 (默认 10)
    /restore <序号|latest|前缀> [--force]  把文件回滚到某组补丁记录的"改前"状态

设计铁律 (对齐 session_handler):
- 不自造引擎: 逻辑全在 `core.patches` (同一份代码也有 `python -m core.patches`
  命令行入口), 这里只做参数解析 + 渲染。
- 可观测: 结果行带 ◇ / ✔ / ✘ 前缀。

2026-10-19 说明: 这两个命令是"补全设计"的收尾 —— 补丁此前**只写不读**
(没有任何读取入口, `_save_patch` 的产物等于死数据)。
"""
from typing import Optional

from cli.colors import print_info, print_warning, print_success
from cli.command_parser import ParsedCommand


def _joined_args(cmd: "ParsedCommand | str | None") -> str:
    """把参数拼成一条串 —— 兼容两种调用来源:
      - REPL 早拦截 (`cli/repl.py`) 直接传**原始参数字符串**;
      - 将来若升级成一等命令, 走 command_parser 则传 `ParsedCommand`。
    """
    if cmd is None:
        return ""
    if isinstance(cmd, str):
        return cmd.strip()
    parts = [cmd.action or "", cmd.remaining or ""]
    parts += [str(v) for v in (cmd.params or {}).values()]
    return " ".join(p for p in parts if p).strip()


def handle_patches(parsed_cmd: "ParsedCommand | str | None" = None):
    """/patches — 列出最近的写文件"撤销备份"补丁 (可回滚的那种)。"""
    from core import patches

    args = _joined_args(parsed_cmd).split()
    limit, path_filter = 10, ""
    for a in args:
        if a.isdigit():
            limit = int(a)
        else:
            path_filter = a

    try:
        s = patches.stats()
    except Exception as e:  # 不该发生, 但别让命令本身炸掉 REPL
        print_warning(f"补丁目录不可用: {e}")
        return None

    print_info(f"◇ 补丁目录: {s['dir']} ({s['count']} 组, {s['restorable']} 组可回滚)")
    entries = patches.list_patches(limit, path_filter)
    if not entries:
        print_info("  (没有匹配的记录)")
    for i, e in enumerate(entries, 1):
        kind = "新建" if e["is_create"] else "改动"
        warn = "" if e["restorable"] else "  ⚠ 无 .orig 快照, 不可回滚"
        print_info(f"  [{i:>2}] {e['time']}  {kind}  +{e['adds']}/-{e['dels']}"
                   f"  {e['target']}  ({e['session']}){warn}")
    print_info("  回滚: /restore <序号|latest|名字前缀> [--force]")
    return None


def handle_restore(parsed_cmd: "ParsedCommand | str | None" = None):
    """/restore — 把目标文件回滚到某组补丁记录的"改前"状态。"""
    from core import patches

    raw = _joined_args(parsed_cmd)
    force = "--force" in raw
    args = [a for a in raw.split() if not a.startswith("--")]
    selector = args[0] if args else "latest"

    result = patches.restore(selector, force=force)
    if result.get("ok"):
        print_success(f"✔ {result.get('message', '')}")
    else:
        print_warning(f"✘ {result.get('message', '')}")
    return None
