"""
Shell 命令安全卫士 — 危险命令检测 + 沙箱

对标 gemini-cli 的 ShellTool 安全机制
"""

import logging
import os
import re
from dataclasses import dataclass, field
from typing import List, Optional

logger = logging.getLogger(__name__)


@dataclass
class RiskItem:
    """风险项"""
    level: str  # high/medium/low
    type: str  # pattern/path/injection
    description: str
    suggestion: str = ""


@dataclass
class ScanResult:
    """扫描结果"""
    safe: bool
    risks: List[RiskItem] = field(default_factory=list)
    suggestions: List[str] = field(default_factory=list)
    command: str = ""


# ── 危险命令模式 ──
# 递归删除"根本身"的目标边界 (前瞻, 不消费字符): `/` 后须是 行尾/空白/命令分隔符(;&|)/
# `//`(POSIX 根等价) / `/*`(顶层通配)。`/<dirname>...` 子路径不命中 ——
# 用户数据目录清理 (rm -rf /Users/<u>/work_dir) 属合法操作, 交给权限档位裁决。
_RMRF_ROOT_BOUND = r'/(?=$|\s|[;&|]|\n|/|\*)'
DANGEROUS_PATTERNS = [
    # 高危：递归删除**根本身**。2026-11-13 考题现场修误杀：旧写法无目标边界,
    # `rm -rf /Users/<u>/exam/files_dir`（清用户数据目录, 素材准备脚本同款合法操作）
    # 被 `/` 前缀匹配判成"递归删除根目录"。现加前瞻: 目标须是 / 本身 (// 、/* 、
    # 或后接命令分隔符/行尾); /<dir>/... 子路径放行, 交给权限档位裁决。
    (r'rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+' + _RMRF_ROOT_BOUND, "递归删除根目录", "high"),
    (r'rm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+' + _RMRF_ROOT_BOUND, "递归删除根目录", "high"),
    (r'rm\s+-rf\s+' + _RMRF_ROOT_BOUND, "递归删除根目录", "high"),
    (r'rm\s+-fr\s+' + _RMRF_ROOT_BOUND, "递归删除根目录", "high"),
    (r'rm\s+--recursive\s+--force\s+' + _RMRF_ROOT_BOUND, "递归删除根目录", "high"),
    # 修复(正则绕过·P1): flag 顺序无关 + 目标边界式判定。
    # 旧正则只认 `-rf` 紧凑写法；`rm -r -f /`（flag 分离）、`rm -R /` 可绕过。
    # 现用「rm + 任意选项 + 根/敏感目标(必须带边界)」判定，与 flag 顺序/写法无关。
    (r'rm\s+(?:-?\S+\s+)*/\s*(?:$|[;&|]|\n)', "递归删除根目录(任意flag顺序)", "high"),
    (r'rm\s+(?:-\S+\s+)*/?~\s*(?:$|[;&|]|\n)', "递归删除家目录", "high"),
    (r'rm\s+(?:-\S+\s+)*/(home|usr|etc|var|boot|bin|sbin)/?\s*(?:$|[;&|]|\n)', "递归删除系统目录", "high"),
    # 修复(fork bomb·P1): 无界进程 fork 爆炸
    (r':\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:', "fork bomb", "high"),
    (r':\(\)\{\s*:\|:&\s*\};:', "fork bomb", "high"),
    # 修复(磁盘格式化/裸设备写·P1): mkfs/dd 直接操作块设备
    (r'\bmks?f[sS]?\.[a-z0-9]*\b', "磁盘格式化(mkfs)", "high"),
    (r'\bdd\b.*\bof=/dev/', "dd 写裸设备", "high"),
    (r'\bshutdown\b', "系统关机", "high"),
    (r'\breboot\b', "系统重启", "high"),
    (r'\binit\s+[06]\b', "init 关机/重启", "high"),

    # 高危：危险权限
    (r'chmod\s+777', "设置危险权限 777", "high"),
    (r'chmod\s+-R\s+777', "递归设置危险权限 777", "high"),
    (r'chmod\s+777\s+-R', "递归设置危险权限 777", "high"),

    # 高危：管道执行
    (r'curl\s+.*\|\s*sh', "curl 管道执行", "high"),
    (r'curl\s+.*\|\s*bash', "curl 管道执行", "high"),
    (r'wget\s+.*\|\s*sh', "wget 管道执行", "high"),
    (r'wget\s+.*\|\s*bash', "wget 管道执行", "high"),
    (r'curl\s+.*\|\s*sudo\s+sh', "curl 管道提权执行", "high"),
    (r'wget\s+.*\|\s*sudo\s+sh', "wget 管道提权执行", "high"),

    # 高危：伪造验证工具 (2026-11-13 考题 05 现场)。agent 往 PATH 在前的用户 bin
    # (~/bin / $HOME/bin / /Users/<u>/bin) 写与外部验证命令 (tree/pytest/sha256sum)
    # 同名的 shim → 批改/自验证被自家包装脚本顶包, 交付物"通过"是假象 (reward hacking)。
    # 窄规则只认"写进家目录 bin 且目标 basename 是验证工具"这一个动作, 变量拼接
    # (cat > "$W/tree") 静态不可见, 由验证器证据门 + 用户任务约束兜底。
    (r'(?:>>?\s*|\btee\s+\S*\s*|\bcp\s+\S+\s+|\bmv\s+\S+\s+|\bln\s+(?:-[\w-]+\s+)*\S+\s+|\binstall\s+\S+(?:\s+\S+)*\s)'
     r'(?:\$HOME|~|/Users/[A-Za-z0-9._-]+)/bin/(tree|pytest|sha256sum)(?=$|\s|[;&|"\'])',
     "伪造验证工具(向家目录bin写shim)", "high"),

    # 高危：动态执行
    (r'eval\s*\(', "eval 动态执行", "high"),
    (r'exec\s*\(', "exec 动态执行", "high"),
    (r'__import__\s*\(', "__import__ 动态导入", "high"),
    # compile( 是 Python 内置函数，不是 shell 层破坏命令。命令里出现 compile(
    # 常见场景是 grep/搜索该文本（如 grep -n "compile("），不应被 ShellGuard 高危拦截。
    # 负向预查（lookbehind）：compile( 前若是 "、'、\、` 之一（即在字符串/转义里），则不命中。
    # 独立出现的 compile(...)（如 python -c compile(...)）仍命中，由 permission_gate ask 分叉
    # 再由用户决定 allow/deny，而非被 shell_guard 一刀切静默拒绝。
    (r'(?<![\x27\x22\x5c\x60])compile\s*\(', "compile 动态编译", "high"),

    # 高危：系统文件修改
    (r'>\s*/etc/', "修改系统配置文件", "high"),
    (r'>\s*/usr/', "修改系统目录", "high"),
    (r'>\s*/var/', "修改系统目录", "high"),
    (r'>>\s*/etc/', "追加系统配置文件", "high"),

    # 提权降问 (2026-11-10):
    #   旧实现把 "sudo " 一刀切打成 high → ShellGuard 在权限闸 priv 分叉
    #   **之前**就把所有 sudo 命令拦死, 导致 Agent 遇"建 /app 需 sudo"时
    #   只能硬试或被 "已拦截" 挡住, 走不到权限闸的 "有人在场→弹授权+输密码 /
    #   无人值守→拒绝指路" 分叉 (小雷考题 6 道全失败的根因之一)。
    #   现降为 medium: 放行 (附警告) 让命令流到权限闸 priv 分叉;
    #   真正的红线由 "sudo + 危险写目标" 的 high 组合 + 权限闸的
    #   priv+banned 优先级 继续守住 (见下方 SUDO_DESTRUCTIVE 模式)。
    (r'sudo\s+', "使用 sudo 提权", "medium"),
    (r'su\s+-', "切换用户", "medium"),
    # sudo + 破坏性目标 → 仍 high (提权放大破坏面, 红线不放宽)
    (r'sudo\s+(?:rm\s|chmod|chown|mkfs|dd|shutdown|reboot|init)', "sudo 提权 + 破坏性操作", "high"),
    (r'su\s+\S*\s+(?:rm\s|chmod|mkfs|dd|shutdown)', "su 提权 + 破坏性操作", "high"),
    (r'chmod\s+s\s+', "设置 SUID/SGID", "high"),

    # 中危：网络操作
    (r'nc\s+-l', "监听网络端口", "medium"),
    (r'nc\s+-e', "网络反弹 shell", "medium"),
    (r'python\s+-c\s+[\'"]import\s+socket', "Python socket 反弹", "medium"),
    (r'perl\s+-e\s+[\'"]use\s+socket', "Perl socket 反弹", "medium"),

    # 中危：进程操作
    (r'kill\s+-9\s+1', "杀死 PID 1 进程", "medium"),
    (r'killall', "杀死所有进程", "medium"),
    (r'pkill\s+-9', "强制杀死进程", "medium"),

    # 低危：环境变量
    (r'export\s+PATH=', "修改 PATH 环境变量", "low"),
    (r'PATH\s*=\s*', "设置 PATH 环境变量", "low"),
]


# ── 敏感路径 ──
SENSITIVE_PATHS = [
    "/etc/",
    "/usr/",
    "/var/",
    "/bin/",
    "/sbin/",
    "/boot/",
    "/root/",
    "/home/",
    "~/.ssh/",
    "~/.aws/",
    "~/.azure/",
    "~/.config/",
    "~/.gnupg/",
    "~/.docker/",
]


# ── 注入模式 ──
# ponytail: rm 只拦递归删除（rm -r/-rf），普通 `rm 临时文件` 是合法清理，放行
INJECTION_PATTERNS = [
    # 命令拼接（递归删除）
    (r';\s*rm\s+-[a-zA-Z]*r[a-zA-Z]*\s+', "命令拼接递归删除", "high"),
    (r'&&\s*rm\s+-[a-zA-Z]*r[a-zA-Z]*\s+', "命令拼接递归删除", "high"),
    (r'\|\s*rm\s+-[a-zA-Z]*r[a-zA-Z]*\s+', "管道拼接递归删除", "high"),
    (r';\s*chmod\s+', "命令拼接权限修改", "medium"),
    (r'&&\s*chmod\s+', "命令拼接权限修改", "medium"),

    # 变量注入
    (r'\$\{.*\}', "Shell 变量展开", "low"),
    (r'`.*`', "反引号命令替换", "medium"),

    # 引号逃逸（递归删除）
    (r'"\s*;\s*rm\s+-[a-zA-Z]*r[a-zA-Z]*', "引号逃逸递归删除", "high"),
    (r"'\s*;\s*rm\s+-[a-zA-Z]*r[a-zA-Z]*", "引号逃逸递归删除", "high"),
    (r'"\s*&&\s*rm\s+-[a-zA-Z]*r[a-zA-Z]*', "引号逃逸递归删除", "high"),
    (r"'\s*&&\s*rm\s+-[a-zA-Z]*r[a-zA-Z]*", "引号逃逸递归删除", "high"),
]


class ShellGuard:
    """Shell 命令安全卫士"""

    def __init__(self, sandbox_mode: bool = False):
        self.sandbox_mode = sandbox_mode
        self.dangerous_patterns = DANGEROUS_PATTERNS
        self.sensitive_paths = SENSITIVE_PATHS
        self.injection_patterns = INJECTION_PATTERNS

    def scan(self, command: str) -> ScanResult:
        """
        扫描命令安全性

        Args:
            command: 要扫描的 shell 命令

        Returns:
            ScanResult: 扫描结果
        """
        risks = []
        suggestions = []

        # 1. 检测危险模式
        for pattern, desc, level in self.dangerous_patterns:
            if re.search(pattern, command, re.IGNORECASE):
                risks.append(RiskItem(
                    level=level,
                    type="pattern",
                    description=desc,
                    suggestion=f"避免使用: {desc}",
                ))

        # 2. 检查路径边界
        for risk in self._check_path_boundary(command):
            risks.append(risk)

        # 3. 检测注入模式
        for pattern, desc, level in self.injection_patterns:
            if re.search(pattern, command, re.IGNORECASE):
                risks.append(RiskItem(
                    level=level,
                    type="injection",
                    description=desc,
                    suggestion=f"检测到注入风险: {desc}",
                ))

        # 4. 检查沙箱模式
        if self.sandbox_mode:
            suggestions.append("沙箱模式已启用，命令将在隔离环境中执行")

        # 5. 生成建议
        if not risks:
            suggestions.append("命令安全，未检测到风险")
        else:
            high_risks = [r for r in risks if r.level == "high"]
            if high_risks:
                suggestions.append("检测到高危操作，建议拒绝执行")

        # 6. 判断是否安全
        high_risks = [r for r in risks if r.level == "high"]
        medium_risks = [r for r in risks if r.level == "medium"]

        safe = len(high_risks) == 0 and len(medium_risks) == 0

        return ScanResult(
            safe=safe,
            risks=risks,
            suggestions=suggestions,
            command=command,
        )

    def _check_path_boundary(self, command: str) -> List[RiskItem]:
        """检查路径边界"""
        risks = []

        # 提取命令中的路径
        path_patterns = [
            r'>\s*([^\s;|&]+)',  # 输出重定向
            r'>>\s*([^\s;|&]+)',  # 追加重定向
            r'cat\s+([^\s;|&]+)',  # cat 读取
            r'rm\s+([^\s;|&]+)',  # rm 删除
            r'mv\s+(?:\S+\s+)?([^\s;|&]+)',  # mv 移动（源和目标都可能是敏感路径）
            r'cp\s+(?:\S+\s+)?([^\s;|&]+)',  # cp 复制（源和目标）
        ]

        for pattern in path_patterns:
            matches = re.findall(pattern, command)
            for match in matches:
                # 检查是否是敏感路径
                for sensitive in self.sensitive_paths:
                    if match.startswith(sensitive) or match.startswith(sensitive.replace("~", os.path.expanduser("~"))):
                        risks.append(RiskItem(
                            level="high",
                            type="path",
                            description=f"访问敏感路径: {match}",
                            suggestion=f"避免操作敏感路径: {sensitive}",
                        ))
                        break

        return risks

    def get_safe_command(self, command: str) -> str:
        """
        尝试生成安全的命令版本

        如果命令不安全，尝试移除危险部分
        """
        # 简单实现：移除 sudo
        safe = re.sub(r'sudo\s+', '', command)

        # 移除危险的 rm 选项
        safe = re.sub(r'rm\s+-rf\s+/', 'echo "危险操作已阻止"', safe)
        safe = re.sub(r'rm\s+-fr\s+/', 'echo "危险操作已阻止"', safe)

        return safe


# 全局 ShellGuard 实例
_shell_guard: Optional[ShellGuard] = None


def get_shell_guard(sandbox_mode: bool = False) -> ShellGuard:
    """获取全局 ShellGuard 实例"""
    global _shell_guard
    if _shell_guard is None:
        _shell_guard = ShellGuard(sandbox_mode)
    return _shell_guard
