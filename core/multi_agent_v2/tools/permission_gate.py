"""危险操作权限闸 — T2 接线 / T3 三级敏感度 / T4 预览 的单一挂点。

架构红线: core 零 UI。本模块只调 core/services/permission_service 的三态询问,
弹窗仍由 CLI 层注入的回调渲染。挂点在 ToolInterceptionMiddleware, 位于 shell_guard
扫描**之后** —— 叠加而不改动 shell_guard 的安全边界 (AGENTS.md 硬约束)。

三级敏感度对齐 OpenCode internal/llm/tools/bash.go 的 safeReadOnlyCommands /
bannedCommands 分层, 但修掉它的两个坑:
  - OpenCode 无超时死等 → 我们走 ask_permission 的 PERM_TIMEOUT + 默认拒绝
  - OpenCode banned 是"问都不问直接报错" 但我们文案明确标"已禁止"
"""

import asyncio
import difflib
import inspect
import logging
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ── 人类等待记账 (2026-10-24 真机) ──────────────────────────────────────
# 权限弹窗是阻塞式 UI, 用户思考期间事件循环停摆, asyncio 定时器发不出来。等用户
# 终于点"允许"后, 早已过期的工具超时定时器会立刻补刀 → 命令一次都没跑却被判
# "执行超时"。这里把"等人类"的秒数单调累加, 由 tool_executor 从超时预算里剔除。
# (工具超时只量机器时间; 人类授权是外部等待, 不是工具在跑。)
#
# 2026-10-24 二轮修复 (自查发现的真缺陷): 旧实现是**进程全局单值** →
#   ① 跨任务串扰: B 任务关弹窗, 会让 A 任务正在跑的工具计时复位 (给卡死的工具续命);
#   ② 无绝对上限: 每次"人类等待增长"都把预算 `remaining = timeout` 重设, 机器时间
#      可以无限续。现按 **会话** 分桶, 且预算按"机器时间单调扣减"算 —— 人类等待只是
#      不扣预算, 不会把已经花掉的机器时间还回来, 所以机器时间天然有上限 (= 一次 timeout)。
_HUMAN_WAIT_BY_SCOPE: Dict[str, float] = {}
_HUMAN_WAIT_SCOPES_MAX = 256  # 防长跑泄漏: 超限淘汰最旧作用域


def human_wait_scope(arguments=None, ctx=None) -> str:
    """人类等待记账的作用域 = 会话 id (无会话时退回 `_global`)。

    闸侧与执行器侧必须用**同一个** helper 计算, 否则剔除不到一起。
    """
    _arg_sid = ""
    if isinstance(arguments, dict):
        _arg_sid = str(arguments.get("_session_id") or "")
    _ctx_sid = str(
        getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or ""
    )
    return _arg_sid or _ctx_sid or "_global"


def human_wait_total(scope: str = "_global") -> float:
    """单调递增的"等人类点权限弹窗"累计秒数 (按会话分桶)。"""
    return float(_HUMAN_WAIT_BY_SCOPE.get(scope or "_global", 0.0))


def _note_human_wait(seconds: float, scope: str = "_global") -> None:
    key = scope or "_global"
    try:
        if seconds > 0:
            _HUMAN_WAIT_BY_SCOPE[key] = (
                _HUMAN_WAIT_BY_SCOPE.get(key, 0.0) + float(seconds)
            )
            if len(_HUMAN_WAIT_BY_SCOPE) > _HUMAN_WAIT_SCOPES_MAX:
                for _old in list(_HUMAN_WAIT_BY_SCOPE)[: len(_HUMAN_WAIT_BY_SCOPE) // 2]:
                    _HUMAN_WAIT_BY_SCOPE.pop(_old, None)
    except (TypeError, ValueError):
        pass


# 2026-11-11 现场 (session 55a72461): ③④ 面板化后 TUI 权限弹窗是**异步**询问
# (cli/popups.confirm_permission → pick_async): 用户读面板期间事件循环活着,
# 工具超时定时器照样走表 → 第一条 `rm -rf` 在用户还在读危险地板面板时等满
# 30.0s 被判"执行超时", 命令没跑、授权丢失。阻塞弹窗时代事件循环停摆天然
# 免疫; 异步时代必须**live 在途标记**: 询问开跑即冻结工具 deadline, 询问
# 结束后由上方 `_note_human_wait` 的记账被 executor 的既有吸收分支吃掉。
# 计数器而非布尔: 同会话两个工具调用挨着/嵌套询问 (全局锁串行, 但开跑期
# 可能叠加), 减到零才清。
_HUMAN_ASK_INFLIGHT: Dict[str, int] = {}


def human_ask_begin(scope: str = "_global") -> None:
    """权限询问 (排队 + 弹窗 + 用户思考) 开跑时登记。必须在进锁/await 之前调。"""
    key = scope or "_global"
    try:
        _HUMAN_ASK_INFLIGHT[key] = _HUMAN_ASK_INFLIGHT.get(key, 0) + 1
        if len(_HUMAN_ASK_INFLIGHT) > _HUMAN_WAIT_SCOPES_MAX:
            for _old in list(_HUMAN_ASK_INFLIGHT)[: len(_HUMAN_ASK_INFLIGHT) // 2]:
                _HUMAN_ASK_INFLIGHT.pop(_old, None)
    except (TypeError, ValueError):
        pass


def human_ask_end(scope: str = "_global") -> None:
    """询问结束时注销 (与 `human_ask_begin` 严格配对, 走 try/finally 括弧,
    早退/异常路径一样要清, 不许给同会话后续工具调用残留冻结)。"""
    key = scope or "_global"
    n = _HUMAN_ASK_INFLIGHT.get(key, 0)
    if n <= 1:
        _HUMAN_ASK_INFLIGHT.pop(key, None)
    else:
        _HUMAN_ASK_INFLIGHT[key] = n - 1


def human_ask_inflight(scope: str = "_global") -> bool:
    """该会话当前是否有权限询问在途 (供 tool_executor 冻结工具超时预算)。"""
    return _HUMAN_ASK_INFLIGHT.get(scope or "_global", 0) > 0


# 只接危险工具; 只读工具 (read_file/grep/glob/search_files/web_search/...) 永不接
GATED_TOOLS = frozenset({
    "execute_shell", "execute_command", "execute_script",
    "write_file", "edit_file", "fetch_url",
})

_SHELL_TOOLS = frozenset({"execute_shell", "execute_command", "execute_script"})

# 硬拒黑名单: 问都不问直接拒绝 (信息外泄 / 破坏性系统操作)
# 2026-11-09 守卫分级 (plan 包②): 提权类 (sudo/su/doas) 与破坏性系统操作
# (chmod/chown/...) 从 BANNED 拆出 —— 外泄类保持硬拒, 提权类降为"可询问 + 密码通道",
# 破坏性系统操作降为"二次确认"。拆出的集合见下方 PRIV_COMMANDS / ASK_COMMANDS。
BANNED_COMMANDS = frozenset({
    "wget", "nc", "ncat", "netcat", "telnet", "ssh", "scp", "sftp",
    "rsync", "mkfs", "dd", "shutdown", "reboot", "halt", "poweroff",
    "iptables", "diskutil",
})

# 提权类: 降问 (不再硬拒)。命中后走 ask 通道, 弹窗多一路"输密码继续"
# (token allow_with_password → 密码瞬存 → 执行层 sudo -S 喂密码)。
PRIV_COMMANDS = frozenset({"sudo", "su", "doas"})

# 破坏性系统操作: 降问 (ask 级, 需二次确认)。UI 侧由弹窗渲染红色警告文案,
# CORE 只透传 text 提醒; 这些命令进 classify_shell_command 的 ASK 集。
ASK_COMMANDS = frozenset({
    "chmod", "chown", "chgrp", "killall", "pkill", "launchctl",
    "systemctl", "service", "crontab", "at",
})

# 只读白名单: 自动放行不问 (第一段命令名)
SAFE_COMMANDS = frozenset({
    "ls", "pwd", "cd", "cat", "head", "tail", "wc", "which", "whereis", "type",
    "echo", "printf", "date", "uname", "hostname", "whoami", "id", "env",
    "printenv", "stat", "file", "du", "df", "ps", "grep", "egrep", "fgrep",
    "rg", "ag", "find", "fd", "tree", "md5", "md5sum", "shasum", "sha256sum",
    "basename", "dirname", "realpath", "readlink", "sleep", "true", "false",
    "test", "diff", "cmp", "sort", "uniq", "cut", "tr", "man", "history",
    "uptime", "free", "vmstat", "iostat", "lsof", "netstat", "ifconfig",
    "dig", "nslookup", "who", "w", "last", "groups", "sw_vers",
    "system_profiler", "screencapture", "open", "pbpaste", "pbcopy",
})

SAFE_VCS_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "branch", "blame", "shortlog",
    "rev-parse", "remote", "describe", "tag", "stash", "ls-files", "fetch",
})

_FIND_DESTRUCTIVE = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir"})

_SEGMENT_SPLIT = re.compile(r"(?:&&|\|\||;|\|)")
_ENV_ASSIGN = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)+")
_WRAPPERS = frozenset({"command", "exec", "nohup", "time", "env", "xargs", "builtin"})

_PERMISSION_TYPE_FOR_TOOL = {}


def _perm_type(tool_name: str):
    from core.services.permission_service import PermissionType
    if tool_name in _SHELL_TOOLS:
        return PermissionType.CODE_EXECUTION
    if tool_name in ("write_file", "edit_file"):
        return PermissionType.WRITE_FILE
    if tool_name == "fetch_url":
        return PermissionType.WEB_REQUEST
    return PermissionType.DANGEROUS_OPERATION


@dataclass
class GateOutcome:
    allowed: bool
    tier: str = "ask"            # "safe" | "banned" | "priv" | "ask"
    asked: bool = False
    banned: bool = False
    canceled: bool = False       # T6: 同批前序调用被拒 → 本调用取消
    canceled_tools: List[str] = field(default_factory=list)  # T6 list-back: 被牵连取消的调用清单
    reason: str = ""
    message: str = ""
    preview: Optional[Dict[str, Any]] = None
    target: Optional[str] = None

    @property
    def denied_by_user(self) -> bool:
        return (not self.allowed) and (not self.banned) and (not self.canceled)


def _split_simple_commands(command: str):
    return [p.strip() for p in _SEGMENT_SPLIT.split(command or "")]


def _strip_wrappers(tokens):
    while tokens and (tokens[0] in _WRAPPERS or _ENV_ASSIGN.match(tokens[0] + " ")):
        tokens = tokens[1:]
    return tokens


def classify_shell_command(command: str) -> str:
    """四级敏感度分类: "banned" > "priv" > "safe" > "ask"。

    黑名单优先级最高 (外泄类问都不问); 提权类 (sudo/su/doas) 次之 ——
    命中提权即报 priv (走询问 + 密码通道), 但不压过 banned。
    """
    segments = _split_simple_commands(command)
    if not any(segments):
        return "ask"
    saw_banned = False
    saw_priv = False
    for seg in segments:
        if not seg:
            continue
        tokens = _strip_wrappers(seg.split())
        if not tokens:
            continue
        head = tokens[0]
        # 先探明本段首命令是否命中黑名单 (黑名单优先级最高, 即使带重定向也要报 banned)
        if head in BANNED_COMMANDS:
            saw_banned = True
        # 重定向/命令替换 = 写副作用或二次执行, 一律不给"只读白名单"豁免
        if re.search(r"(^|[^0-9])>{1,2}|`|\$\(", seg):
            if saw_banned:
                return "banned"
            return "priv" if saw_priv else "ask"
        if head in BANNED_COMMANDS:
            continue
        # 提权类: 记住, 继续扫其余段 (banned 段仍优先)
        if head in PRIV_COMMANDS:
            saw_priv = True
            continue
        if head == "find" and any(t in _FIND_DESTRUCTIVE for t in tokens):
            # find -delete 是写副作用; 本段不引入新信息 → 沿用前序段的最高级
            if saw_banned:
                return "banned"
            return "priv" if saw_priv else "ask"
        if head in SAFE_COMMANDS:
            continue
        if head in ("git", "hg", "svn") and len(tokens) > 1 and tokens[1] in SAFE_VCS_SUBCOMMANDS:
            continue
        # 未知命令 → ask; 但提权段已命中则升为 priv
        return "banned" if saw_banned else ("priv" if saw_priv else "ask")
    if saw_banned:
        return "banned"
    if saw_priv:
        return "priv"
    return "safe"


def strip_banned_segments(command: str):
    """段级旁路 (2026-12-10): 把 `;` 分隔复合命令里的 banned 段剥离, 保留只读段。

    返回 (rewritten_command, stripped_segment_heads) — 被剥离段的首命令名清单;
    无可剥离段 (全 safe 或含条件链) → (command, []) 原样返回。

    语义:
      - 按 `;` 切顶层段 (不拆 `&&`/`||` 条件链内部)。每个 `;`-段独立
        classify_shell_command: 该段 verdict == "banned" → 剥离; 否则保留。
        条件链 (lsof && wget) 作为一个 `;`-段整体 classify (含 wget → banned → 整段剥离),
        不拆链内子命令, 因为 `&&` 语义耦合 (wget 只在 lsof 成功时跑)。
      - 剥离后若**全部段都被剥** (原命令无 safe 段) → 返回空串, 调用方照旧硬拒。
      - 没有 banned 段 → 原样返回。

    设计意图 (1a210f28 VTR 任务根因): agent 写 `lsof; wget; wget` 想一次校验完,
    旧实现段级连坐整条 banned, lsof (SAFE) 被拖死。段级旁路让只读段单独放行,
    banned 段告知 LLM 用 fetch_url 替代。对齐"信号是事实而非一刀切"。
    """
    # 没有 ; 分隔 → 单命令 (可能含 && 链), 不拆
    if ";" not in command:
        return command, []
    # 按 ; 切顶层段 (注意: 不在段内再拆 &&/|| — 整段交给 classify_shell_command)
    segments = [s.strip() for s in command.split(";")]
    kept: List[str] = []
    stripped: List[str] = []
    for seg in segments:
        if not seg:
            continue
        # 该 ; 段独立 classify (复用现有 classify_shell_command, 含 &&/|| 链语义)
        if classify_shell_command(seg) == "banned":
            # 记录段头命令名 (剥 wrapper/env-assign 后首个 token)
            head = _strip_wrappers(seg.split())
            stripped.append(head[0] if head else seg[:20])
        else:
            kept.append(seg)
    if not stripped:
        return command, []
    if not kept:
        return "", stripped
    return "; ".join(kept), stripped


# ── 危险地板标记 (2026-11-10 确认档位): 确认档位 T1/T2 可免非危险确认,
# 但"危险地板"任何档位都不绕过 —— gate 在问前算好, 随载荷
# dangerous_hint=True 打给 CLI 层, 回调看到 _dangerous 即拒绝自动放行。
# 与档位状态 (cli.confirm_tier) 分开: 这里只回答"这次操作危不危险"。

# 破坏性命令首词 (段级): 命中任意段头即危险。刻意比 BANNED 宽 —— banned
# 只挡外泄/系统级, 这里的 rm/mv/kill 等是"可恢复性存疑"的日常破坏面。
DESTRUCTIVE_COMMANDS = frozenset({
    "rm", "rmdir", "mv", "dd", "mkfs", "mount", "umount",
    "chmod", "chown", "chgrp",
    "kill", "killall", "pkill",
    "launchctl", "systemctl", "service",
    "crontab", "at",
    "shutdown", "reboot", "halt", "poweroff",
    # curl = 外联出口, 段级命中即危险地板 (无人在时按 unaskable deny)。
    # 从 BANNED 降为 ask+dangerous: 有用户在场可弹窗确认, 无人值守仍拒。
    "curl",
})

# 敏感写入路径前缀: 命中即危险 (写 ~ 下普通目录不算)。前缀匹配带 "/" 边界,
# "/etcx" 这种同名更长路径不误伤。
SENSITIVE_WRITE_PATHS = (
    "~/.ssh", "~/.gnupg", "~/.aws",
    "/etc", "/usr", "/bin", "/sbin", "/System", "/Library",
)


def is_destructive_command(command: str) -> bool:
    """shell 命令是否触危险地板 (段头 ∈ DESTRUCTIVE_COMMANDS / find 破坏性
    flag / 重定向 / 命令替换)。与 classify_shell_command 的重定向判据
    (L189 同款正则) 保持一致 —— 重定向能写任何路径, 一律算危险。"""
    for seg in _split_simple_commands(command):
        if not seg:
            continue
        tokens = _strip_wrappers(seg.split())
        if not tokens:
            continue
        if tokens[0] in DESTRUCTIVE_COMMANDS:
            return True
        if tokens[0] == "find" and any(t in _FIND_DESTRUCTIVE for t in tokens):
            return True
        if re.search(r"(^|[^0-9])>{1,2}|`|\$\(", seg):
            return True
    return False


def is_sensitive_write_path(path: str) -> bool:
    """write_file/edit_file 的目标路径是否落敏感区 (危险地板)。"""
    if not path:
        return False
    expanded = os.path.expanduser(str(path).strip())
    for pref in SENSITIVE_WRITE_PATHS:
        p = os.path.expanduser(pref)
        if expanded == p or expanded.startswith(p + os.sep):
            return True
    return False


def dangerous_hint_for(tool_name: str, arguments: Dict[str, Any]) -> bool:
    """闸内单一来源: 这次操作的危险地板判定 (非 shell 工具 = 写敏感路径)。

    shell 工具: 破坏性命令 或 mode=local (出墙, 无沙盒隔离)。
    write_file/edit_file: 目标落敏感路径。其余: False。
    """
    if tool_name in _SHELL_TOOLS:
        cmd = str(arguments.get("command", "") or "")
        if is_destructive_command(cmd):
            return True
        return str(arguments.get("mode", "sandbox") or "sandbox").lower() == "local"
    if tool_name in ("write_file", "edit_file"):
        return is_sensitive_write_path(str(arguments.get("path") or ""))
    return False


def build_preview(tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """T4 知情同意预览 — 在副作用发生**之前**生成, 只读文件算不得副作用。"""
    if tool_name in _SHELL_TOOLS:
        return {"kind": "command", "text": str(arguments.get("command", "") or "")}
    if tool_name == "fetch_url":
        return {"kind": "url", "text": str(arguments.get("url", "") or "")}
    if tool_name in ("write_file", "edit_file"):
        path = str(arguments.get("path", "") or "")
        new_text = _new_content_for(tool_name, arguments)
        old_text = _read_existing(path)
        diff = "\n".join(difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=path or "<new>",
            tofile=path or "<new>",
            lineterm="",
        ))
        if not diff:
            diff = f"(无内容变化) path={path}"
        return {"kind": "diff", "text": diff}
    return {"kind": "text", "text": ""}


def _read_existing(path: str) -> str:
    try:
        p = os.path.expanduser(path)
        if p and os.path.isfile(p):
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
    except Exception:
        pass
    return ""


def _new_content_for(tool_name: str, arguments: Dict[str, Any]) -> str:
    if tool_name == "write_file":
        return str(arguments.get("content") or arguments.get("code")
                   or arguments.get("text") or arguments.get("html")
                   or arguments.get("data") or arguments.get("file_content") or "")
    old = str(arguments.get("old_string") or "")
    new = str(arguments.get("new_string") or "")
    base = _read_existing(str(arguments.get("path", "") or ""))
    if not old:
        return base
    if arguments.get("replace_all"):
        return base.replace(old, new)
    return base.replace(old, new, 1)


def _build_reason(tool_name: str, arguments: Dict[str, Any], preview) -> str:
    if tool_name in _SHELL_TOOLS:
        return f"执行 shell 命令: {str(arguments.get('command',''))[:300]}"
    if tool_name == "fetch_url":
        return f"访问 URL: {arguments.get('url','')}"
    return f"{tool_name}: {arguments.get('path','')}"


_ASK_LOCK = asyncio.Lock()
_BATCH_DENY_FLAG = "_perm_batch_denied"
_CANCELED_TOOLS_FLAG = "_perm_canceled_tools"

# ── hold 策略防死锁: 弹窗排队上限 (2026-11-09 Commit 4) ────────────────────
# action=hold 下每次询问会一直等人 (每个 PERM_TIMEOUT 周期只记"人类等待"、不判死)。
# 全局单锁保证同一时刻只弹一个框, 其它调用排在这把锁上 —— 排队数不设上限时,
# 用户一旦离开, 进程会被一串"永远等不到"的询问焊死。这里给排队数一个硬顶:
# 排队数 (不含自己) 达到上限就退回 deny, 与 deny 策略行为一致 (零副作用拒绝)。
_ASK_PENDING = 0


def _hold_queue_max() -> int:
    """XIAOLEI_PERM_HOLD_QUEUE_MAX (默认 3; <=0 等于禁用 hold 排队)。"""
    try:
        return max(0, int(os.environ.get("XIAOLEI_PERM_HOLD_QUEUE_MAX", "3")))
    except (TypeError, ValueError):
        return 3


def _perm_timeout_action() -> str:
    """读 clarification_service 的生效策略 ("hold"|"deny"); 取不到按 deny。"""
    try:
        from core.services.clarification_service import (
            effective_permission_timeout_action,
        )
        return effective_permission_timeout_action()
    except Exception:  # noqa: BLE001
        return "deny"


# ── 非交互权限等待快速回退 (2026-11-21, /run 现场 integrator/qa 各白等 60s) ──
# 根因: /run 无人在场, 但 CLI 仍注册了权限回调 (伪 TTY / 阻塞弹窗), 回调迟迟不返回,
# clarification_service 的 wait_for(PERM_TIMEOUT=60s) 到点把这次询问判成 "deny" →
# request_permission 按 "用户拒绝" 处理 → 节点失败。白等 60s + 节点失败, 双输。
#
# 修法 (安全语义零改动): 给权限回调套一层**短超时**包装。到点包装返回 None (而非
# "deny"), 由调用方既有的 unaskable_policy 统一裁决 ——
#   · 够到宿主且危险 (local 出墙 / 敏感路径写 / 提权) → "deny" (危险命令照拦, 不执行)
#   · 沙盒内 / 非危险操作               → "allow" (跳过权限动作并继续, 不误杀节点)
# 这是把"问不到人"从"等满 60s 才认定"提前到"短超时即认定", 走的仍是同一条
# unaskable 回退分支, 绝不放宽实际安全边界 (见下方 _bounded_permission_wait)。
#
# 受控开关 XIAOLEI_PERM_FAST_WAIT (秒, 默认 10.0):
#   · "0" / 负数 / 非法 / 未配置可显式置 "0" → None = 回滚到旧行为 (等满 60s 再拒)
#   · 正数 → 每次询问最多等这么多秒, 到点走 unaskable 回退
_PERM_FAST_WAIT_ENV = "XIAOLEI_PERM_FAST_WAIT"
_PERM_FAST_WAIT_DEFAULT = 10.0


def _perm_fast_wait() -> Optional[float]:
    """非交互权限询问的等待上限 (秒)。None = 关闭 (回滚到默认 60s 行为)。"""
    raw = os.environ.get(_PERM_FAST_WAIT_ENV)
    if raw is None:
        return _PERM_FAST_WAIT_DEFAULT
    try:
        val = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return val


@contextmanager
def _bounded_permission_wait():
    """在全局单锁内临时给**权限回调**套短超时包装, 退出时严格还原。

    回调注册在 clarification_service (非 permission_service) —— 必须包对对象,
    否则 ask_permission 仍跑原挂死回调, 快速回退完全失效。

    - 无回调 (真无人值守) → 不改: ask_permission 本就立刻回 None, 无需包装。
    - 包装超时返回 None (不是 "deny") → 触发调用方既有 unaskable_policy 裁决,
      安全边界 (危险宿主操作拒绝 / 沙盒操作放行) 与原 60s 超时路径完全一致。
    - 包装抛异常 → 与回调异常同语义, 上层 catch 视为无法询问。
    - 超时用 asyncio.wait_for 取消挂在弹窗上的原协程, 不留悬空 awaitable。
    """
    from core.services.clarification_service import get_clarification_service

    fast = _perm_fast_wait()
    if fast is None:
        yield
        return
    cs = get_clarification_service()
    original_cb = getattr(cs, "_permission_ask_callback", None)
    if original_cb is None:
        yield
        return

    async def _bounded_cb(question, _orig=original_cb, _fast=fast):
        try:
            result = _orig(question)
            if inspect.isawaitable(result):
                result = await asyncio.wait_for(result, timeout=_fast)
            return result
        except asyncio.TimeoutError:
            logger.warning(
                "权限确认等待超时 (%.1fs, 非交互/无人应答) → 回退既有 unaskable 策略 "
                "(危险宿主操作拒绝, 沙盒操作继续)",
                _fast,
            )
            return None

    try:
        cs._permission_ask_callback = _bounded_cb
        yield
    finally:
        cs._permission_ask_callback = original_cb


# ── 提权降问密码瞬存 (2026-11-09 plan 包②) ─────────────────────────────
# 用户在权限弹窗选「授权 + 输入密码」后, CLI 层把密码注册进本瞬存 (key=调用
# 指纹), 执行层 _handle_execute_shell 查 token → 命中则改写 sudo -S + stdin
# 喂密码, 用完即删 (consume-once)。红线: 原文密码**只**存在于本瞬存 +
# 沙盒临时文件 (chmod 600, 用完 unlink), 不进账本/SQLite/LLM context。
_PRIV_TOKENS: Dict[str, str] = {}


def priv_call_key(tool_name: str, arguments: Dict[str, Any]) -> str:
    """瞬存 key: 调用指纹 (工具名 + command/mode), 密码只对这一次调用有效。"""
    command = str(arguments.get("command") or "")[:200]
    mode = str(arguments.get("mode") or "")
    return f"{tool_name}|{mode}|{command}"


def mark_priv_token(call_key: str, password: str) -> None:
    """注册密码瞬存 (CLI 层在弹窗拿到密码后调用)。空密码拒绝注册。"""
    if not call_key or not password:
        return
    _PRIV_TOKENS[call_key] = password
    if len(_PRIV_TOKENS) > 128:  # 防长跑泄漏: 淘汰最旧一半
        for _old in list(_PRIV_TOKENS)[: len(_PRIV_TOKENS) // 2]:
            _PRIV_TOKENS.pop(_old, None)


def get_priv_token(call_key: str) -> Optional[str]:
    """查 + 消费 (consume-once): 命中返回密码并从瞬存删除; 未命中返回 None。"""
    return _PRIV_TOKENS.pop(call_key, None)


def reset_batch_flag(ctx) -> None:
    if ctx is not None:
        try:
            setattr(ctx, _BATCH_DENY_FLAG, False)
            setattr(ctx, _CANCELED_TOOLS_FLAG, [])
        except Exception:
            pass


def _batch_denied(ctx) -> bool:
    return bool(ctx is not None and getattr(ctx, _BATCH_DENY_FLAG, False))


def _canceled_tools(ctx) -> list:
    """T6 list-back: 本批被牵连取消的调用清单 (ctx 属性, 随批 reset 清空)。"""
    val = getattr(ctx, _CANCELED_TOOLS_FLAG, None) if ctx is not None else None
    return list(val) if isinstance(val, list) else []


def _append_canceled_tool(ctx, tool_name: str) -> list:
    """把被牵连的调用追加进取消清单, 返回含本调用在内的全量清单。"""
    if ctx is None:
        return []
    try:
        cancels = getattr(ctx, _CANCELED_TOOLS_FLAG, None)
        if not isinstance(cancels, list):
            cancels = []
        if tool_name not in cancels:
            cancels.append(tool_name)
        setattr(ctx, _CANCELED_TOOLS_FLAG, cancels)
    except Exception:
        pass
    return _canceled_tools(ctx)


def _canceled_message(tool_name: str, cancels: list) -> str:
    """取消文案: 无清单退回原文案; 有清单点名全部被牵连的调用 (T6 list-back)。"""
    base = ("已取消: 用户拒绝了本回合的前序操作, 该调用未执行。"
            "不要重试同样的操作; 如需继续, 请先确认新的方案。")
    if not cancels:
        return base
    named = [n for n in cancels if n and n != tool_name] or list(cancels)
    return ("已取消: 用户拒绝了本回合的前序操作, 该调用及同批其它调用均未执行 (零副作用)。\n"
            f"被牵连取消的调用: {', '.join(named)}。"
            "不要重试上述操作; 如需继续, 请先确认新的方案。")


def mark_batch_denied(ctx) -> None:
    if ctx is not None:
        try:
            setattr(ctx, _BATCH_DENY_FLAG, True)
        except Exception:
            pass
    # T6 list-back: 取消清单随拒绝一起初始化
    if ctx is not None:
        try:
            if not getattr(ctx, _CANCELED_TOOLS_FLAG, None):
                setattr(ctx, _CANCELED_TOOLS_FLAG, [])
        except Exception:
            pass


async def check_tool_permission(tool_name: str, arguments: Dict[str, Any],
                                ctx=None) -> GateOutcome:
    if tool_name not in GATED_TOOLS:
        return GateOutcome(allowed=True, tier="safe")

    preview = build_preview(tool_name, arguments)
    target = str(arguments.get("path") or arguments.get("url")
                 or arguments.get("command") or "") or None

    # 提权降问 (2026-11-09): tier 默认 "ask" — 非 shell 工具不走分类,
    # 末尾的 tier 分支判断必须安全。
    tier = "ask"
    if tool_name in _SHELL_TOOLS:
        tier = classify_shell_command(str(arguments.get("command", "") or ""))
        if tier == "banned":
            cmd = str(arguments.get("command", ""))
            # 段级旁路 (2026-12-10): `;` 分隔复合命令若混合 safe+banned 段,
            # 剥离 banned 段, 放行只读段, 结果里告知 LLM 哪些段被剥离 + 用
            # fetch_url 替代。纯 banned (无 safe 段) / 条件链 (&&/||) 照旧硬拒。
            _rewritten, _stripped_heads = strip_banned_segments(cmd)
            if _rewritten and _stripped_heads:
                # 剥离发生了 + 有保留段 → 改写 arguments["command"] 放行只读段
                _stripped_note = "、".join(f"`{_h}` (改用 fetch_url/web_search)" for _h in _stripped_heads)
                arguments["command"] = _rewritten
                target = _rewritten
                preview = build_preview(tool_name, arguments)
                return GateOutcome(
                    allowed=True, tier="safe",
                    preview=preview, target=target,
                    reason="段级旁路: 剥离 banned 段后放行只读段",
                    message=(
                        f"⚠️ 段级旁路: 以下段因在禁止清单内被剥离 (信息外泄风险): "
                        f"{_stripped_note}\n"
                        f"已放行只读段: {_rewritten[:120]}\n"
                        f"被剥离段请改用 fetch_url (HTTP) 或 web_search 工具。"
                    ),
                )
            return GateOutcome(
                allowed=False, tier="banned", banned=True,
                reason="该命令在禁止清单内 (信息外泄/提权风险)",
                message=f"已禁止执行: {cmd[:300]}\n\n该命令在权限禁止清单内 (外泄/提权风险), "
                        f"不会询问也不会执行。请改用只读命令或 fetch_url/web_search 工具。",
                preview=preview, target=target,
            )
        if tier == "safe":
            return GateOutcome(allowed=True, tier="safe", preview=preview, target=target)

        # 提权类 (2026-11-09 plan 包②): 不再硬拒, 降为询问 — 弹窗多一路
        # "授权 + 输入密码" (token allow_with_password → CLI 层注册密码瞬存 key
        # → 执行层 sudo -S 喂密码)。无人值守 (没人能应答) 时问不了 → 拒绝并
        # 指路"请人工执行", 不许静默提权。
        # 2026-11-12: 判据从「有回调」换成 can_ask_human() —— 单命令模式下 CLI
        # 也注册了回调, 但它内部非 TTY 立刻 return None; 旧判据会把"问不到人"
        # 当成"用户拒绝"。can_ask_human 只对**自报 requires_tty 的回调**要求 TTY。
        if tier == "priv":
            from core.services.clarification_service import get_clarification_service
            if not get_clarification_service().can_ask_human():
                _cmd_priv = str(arguments.get("command", ""))[:150]
                return GateOutcome(
                    allowed=False, tier="priv",
                    reason="提权命令无法交互确认 (无人值守)",
                    message=(
                        "❌ 提权命令未执行: 当前为无人值守运行, 无法弹出确认"
                        "(含密码输入)。\n"
                        f"命令: {_cmd_priv}\n"
                        "替代路径：请在用户在场的环境重试, 由用户确认并输入密码; "
                        "或改为不依赖提权的命令 (普通用户权限即可完成的等价操作)。"
                    ),
                    preview=preview, target=target,
                )
            # 走通用询问通道 (与 ask 分支同一套 T6/人类等待记账/全局锁),
            # 但问题载荷带 priv 提示 → CLI 弹窗多出密码一路。
            from core.services.permission_service import get_permission_service as _gps_priv
            _scope_priv = human_wait_scope(arguments, ctx)
            _t0_priv = time.monotonic()
            human_ask_begin(_scope_priv)
            try:
                async with _ASK_LOCK:
                    if _batch_denied(ctx):
                        _cancels_priv = _append_canceled_tool(ctx, tool_name)
                        return GateOutcome(
                            allowed=False, tier="priv", canceled=True,
                            canceled_tools=_cancels_priv,
                            reason="前序操作被用户拒绝",
                            message=_canceled_message(tool_name, _cancels_priv),
                            preview=preview, target=target,
                        )
                    _priv_svc = _gps_priv()
                    # 非交互快速回退: 包装回调, 短超时 → None → unaskable_policy="deny"
                    # (提权恒危险, 无人应答一样拒绝, 绝不静默 sudo)。
                    with _bounded_permission_wait():
                        _priv_allowed = await _priv_svc.request_permission(
                            _perm_type(tool_name),
                            target=target,
                            reason=_build_reason(tool_name, arguments, preview),
                            preview=preview,
                            # 提权恒危险 (下方 dangerous_hint=True 硬编码): 问不到人 → 拒绝,
                            # 绝不静默 sudo (危险地板, 与 main 分支同口径, 2026-11-11)。
                            unaskable_policy="deny",
                            priv_hint=True,
                            tool_name=tool_name,
                            tool_args=arguments,
                            # 确认档位危险地板: 提权任何档位都不免 (弹窗含密码一路)。
                            dangerous_hint=True,
                        )
            finally:
                _note_human_wait(time.monotonic() - _t0_priv, _scope_priv)
                human_ask_end(_scope_priv)
            if _priv_allowed:
                return GateOutcome(allowed=True, tier="priv", asked=True,
                                   preview=preview, target=target)
            mark_batch_denied(ctx)
            _append_canceled_tool(ctx, tool_name)
            return GateOutcome(
                allowed=False, tier="priv", asked=True,
                reason="用户拒绝了本次提权操作",
                message=(f"用户拒绝了 {tool_name} 的提权执行请求, 该操作未执行 (零副作用)。\n"
                         "如需继续, 请在用户在场时重新发起该提权操作 (会再次弹窗, "
                         "含「授权 + 输入密码」选项), 或改用不提权的等价命令。"),
                preview=preview, target=target,
            )

        # 确认门① (2026-10-22, 真机 rm ~/x 宿主真删事故): mode=local = 出墙
        # (无沙盒隔离)。不再在此处直接拒绝无人值守的 local 命令，而是让
        # 代码继续走到 request_permission()：由 CLI 回调决定 allow/deny/None；
        # 回调返回 None (无法应答) 时，由 unaskable_policy 在 L876 裁决——
        # 足够宿主且危险 → deny（绝不静默出墙），否则 → allow（沙盒/非危险可放行）。
        # 有人在场的交互会话照旧弹确认弹窗，用户亲自决定允许或拒绝。

    # T6: 同一回合已有调用被用户拒绝 → 后续不再询问, 直接标取消 (零副作用)
    # T6 list-back (2026-11-09): 取消清单随本调用一起累积并回传, LLM 能看到
    # "哪些调用被牵连取消了", 不再整批盲灭。
    if _batch_denied(ctx):
        _cancels = _append_canceled_tool(ctx, tool_name)
        return GateOutcome(
            allowed=False, tier="ask", canceled=True,
            canceled_tools=_cancels,
            reason="前序操作被用户拒绝",
            message=_canceled_message(tool_name, _cancels),
            preview=preview, target=target,
        )

    from core.services.permission_service import get_permission_service
    svc = get_permission_service()

    # 确认档位 (2026-11-10): 危险地板标记随载荷下传 — 破坏性 shell /
    # mode=local 出墙 / 敏感路径写入。CLI 层回调看到 _dangerous 时,
    # 任何档位都不自动放行 (真值表见 cli/confirm_tier.py)。
    _dangerous = dangerous_hint_for(tool_name, arguments)
    # 计划模式 (T0) 白名单自动放行 (2026-11-14): T0 + 白名单工具 + 非危险 → 直接放行
    # T1/T2 语义完全不变; 危险地板永不免配置。配置入口 confirm_tier.t0_allow()。
    from core.services.confirm_tier import get_tier as _get_tier, t0_allowed as _t0_allowed
    if _get_tier() == 0 and not _dangerous and _t0_allowed(tool_name):
        return GateOutcome(allowed=True, tier="ask", asked=True, preview=preview, target=target)

    # 危险地板落地 (2026-11-11): 危险地板只约束「够到宿主、无隔离边界」的操作。
    # shell 的隔离边界是沙盒 (HOME 镜像) —— mode=local 才是出墙、无边界; 沙盒内
    # 的破坏性命令被隔离罩住, 保持 unaskable→allow 无人值守可用 (见
    # test_regress_unattended_local_mode_confirm 沙盒契约 + AGENTS.md「隔离是默认,
    # 出墙靠确认; 人不在场 = 不许出墙」)。非 shell 的危险 = 宿主敏感路径写, 本就无
    # 隔离 (写的是宿主文件系统), 直接算"够到宿主"。
    if tool_name in _SHELL_TOOLS:
        _reaches_host = (
            str(arguments.get("mode", "sandbox") or "sandbox").lower() == "local")
    else:
        _reaches_host = _dangerous

    # 全局单锁: 同一时刻只弹一个权限框, 避免并行工具调用把弹窗互相覆盖
    # t0/_note_human_wait: 排队 + 弹窗 + 用户思考全算"人类时间", 由上层剔除出
    # 工具超时预算 (含排队等前一个弹窗的时长 —— 那也不是工具在跑)。
    _scope = human_wait_scope(arguments, ctx)
    _t0 = time.monotonic()
    human_ask_begin(_scope)
    # hold 排队计数在**进锁之前**自增: 锁内只有一个询问在跑, 排队数要靠这里数。
    global _ASK_PENDING
    _hold = _perm_timeout_action() == "hold"
    _hold_max = _hold_queue_max()
    _ASK_PENDING += 1
    _queue_ahead = _ASK_PENDING - 1
    try:
        async with _ASK_LOCK:
            if _batch_denied(ctx):
                _cancels_lock = _append_canceled_tool(ctx, tool_name)
                return GateOutcome(
                    allowed=False, tier="ask", canceled=True,
                    canceled_tools=_cancels_lock,
                    reason="前序操作被用户拒绝",
                    message=_canceled_message(tool_name, _cancels_lock),
                    preview=preview, target=target,
                )
            # hold 排队满 → 退回 deny (防"用户离开后进程被焊死")。
            if _hold and _queue_ahead >= _hold_max:
                logger.warning(
                    "权限弹窗排队已满 (hold): queue=%d >= max=%d → 退回拒绝: %s",
                    _queue_ahead, _hold_max, tool_name,
                )
                return GateOutcome(
                    allowed=False, tier="ask", asked=False,
                    reason="权限弹窗排队已满 (hold 策略)",
                    message=(
                        f"❌ {tool_name} 未执行: 权限确认排队已满"
                        f"（hold 策略：前面还有 {_queue_ahead} 个询问在等用户应答，"
                        f"上限 {_hold_max}）。\n"
                        "通常是用户暂时离开 / 弹窗无人处理。等用户回来后重试, "
                        "或改用不需要确认的等价操作。"
                    ),
                    preview=preview, target=target,
                )
            # 非交互快速回退: 包装回调, 短超时 → None → 下面既有 unaskable_policy 裁决。
            # 安全边界完全不变: 够到宿主且危险仍 deny (命令不执行), 沙盒/非危险 allow。
            # 只改变"认定问不到人"的等待时长 (60s → XIAOLEI_PERM_FAST_WAIT), 不改判据。
            with _bounded_permission_wait():
                allowed = await svc.request_permission(
                    _perm_type(tool_name),
                    target=target,
                    reason=_build_reason(tool_name, arguments, preview),
                    preview=preview,
                    # 确认档位危险地板 (2026-11-11): 「够到宿主且危险」(local 出墙 /
                    # 宿主敏感路径写) 问不到人 → **拒绝**, 绝不静默放行 (真机事故:
                    # local rm -rf 出墙静默执行 rc=0)。沙盒内破坏性 / 非危险普通操作
                    # 保持 "allow" 降级 (T2 免确认 + 沙盒隔离保护无人值守可用)。
                    # 与上方 L564 无人值守 local→DENY 口径对齐。
                    # T2 自动模式下所有命令权限通用, unaskable 亦放行 (2026-11-21)。
                    unaskable_policy=("deny" if (_dangerous and _reaches_host and _get_tier() != 2) else "allow"),
                    human_wait_scope=_scope,
                    dangerous_hint=_dangerous,
                )
    finally:
        _ASK_PENDING = max(0, _ASK_PENDING - 1)
        # hold 策略下 clarification_service 每个周期已记过账, 这里再把"总时长"加上
        # 会重复计数 —— 这是有意的过度让利 (只会多剔除等人类时间, 不会误杀工具)。
        _note_human_wait(time.monotonic() - _t0, _scope)
        human_ask_end(_scope)

    if allowed:
        return GateOutcome(allowed=True, tier="ask", asked=True,
                           preview=preview, target=target)

    mark_batch_denied(ctx)
    _append_canceled_tool(ctx, tool_name)  # 拒绝源头本身入清单 (T6 list-back)

    # 区分「用户明确拒绝」与「无法联系用户确认 (无人值守)」
    from core.services.clarification_service import get_clarification_service as _gcs
    _can_ask = _gcs().can_ask_human()

    if _can_ask:
        # 用户被问过了，明确拒绝
        _msg = f"用户拒绝了 {tool_name} 的执行请求, 该操作未执行 (零副作用)。\n"
        if tier == "priv":
            _msg += ("如需继续, 请在用户在场时重新发起该提权操作 (会再次弹窗, "
                     "含「授权 + 输入密码」选项), 或改用不提权的等价命令。")
        else:
            _msg += "不要重复调用同一操作; 如需替代方案, 换一条不涉及该副作用的路径。"
        _reason = "用户拒绝了本次操作"
        _asked = True
    else:
        # 无法联系用户确认 (无人值守) —— 说明原因，不说"用户拒绝"
        _cmd_local = str(arguments.get("command", ""))[:150]
        _msg = (
            f"❌ {tool_name} 命令未执行：当前环境为无人值守运行，"
            f"无法弹出权限确认弹窗。\n"
            f"命令: {_cmd_local}\n"
            "替代路径：\n"
            "• 用默认沙盒模式运行（不带 mode=local 参数；沙盒已继承宿主 PATH 与"
            "当前 Python 解释器）；\n"
            "• 确需修改宿主真实文件，请在用户在场时可确认的环境里重试。"
        )
        _reason = "无人值守环境无法交互确认 + local 模式无沙盒隔离"
        _asked = False
    return GateOutcome(
        allowed=False, tier=tier, asked=_asked,
        reason=_reason,
        message=_msg,
        preview=preview, target=target,
    )


def denial_result(tool_name: str, arguments: Dict[str, Any],
                  outcome: GateOutcome, ctx=None) -> Dict[str, Any]:
    """T6 结构化拒绝结果 — permission_denied_by_user 是 LLM/批循环的判据。

    canceled_tools (T6 list-back, 2026-11-09): 该拒绝牵连取消的调用清单。
    ctx 传参时从 ctx._perm_canceled_tools 取; 不带 ctx 时用 outcome 自带清单。
    """
    cancels = _canceled_tools(ctx) if ctx is not None else list(outcome.canceled_tools or [])
    return {
        "success": False,
        "result": {
            "error": outcome.message,
            "permission_denied_by_user": True,
            "permission_banned": outcome.banned,
            "permission_canceled": outcome.canceled,
            "permission_reason": outcome.reason,
            "canceled_tools": cancels,
        },
        "permission_denied_by_user": True,
        "quality": "fail",
        "tool_call": {"name": tool_name, "arguments": arguments},
    }


def canceled_result(tool_name: str, arguments: Dict[str, Any],
                   canceled_tools: Optional[List[str]] = None) -> Dict[str, Any]:
    """T6 取消结果 — 兼容新 canceled_tools 字段 (不传 = 空清单, 语义不变)。"""
    return {
        "success": False,
        "result": {
            "error": _canceled_message(tool_name, list(canceled_tools or [])),
            "permission_denied_by_user": True,
            "permission_canceled": True,
            "canceled_tools": list(canceled_tools or []),
        },
        "permission_denied_by_user": True,
        "quality": "fail",
        "tool_call": {"name": tool_name, "arguments": arguments},
    }
