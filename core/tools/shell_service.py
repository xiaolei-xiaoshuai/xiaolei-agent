"""Shell 进程与输出生命周期服务 — 对齐 Open Code `packages/core/src/shell.ts`.

核心设计与 Open Code 一致：
- 每条命令分配 shell ID (`sh_` 前缀), 独立输出文件 `~/.xiaolei/shell/<id>.out`
- 进程启动即把 stdout/stderr **合并流式写入文件**, 不在内存积压
- 客户端通过 cursor/limit 分页读取输出, 支持持续轮询 (长时间运行的服务/端口命令)
- 支持 timeout (SIGTERM + 宽限期 + SIGKILL), 超时后保留已产出的全部输出
- 支持 background 模式: 立即返回 shell ID, 进程继续运行, 稍后通过 list/get/wait/output 查
- 保留最近 EXITED_LIMIT 条已退出命令的内存快照, 超期文件按 RETENTION 清理
"""

from __future__ import annotations

import asyncio
import os
import signal
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Dict, Optional

from core.paths import state_dir


# ── 常量 (与 Open Code shell.ts 对齐) ──────────────────────────────────────

EXITED_LIMIT = 25          # 内存中保留最近已退出命令数
RETENTION_DAYS = 7         # 输出文件保留天数
DEFAULT_OUTPUT_DIR_NAME = "shell"
SHELL_ID_PREFIX = "sh_"

# 默认分页读取上限 (bytes)
DEFAULT_PAGE_LIMIT = 65536
# 超时杀进程组后等待进程退出的宽限期 (秒)
KILL_GRACE_S = 3.0


class ShellStatus(str, Enum):
    RUNNING = "running"
    EXITED = "exited"
    TIMEOUT = "timeout"
    KILLED = "killed"


@dataclass
class ShellInfo:
    """一条 shell 命令的不可变快照 (与 Open Code Shell.Info 对齐)."""
    id: str
    status: ShellStatus
    command: str
    cwd: str
    file: str
    pid: Optional[int] = None
    exit: Optional[int] = None
    signal: Optional[str] = None
    metadata: Dict = field(default_factory=dict)
    time_started: float = field(default_factory=time.time)
    time_completed: Optional[float] = None

    @property
    def size(self) -> int:
        try:
            return os.path.getsize(self.file)
        except OSError:
            return 0


@dataclass
class ShellOutput:
    """按 cursor/limit 读取的输出页."""
    output: str
    cursor: int
    size: int
    truncated: bool


@dataclass
class ShellResult:
    """命令终端结果 (与 Open Code ShellResult 对齐)."""
    info: ShellInfo
    output: str
    truncated: bool


class ShellService:
    """Shell 命令生命周期与文件支撑输出服务.

    单例使用。每条命令对应一个 output file; 边跑边写, 读取时按 cursor/limit
    分页。支持 foreground(阻塞到完成) 与 background(立即返回) 两种模式。
    """

    def __init__(self, output_dir: Optional[str | Path] = None):
        if output_dir is None:
            output_dir = state_dir() / DEFAULT_OUTPUT_DIR_NAME
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # 运行中命令: id -> _ActiveCommand
        self._commands: Dict[str, "_ActiveCommand"] = {}
        # 已退出命令的退出顺序 (用于 EXITED_LIMIT 淘汰)
        self._exit_order: list[str] = []
        # 锁, 保护 _commands / _exit_order
        self._lock = asyncio.Lock()

    # ── 创建命令 ──────────────────────────────────────────────────────────

    async def create(
        self,
        command: str,
        cwd: str,
        timeout: float = 0.0,
        shell: str = "/bin/bash",
        env: Optional[Dict[str, str]] = None,
        metadata: Optional[Dict] = None,
    ) -> Tuple[ShellInfo, asyncio.subprocess.Process]:
        """启动 shell 命令进程, 输出流式写入文件.

        返回 (ShellInfo, process)。调用方负责后续 wait/timeout/remove。
        进程启动后立即返回, 不等待完成。
        """
        shell_id = f"{SHELL_ID_PREFIX}{self._next_id()}"
        file_path = self.output_dir / f"{shell_id}.out"

        # 合并环境: 继承当前环境并覆盖传入的 env (Open Code 同款 AGENT/OPENCODE 标记)
        merged_env = dict(os.environ)
        if env:
            merged_env.update(env)
        merged_env.update({
            "AGENT": "1",
            "OPENCODE": "1",
            "AI_AGENT": "opencode",
        })
        if metadata and metadata.get("session_id"):
            merged_env["OPENCODE_SESSION_ID"] = str(metadata["session_id"])

        info = ShellInfo(
            id=shell_id,
            status=ShellStatus.RUNNING,
            command=command,
            cwd=cwd,
            file=str(file_path),
            metadata=metadata or {},
        )

        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=cwd,
            env=merged_env,
            stdin=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )

        active = _ActiveCommand(
            info=info,
            proc=proc,
            file=file_path,
            size=0,
            newlines=0,
            line_starts=[0, 0],
        )
        self._commands[shell_id] = active

        # 启动输出泵: 并发读 stdout/stderr, 边写边统计 size/newlines/line_starts
        active.pump_task = asyncio.create_task(self._pump_output(active))

        # 启动超时定时器 (duration=0 表示不设超时)
        if timeout and timeout > 0:
            active.timeout_task = asyncio.create_task(self._timeout_watchdog(active, timeout))

        # 启动退出监听: 进程退出后记录状态, 解除 waiters
        active.exit_task = asyncio.create_task(self._await_exit(active))

        return info, proc

    # ── 查询 ──────────────────────────────────────────────────────────────

    def list_running(self) -> list[ShellInfo]:
        """返回当前运行中的命令信息 (Open Code list)."""
        return [c.info for c in self._commands.values() if c.info.status == ShellStatus.RUNNING]

    def get(self, shell_id: str) -> Optional[ShellInfo]:
        """获取命令信息 (运行中或最近已退出). (Open Code get)."""
        active = self._commands.get(shell_id)
        if active is None:
            return None
        return active.info

    async def wait(self, shell_id: str) -> Optional[ShellInfo]:
        """等待命令到达终端状态, 返回最终 Info. (Open Code wait)."""
        active = self._commands.get(shell_id)
        if active is None:
            return None
        await active.done.wait()
        return active.info

    # ── 输出读取 ──────────────────────────────────────────────────────────

    def output(self, shell_id: str, cursor: int = 0, limit: int = DEFAULT_PAGE_LIMIT) -> Optional[ShellOutput]:
        """按 cursor/limit 从输出文件读取一页 (Open Code output).

        不阻塞: 文件当前有多少就读多少。truncated 表示是否超出了 limit。
        """
        active = self._commands.get(shell_id)
        if active is None:
            return None
        file_path = active.file
        try:
            size = os.path.getsize(file_path)
        except OSError:
            size = 0
        if cursor >= size:
            return ShellOutput(output="", cursor=size, size=size, truncated=False)
        start = max(0, cursor)
        read_len = min(limit, size - start)
        try:
            with open(file_path, "rb") as f:
                f.seek(start)
                data = f.read(read_len)
        except OSError:
            data = b""
        text = data.decode("utf-8", errors="replace")
        new_cursor = start + len(data)
        # truncated: 还有更多字节没读
        truncated = new_cursor < size
        return ShellOutput(output=text, cursor=new_cursor, size=size, truncated=truncated)

    # ── 超时与移除 ────────────────────────────────────────────────────────

    async def timeout(self, shell_id: str, duration: float) -> Optional[ShellInfo]:
        """重设/清除命令的超时 (duration=0 清除). 仅对运行中命令生效."""
        active = self._commands.get(shell_id)
        if active is None or active.info.status != ShellStatus.RUNNING:
            return active.info if active else None
        if active.timeout_task:
            active.timeout_task.cancel()
            active.timeout_task = None
        if duration and duration > 0:
            active.timeout_task = asyncio.create_task(self._timeout_watchdog(active, duration))
        return active.info

    async def remove(self, shell_id: str) -> bool:
        """移除命令: 运行中则杀进程组, 并清理文件与记录. (Open Code remove)."""
        active = self._commands.get(shell_id)
        if active is None:
            return False
        # 打断超时定时器
        if active.timeout_task:
            active.timeout_task.cancel()
            active.timeout_task = None
        # 杀进程组
        if active.proc.returncode is None:
            try:
                os.killpg(os.getpgid(active.proc.pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    active.proc.kill()
                except Exception:
                    pass
        # 从运行中移除
        self._commands.pop(shell_id, None)
        # 解除 waiters (如果有)
        if not active.done.is_set():
            active.done.set()
        # 删除输出文件
        try:
            active.file.unlink(missing_ok=True)  # type: ignore[attr-defined]
        except Exception:
            pass
        return True

    # ── 内部: 输出泵 (并发读 stdout+stderr, 合并写入同一文件) ─────────────

    async def _pump_output(self, active: "_ActiveCommand") -> None:
        """把进程的 stdout/stderr 合并流式写入文件, 同步统计 size / newlines / line_starts."""
        loop = asyncio.get_event_loop()
        file = open(active.file, "wb")
        try:
            proc = active.proc

            async def _drain(stream, is_stderr: bool):
                """逐块读取一条流, 写入文件并统计."""
                while True:
                    try:
                        chunk = await asyncio.wait_for(stream.read(65536), timeout=1.0)
                    except asyncio.TimeoutError:
                        if proc.returncode is not None:
                            # 进程已退出, 再读一次收残留
                            try:
                                chunk = await stream.read()
                            except Exception:
                                chunk = b""
                            if not chunk:
                                return
                        else:
                            continue
                    if not chunk:
                        return
                    file.write(chunk)
                    file.flush()
                    active.size += len(chunk)
                    index = chunk.find(b"\n")
                    while index != -1:
                        active.newlines += 1
                        active.line_starts[0] = active.line_starts[1]
                        active.line_starts[1] = active.size - len(chunk) + index + 1
                        index = chunk.find(b"\n", index + 1)

            # 并发读两条流
            await asyncio.gather(
                _drain(proc.stdout, False),
                _drain(proc.stderr, True),
            )
        except Exception:
            pass
        finally:
            try:
                file.close()
            except Exception:
                pass

    # ── 内部: 超时看门狗 ─────────────────────────────────────────────────

    async def _timeout_watchdog(self, active: "_ActiveCommand", duration: float) -> None:
        """duration 秒后若命令仍在运行, 杀进程组并标记 timeout."""
        try:
            await asyncio.sleep(duration)
        except asyncio.CancelledError:
            return
        if active.proc.returncode is not None:
            return  # 已经退出, 无需处理
        active.info.status = ShellStatus.TIMEOUT
        try:
            os.killpg(os.getpgid(active.proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:
            try:
                active.proc.kill()
            except Exception:
                pass
        # 宽限期后强杀
        try:
            await asyncio.wait_for(active.proc.wait(), timeout=KILL_GRACE_S)
        except Exception:
            try:
                os.killpg(os.getpgid(active.proc.pid), signal.SIGKILL)
            except Exception:
                pass
            try:
                active.proc.kill()
            except Exception:
                pass

    # ── 内部: 等待进程退出 ───────────────────────────────────────────────

    async def _await_exit(self, active: "_ActiveCommand") -> None:
        try:
            await active.proc.wait()
        except Exception:
            pass
        # 记录退出状态
        rc = active.proc.returncode
        active.info.time_completed = time.time()
        if active.info.status == ShellStatus.TIMEOUT:
            # 超时后进程被杀, 保持 TIMEOUT 状态
            active.info.exit = 124
        elif rc is not None and rc < 0:
            # 被信号杀死
            active.info.status = ShellStatus.KILLED
            active.info.signal = f"SIG{-rc}"
            active.info.exit = 128 + (-rc)
        else:
            active.info.status = ShellStatus.EXITED
            active.info.exit = rc if rc is not None else 0
        # 解除 waiters
        active.done.set()
        # 加入已退出队列, 超限淘汰最老
        async with self._lock:
            self._exit_order.append(active.info.id)
            while len(self._exit_order) > EXITED_LIMIT:
                oldest = self._exit_order.pop(0)
                old = self._commands.pop(oldest, None)
                if old:
                    try:
                        old.file.unlink(missing_ok=True)  # type: ignore[attr-defined]
                    except Exception:
                        pass

    # ── 内部: ID 分配 ────────────────────────────────────────────────────

    _id_counter: int = 0

    @classmethod
    def _next_id(cls) -> str:
        cls._id_counter += 1
        # 12 位十六进制 (与 Open Code `sh_<12 hex>` 对齐)
        return f"{cls._id_counter:012x}"


@dataclass
class _ActiveCommand:
    info: ShellInfo
    proc: asyncio.subprocess.Process
    file: Path
    size: int
    newlines: int
    line_starts: list[int]
    done: asyncio.Event = field(default_factory=asyncio.Event)
    pump_task: Optional[asyncio.Task] = None
    timeout_task: Optional[asyncio.Task] = None
    exit_task: Optional[asyncio.Task] = None


# 单例 (全局共享, 与 Open Code 的位置服务绑定类似)
_shell_service: Optional[ShellService] = None


def get_shell_service() -> ShellService:
    global _shell_service
    if _shell_service is None:
        _shell_service = ShellService()
    return _shell_service
