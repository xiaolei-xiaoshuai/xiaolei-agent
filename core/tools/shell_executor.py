"""Shell执行引擎模块 — 对齐 Open Code shell 服务 (packages/core/src/shell.ts).

重构要点 (与 Open Code 对齐):
- 输出**文件支撑**: 进程启动即把 stdout/stderr 流式写入 `~/.xiaolei/shell/<id>.out`,
  不在内存积压, 支持 cursor/limit 分页读取 (长时间运行的服务/端口命令不再丢日志)
- shell ID: 每条命令分配 `sh_<12 hex>` ID, 可通过 list/get/wait/output/remove 管理生命周期
- background 模式: 立即返回 shell ID, 进程继续运行, 稍后查询输出
- timeout: SIGTERM + 宽限期 + SIGKILL, 超时后保留已产出全部输出, 标记 timed_out
- 结构化结果: exit / signal / shellID / truncated / timeout / status
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from core.tools.shell_service import (
    ShellService,
    ShellInfo,
    ShellOutput,
    ShellResult,
    ShellStatus,
    get_shell_service,
)


class ShellCommandStatus(str, Enum):
    """命令执行状态 (与 Open Code Shell.Status 对齐)."""
    PENDING = "pending"
    RUNNING = "running"
    BACKGROUND = "background"
    COMPLETED = "completed"
    FAILED = "failed"
    KILLED = "killed"
    TIMEOUT = "timeout"


@dataclass
class ShellCommandResult:
    """命令执行结果 (与 Open Code ShellTool Output 对齐)."""
    command: str
    status: ShellCommandStatus
    shell_id: Optional[str] = None
    pid: Optional[int] = None
    exit_code: Optional[int] = None
    signal: Optional[str] = None
    output: str = ""
    stdout: str = ""
    stderr: str = ""
    duration: float = 0.0
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    time_completed: Optional[float] = None
    was_backgrounded: bool = False
    truncated: bool = False
    timed_out: bool = False
    cursor: int = 0
    size: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """转为可供工具层返回的结构化字典 (对齐 Open Code toolResult)."""
        return {
            "shellID": self.shell_id,
            "status": self.status.value,
            "exit": self.exit_code,
            "signal": self.signal,
            "truncated": self.truncated,
            "timeout": self.timed_out,
            "output": self.output,
            "metadata": self.metadata,
        }


class ShellExecutor:
    """Shell执行器 — 基于 ShellService 的文件支撑输出."""

    def __init__(self, service: Optional[ShellService] = None):
        self._service = service or get_shell_service()
        # 后台进程记录: shell_id -> process (供 remove/kill)
        self._background_procs: Dict[str, asyncio.subprocess.Process] = {}

    # ── 主入口 ────────────────────────────────────────────────────────────

    async def execute(
        self,
        command: str,
        cwd: Optional[str] = None,
        timeout: Optional[int] = None,
        env: Optional[Dict[str, str]] = None,
        background: bool = False,
        shell: str = "/bin/bash",
        metadata: Optional[Dict] = None,
    ) -> ShellCommandResult:
        """执行 Shell 命令.

        Args:
            command: 要执行的命令字符串
            cwd: 工作目录 (缺省当前工作目录)
            timeout: 超时秒数 (0 或 None 表示不设超时; background 模式缺省 0)
            env: 额外环境变量
            background: 是否后台运行 (立即返回, 进程继续)
            shell: shell 二进制路径
            metadata: 透传元数据 (会放入 OPENCODE_SESSION_ID 等)

        Returns:
            ShellCommandResult — 结构化结果, 含 shell_id / 退出码 / 信号 / 输出 / 分页信息
        """
        result = ShellCommandResult(
            command=command,
            status=ShellCommandStatus.PENDING,
            started_at=time.time(),
        )
        cwd = cwd or os.getcwd()
        if timeout is None:
            timeout = 0 if background else 120  # Open Code DEFAULT_TIMEOUT_MS=2min → 120s

        merged_env = dict(env or {})

        info, proc = await self._service.create(
            command=command,
            cwd=cwd,
            timeout=float(timeout) if timeout else 0.0,
            shell=shell,
            env=merged_env,
            metadata=metadata,
        )

        result.shell_id = info.id
        result.status = ShellCommandStatus.RUNNING
        result.pid = info.pid

        if background:
            # 后台模式: 立即返回, 不等待完成
            result.was_backgrounded = True
            result.status = ShellCommandStatus.BACKGROUND
            self._background_procs[info.id] = proc
            out = self._service.output(info.id, cursor=0, limit=4096)
            result.output = out.output if out else ""
            result.cursor = out.cursor if out else 0
            result.size = out.size if out else 0
            result.truncated = out.truncated if out else False
            result.finished_at = time.time()
            result.duration = result.finished_at - result.started_at
            return result

        # 前台模式: 等待命令完成
        await self._service.wait(info.id)
        final_info = self._service.get(info.id)

        # 读取完整输出 (tail 窗口, 与 Open Code result() 对齐)
        out = self._read_tail(info.id)
        result.output = out["output"]
        result.truncated = out["truncated"]
        result.cursor = out["cursor"]
        result.size = out["size"]

        # 解析终端状态
        if final_info:
            result.exit_code = final_info.exit
            result.signal = final_info.signal
            result.time_completed = final_info.time_completed
            if final_info.status == ShellStatus.TIMEOUT:
                result.status = ShellCommandStatus.TIMEOUT
                result.timed_out = True
            elif final_info.status == ShellStatus.KILLED:
                result.status = ShellCommandStatus.KILLED
            elif final_info.status == ShellStatus.EXITED:
                result.status = (
                    ShellCommandStatus.COMPLETED
                    if (final_info.exit or 0) == 0
                    else ShellCommandStatus.FAILED
                )
            else:
                result.status = ShellCommandStatus.FAILED

        result.finished_at = time.time()
        if result.started_at:
            result.duration = result.finished_at - result.started_at
        return result

    # ── 分页读取 ─────────────────────────────────────────────────────────

    def read_output(
        self,
        shell_id: str,
        cursor: int = 0,
        limit: int = 65536,
    ) -> Optional[Dict[str, Any]]:
        """按 cursor/limit 读取指定 shell 命令的输出页 (非阻塞, 支持持续轮询)."""
        out = self._service.output(shell_id, cursor=cursor, limit=limit)
        if out is None:
            return None
        return {
            "shellID": shell_id,
            "output": out.output,
            "cursor": out.cursor,
            "size": out.size,
            "truncated": out.truncated,
        }

    def list_running(self) -> List[Dict[str, Any]]:
        """列出当前运行中的 shell 命令."""
        return [
            {
                "shellID": info.id,
                "command": info.command,
                "cwd": info.cwd,
                "pid": info.pid,
                "status": info.status.value,
                "started": info.time_started,
            }
            for info in self._service.list_running()
        ]

    async def wait(self, shell_id: str) -> Optional[Dict[str, Any]]:
        """等待指定 shell 命令到达终端状态."""
        info = await self._service.wait(shell_id)
        if info is None:
            return None
        return {
            "shellID": info.id,
            "status": info.status.value,
            "exit": info.exit,
            "signal": info.signal,
            "completed": info.time_completed,
        }

    async def remove(self, shell_id: str) -> bool:
        """移除/杀掉指定 shell 命令."""
        self._background_procs.pop(shell_id, None)
        return await self._service.remove(shell_id)

    async def set_timeout(self, shell_id: str, duration: float) -> Optional[Dict[str, Any]]:
        """重设指定运行中命令的超时 (0 表示清除)."""
        info = await self._service.timeout(shell_id, duration)
        if info is None:
            return None
        return {
            "shellID": info.id,
            "status": info.status.value,
        }

    # ── 内部: 读取 tail 窗口 (对齐 Open Code Shell.result) ────────────────

    def _read_tail(self, shell_id: str) -> Dict[str, Any]:
        """读取命令输出的尾部窗口, 带行边界感知的截断提示.

        与 Open Code Shell.result() 对齐: 读取最后 max_bytes, 若窗口起始不在行边界
        则丢弃半行, 并给出「showing lines N-M of total」提示。
        """
        active = self._service._commands.get(shell_id)
        if active is None:
            # 已从内存移除, 尝试直接读文件
            return {"output": "", "cursor": 0, "size": 0, "truncated": False}

        file_path = active.file
        try:
            size = os.path.getsize(file_path)
        except OSError:
            size = 0

        max_bytes = 65536
        max_lines = 2000
        start = max(0, size - max_bytes)
        before = max(0, start - 1)

        try:
            with open(file_path, "rb") as f:
                f.seek(before)
                window = f.read(size - before)
        except OSError:
            window = b""

        # 找到行边界: 窗口第一个字节若不是 \n, 丢弃到第一个 \n
        if window and window[0] != 10:
            nl = window.find(b"\n")
            if nl != -1:
                window = window[nl + 1:]
            else:
                # 只有一行, 没有换行
                page = window.decode("utf-8", errors="replace")
                return {
                    "output": page or "(no output)",
                    "cursor": size,
                    "size": size,
                    "truncated": False,
                }

        page = window.decode("utf-8", errors="replace")
        ends_with_newline = page.endswith("\n")
        lines = page.split("\n")
        if ends_with_newline:
            lines.pop()
        total_lines = active.newlines + (0 if ends_with_newline else 1)

        if start > 0 or len(lines) > max_lines:
            kept = lines[-min(max_lines, len(lines) - (1 if (start > 0 and window and window[0] != 10) else 0)):]
            shown_start = total_lines - len(kept) + 1
            output = "\n".join(kept)
            output += f"\n\n[showing lines {shown_start}-{total_lines} of {total_lines}; full output saved to {file_path}]"
            return {
                "output": output,
                "cursor": size,
                "size": size,
                "truncated": True,
            }

        return {
            "output": page or "(no output)",
            "cursor": size,
            "size": size,
            "truncated": False,
        }


# 便捷函数
async def run_shell_command(command: str, **kwargs) -> ShellCommandResult:
    """便捷执行 Shell 命令."""
    executor = ShellExecutor()
    return await executor.execute(command, **kwargs)


# 向后兼容的同步包装 (供旧调用方)
def is_safe_command(command: str) -> bool:
    """检查命令是否安全（基础模式匹配）."""
    dangerous_patterns = [
        'rm -rf /',
        ':(){ :|:& };:',  # fork bomb
        'dd if=/dev/zero',
        'mkfs.',
        'format ',
        'chmod -R 777 /',
    ]
    cmd_lower = command.lower().strip()
    for pattern in dangerous_patterns:
        if pattern in cmd_lower:
            return False
    return True
