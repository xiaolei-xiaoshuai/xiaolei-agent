"""沙盒隔离执行引擎

特性：
- 代码安全执行：在隔离环境中运行不可信代码
- 资源限制：CPU、内存、时间、文件系统访问控制
- 网络隔离：可选的网络访问控制
- 多语言支持：Python、JavaScript、Shell等
- 实时监控：执行过程监控和日志记录
- 自动清理：执行后自动清理临时文件和进程

安全级别：
- Level 1: 基础隔离（subprocess + 资源限制）
- Level 2: 容器隔离（Docker/Podman）
- Level 3: 虚拟机隔离（最高安全性）

反问机制：
- check_forbidden_modules() 检测但不抛出异常，返回禁用模块列表
- execute_python(skip_module_check=True) 跳过模块验证，用于用户确认后的执行
"""

import asyncio
import atexit
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
from collections import OrderedDict
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)


class SecurityLevel(Enum):
    """安全级别"""
    LEVEL_1 = "basic"      # 基础隔离
    LEVEL_2 = "container"  # 容器隔离
    LEVEL_3 = "vm"         # 虚拟机隔离


class ExecutionStatus(Enum):
    """执行状态"""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    KILLED = "killed"


@dataclass
class ResourceLimits:
    """资源限制配置"""
    timeout: int = 30              # 超时时间（秒）
    max_memory_mb: int = 512       # 最大内存（MB）
    max_cpu_percent: float = 80.0  # 最大CPU使用率
    max_output_size_kb: int = 1024 # 最大输出大小（KB）
    allow_network: bool = False    # 是否允许网络访问
    allowed_paths: List[str] = field(default_factory=list)  # 允许访问的路径
    forbidden_modules: List[str] = field(default_factory=lambda: [
        "ctypes", "socket", "ftplib", "smtplib", "poplib",
        "imaplib", "telnetlib", "xmlrpc", "pickle", "shelve",
        "marshal",
        "__import__", "compile", "exec", "eval",
    ])  # 禁止导入的模块（保留 json/os/sys/requests/urllib/pathlib 等常用）


@dataclass
class SandboxResult:
    """沙盒执行结果"""
    status: ExecutionStatus
    stdout: str = ""
    stderr: str = ""
    exit_code: int = -1
    execution_time: float = 0.0
    memory_used_mb: float = 0.0
    error_message: str = ""
    sandbox_id: str = ""
    notes: List[str] = field(default_factory=list)  # host→sandbox 镜像等附带说明 (2026-10-21)
    # 后台模式字段 (2026-12-20): background=True 时 status=RUNNING，task_id/spill_path/pid
    # 供 wait_shell 查/等/停；非后台模式下保持默认值，不影响现有调用方。
    background: bool = False
    task_id: str = ""
    spill_path: str = ""
    pid: Optional[int] = None


# ── host→sandbox 只镜像"命令引用到的 ~/路径" (2026-10-21) ──
_MIRROR_SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__",
                     ".pytest_cache", ".tox", ".mypy_cache"}
_MIRROR_MAX_TOTAL_BYTES = 32 * 1024 * 1024   # 单次镜像总字节上限
_MIRROR_MAX_FILES = 500                      # 单次镜像文件数上限
_MIRROR_MAX_DEPTH = 6                        # 目录镜像最大深度

# home 引用: ~/xxx / $HOME/xxx / ${HOME}/xxx (裸 ~ 不镜像 — 整个家目录太大)
_HOME_REF_RE = re.compile(r"(~|\$HOME|\$\{HOME\})(/[^\s\"'`;&|()<>\[\]]*)")

# 引用视为独立 token 的前置字符边界 (排除 a~/x、abc$HOME 之类的误匹配)
_MIRROR_BOUNDARY_CHARS = " \t\n\r\"'=`,;("


def _extract_home_refs(text: str) -> List[str]:
    """从命令/代码文本里抽 home 引用 (~or$HOME=/path)，带 token 边界过滤。

    返回原文形式的去重列表 (如 "~/xl_demo/sum_demo.py")。裸 "~" 不收。
    """
    refs: List[str] = []
    for m in _HOME_REF_RE.finditer(text or ""):
        prev = text[m.start() - 1] if m.start() > 0 else " "
        if prev not in _MIRROR_BOUNDARY_CHARS:
            continue  # 不是独立 token (如 a~/x、abc$HOME) → 不是路径引用
        ref = m.group(0)
        if ref not in refs:
            refs.append(ref)
    return refs


def _mirror_host_path(ref: str) -> Optional[str]:
    """把一个 home 引用解析成宿主绝对路径。"""
    real_home = os.path.expanduser("~")
    if ref.startswith("~"):
        sub = ref[1:]
    elif ref.startswith("${HOME}"):
        sub = ref[len("${HOME}"):]
    elif ref.startswith("$HOME"):
        sub = ref[len("$HOME"):]
    else:
        return None
    return os.path.join(real_home, sub.lstrip("/")) if sub else None


def _copy_file_bounded(src: str, dst: str, budget: dict,
                       preserve_mtime: bool = False) -> Optional[bool]:
    """有界拷贝单个文件。True=已拷, False=超预算/跳过, None=符号链接跳过。"""
    try:
        st = os.lstat(src)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return None  # 符号链接不镜像: 复制链接本身=把宿主写权泄漏进沙盒
    if not stat.S_ISREG(st.st_mode):
        return False
    if st.st_size > _MIRROR_MAX_TOTAL_BYTES or st.st_size > budget["bytes"]:
        return False
    os.makedirs(os.path.dirname(dst) or str(dst), exist_ok=True)
    shutil.copyfile(src, dst)  # copyfile: 只拷内容, 不拷链接语义
    if preserve_mtime:
        try:
            os.utime(dst, ns=(st.st_mtime_ns, st.st_mtime_ns))
        except OSError:
            pass
    budget["bytes"] -= st.st_size
    budget["files"] += 1
    return True


# ── 会话级沙盒复用池 (2026-10-23, 用户拍板"会话级复用+镜像缓存") ──
# 动机 (实测): 每条命令一个一次性沙盒 → 引用 ~/bigproj (32MB/500 文件) 的
# 20 条命令 = 20 次全量拷贝 (~143ms/次纯搬运); 上一条命令的 cwd 产物随
# 家销毁, 下一条命令看不见。复用语义:
#   - 同一 session_id 的命令共用一个家 (产物会话内留存, LRU 上限逐出);
#   - 镜像内容保持"宿主视角": 每条命令按 mtime/size 增量同步, 命中零拷贝,
#     沙盒里删改的镜像文件以宿主为准回写;
#   - 仅当调用方显式传 session_id 且 _session_reuse_enabled() 时生效
#     (不传/关 = 一次性沙盒, 语义不变)。
_SESSION_HOMES: "OrderedDict[str, str]" = OrderedDict()  # session_id -> sandbox_id
_SESSION_POOL_LOCK = threading.Lock()


def _session_reuse_enabled() -> bool:
    v = os.environ.get("XIAOLEI_SESSION_SANDBOX")
    if v is None or not v.strip():
        # 测试模式默认关 (防跨用例家目录污染), 显式设值优先
        return os.environ.get("XIAOLEI_TEST_MODE") != "1"
    return v.strip().lower() not in ("0", "false", "off", "no")


# ════════════════════════════════════════════════════════════════════
# 沙盒 PATH 构建 (2026-11-12: 06 现场 "沙盒看不见本机 python3/pytest")
# ════════════════════════════════════════════════════════════════════


def sandbox_path() -> str:
    """构建沙盒内 PATH 字符串。

    顺序: XIAOLEI_SANDBOX_PATH_PREPEND → 当前解释器目录 → 宿主 PATH → 兜底目录,
    去重保序。确保沙盒里的 `python3` 解析到当前解释器 (而非 CLT 替身),
    且宿主工具链可见。
    """
    parts: list[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        entry = entry.rstrip(os.sep)
        if entry and entry not in seen:
            seen.add(entry)
            parts.append(entry)

    # 1. 环境变量预置
    prepend = os.environ.get("XIAOLEI_SANDBOX_PATH_PREPEND", "")
    if prepend:
        for p in prepend.split(os.pathsep):
            _add(p)

    # 2. 当前解释器所在目录 (确保 `python3` = 本机解释器)
    _add(os.path.dirname(os.path.abspath(sys.executable)))

    # 3. 宿主 PATH
    host_path = os.environ.get("PATH", "")
    if host_path:
        for p in host_path.split(os.pathsep):
            _add(p)

    # 4. 兜底
    for fallback in ("/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin"):
        _add(fallback)

    return os.pathsep.join(parts)


def _classify_sandbox_write_target(
    target_path: str, home: str, allowed_roots: list[str], block_mode: bool
) -> str:
    """分类沙盒写入目标。

    返回 "allow" / "trash" / "block":
      - 沙盒家内、/tmp、允许根 → allow
      - 越界 + block_mode → block
      - 越界 + 非 block_mode → trash (只审计不拦截)
    """
    target = os.path.normpath(target_path)
    home_n = os.path.normpath(home)

    # 沙盒家内
    if target == home_n or target.startswith(home_n + os.sep):
        return "allow"

    # /tmp 通用临时区
    if target == "/tmp" or target.startswith("/tmp" + os.sep):
        return "allow"

    # 允许根
    for root in allowed_roots:
        root_n = os.path.normpath(root)
        if target == root_n or target.startswith(root_n + os.sep):
            return "allow"

    # 越界
    if block_mode:
        return "block"
    return "trash"


def _extract_shell_write_targets(command: str) -> list[str]:
    """从 shell 命令中提取绝对写入目标 (> /path, >> /path)。

    跳过相对路径和 ~ 引用 (沙盒内行为, 不属越界绝对写)。
    """
    targets: list[str] = []
    for m in re.finditer(r">>?\s*([^\s|&;<>()]+)", command or ""):
        raw = m.group(1).strip().strip("'\"")
        if raw.startswith("~") or not raw.startswith("/"):
            continue
        targets.append(os.path.normpath(raw))
    return targets


def _extract_python_write_targets(code: str) -> list[str]:
    """从 Python 代码中提取绝对写入目标 (open('/abs/path', 'w') 等)。

    跳过相对路径。
    """
    targets: list[str] = []
    for m in re.finditer(r"open\(\s*['\"](/[^'\"]+)['\"]", code or ""):
        targets.append(os.path.normpath(m.group(1)))
    return targets


def _session_reuse_cap() -> int:
    try:
        return max(1, int(os.environ.get("XIAOLEI_SESSION_SANDBOX_MAX", "4")))
    except ValueError:
        return 4


def _session_sweep_sandbox(sandbox_id: str) -> None:
    root = Path(tempfile.gettempdir()) / "agent_sandbox"
    shutil.rmtree(root / sandbox_id, ignore_errors=True)


@atexit.register
def _session_pool_sweep_at_exit() -> None:
    """进程退出时清掉会话家的盘上残骸 (tmp 目录, best-effort)"""
    with _SESSION_POOL_LOCK:
        ids = list(_SESSION_HOMES.values())
        _SESSION_HOMES.clear()
    for sid in ids:
        _session_sweep_sandbox(sid)


def _session_acquire(session_id: str, kind: str):
    """返回 (sandbox_id, reused)。复用=同一会话现有的家; 新建=注册并入池。"""
    with _SESSION_POOL_LOCK:
        existing = _SESSION_HOMES.get(session_id)
        if existing and (Path(tempfile.gettempdir()) / "agent_sandbox" / existing).exists():
            _SESSION_HOMES.move_to_end(session_id)
            return existing, True
        # 陈家已被外力删掉 → 当新建处理
        sandbox_id = f"sandbox_{kind}_ses{uuid.uuid4().hex[:8]}"
        _SESSION_HOMES[session_id] = sandbox_id
        while len(_SESSION_HOMES) > _session_reuse_cap():
            _old = _SESSION_HOMES.popitem(last=False)[1]
            _session_sweep_sandbox(_old)
        return sandbox_id, False


def _session_in_use(session_id: str, sandbox_id: str) -> bool:
    """该 sandbox_id 是否当前是某会话的存活家 (决定跳不跳逐次清理)"""
    if not session_id:
        return False
    with _SESSION_POOL_LOCK:
        return _SESSION_HOMES.get(session_id) == sandbox_id


def _mirror_host_refs_into_sandbox(scan_text: str, restricted_home: Path,
                                   incremental: bool = False) -> List[str]:
    """把命令/代码里引用的、宿主有而沙盒没有的 ~/路径 镜像进沙盒 (2026-10-21)。

    ## 为什么是"拷进沙盒"而不是"把 ~ 翻译成宿主绝对路径"

    翻译意味着 `rm -rf ~/xxx`、`> ~/xxx` 这些写操作直接落宿主 —— 等于把沙盒
    隔离整个拆掉。拷进来则读写都留在沙盒副本上: `python3 ~/x.py` 能跑了,
    `rm ~/x` 删的也只是副本, 宿主原文件安全。真实事故: write_file 写的是真
    HOME, execute_shell 沙盒把 HOME 换成临时目录 → `python3 ~/sum_demo.py`
    file not found。

    边界: 只镜像被**引用到**的路径 (引用目录→整目录有界拷); 裸 ~ 不动;
    符号链接跳过; 总量 32MB/500 文件封顶。与既有的"沙盒成功后导出到
    ~/Desktop"互补: 双向都是拷贝, 原宿主文件不被沙盒写操作触碰。
    """
    notes: List[str] = []
    refs = _extract_home_refs(scan_text or "")
    if not refs:
        return notes
    real_home = os.path.expanduser("~")
    # files 从 0 起算 (2026-10-21 真机: 误用上限值初始化 → 目录镜像首个文件
    # 撞 `>= 上限` 恒真假截断, 目录引用 0 个文件被镜像)。
    budget = {"bytes": _MIRROR_MAX_TOTAL_BYTES, "files": 0}
    manifest: List[str] = []
    for ref in refs:
        src = _mirror_host_path(ref)
        if not src:
            continue  # 裸 ~ 不镜像
        if not os.path.lexists(src):
            continue  # 宿主也没有 → 保持原行为 (报错 + 既有宿主路径 hint)
        sub_rel = os.path.relpath(src, real_home)
        dst = restricted_home / sub_rel
        if dst.exists() and not incremental:
            continue
        if dst.exists() and incremental:
            # 会话复用的增量同步 (宿主视角): 逐文件 mtime/size 比对,
            # 相同 → 命中零拷贝; 沙盒里被改动/删除的镜像内容以宿主为准
            # 回写 (与一次性沙盒"每条命令见宿主版本"语义一致)。
            try:
                if os.path.isdir(src) and not os.path.islink(src):
                    _new = _upd = _hit = 0
                    for root, dirs, files in os.walk(src, followlinks=False):
                        depth = root[len(src):].count(os.sep)
                        if depth >= _MIRROR_MAX_DEPTH:
                            dirs[:] = []
                            continue
                        dirs[:] = [d for d in dirs if d not in _MIRROR_SKIP_DIRS]
                        rel_root = os.path.relpath(root, real_home)
                        for f in files:
                            if budget["files"] >= _MIRROR_MAX_FILES:
                                break
                            _sf = os.path.join(root, f)
                            _df = restricted_home / rel_root / f
                            _hs = os.lstat(_sf)
                            if stat.S_ISLNK(_hs.st_mode) or not stat.S_ISREG(_hs.st_mode):
                                continue
                            if _df.is_file():
                                _ds = _df.stat()
                                if _hs.st_size == _ds.st_size and \
                                        _hs.st_mtime_ns == _ds.st_mtime_ns:
                                    _hit += 1
                                    continue
                                _copy_file_bounded(_sf, str(_df), budget,
                                                   preserve_mtime=True)
                                _upd += 1
                            else:
                                _copy_file_bounded(_sf, str(_df), budget,
                                                   preserve_mtime=True)
                                _new += 1
                        if budget["files"] >= _MIRROR_MAX_FILES:
                            notes.append(f"镜像截断: 达到 {_MIRROR_MAX_FILES} 文件上限")
                            break
                    notes.append(
                        f"会话镜像增量同步 {ref}: 新拷 {_new}, 更新 {_upd}, 命中 {_hit}")
                else:
                    _hs = os.lstat(src)
                    _ds = dst.stat()
                    if _hs.st_size == _ds.st_size and _hs.st_mtime_ns == _ds.st_mtime_ns:
                        notes.append(f"会话镜像命中 {ref} (零拷贝)")
                    else:
                        _copy_file_bounded(src, str(dst), budget, preserve_mtime=True)
                        notes.append(f"会话镜像增量更新 {ref} → 宿主当前版本")
            except Exception as e:
                logger.warning("会话镜像同步 %s 失败 (不影响执行): %s", ref, e)
            continue
        try:
            if os.path.isdir(src) and not os.path.islink(src):
                copied = skipped = 0
                for root, dirs, files in os.walk(src, followlinks=False):
                    depth = root[len(src):].count(os.sep)
                    if depth >= _MIRROR_MAX_DEPTH:
                        dirs[:] = []
                        continue
                    dirs[:] = [d for d in dirs if d not in _MIRROR_SKIP_DIRS]
                    rel_root = os.path.relpath(root, real_home)
                    for f in files:
                        if budget["files"] >= _MIRROR_MAX_FILES:
                            notes.append(f"镜像截断: 达到 {_MIRROR_MAX_FILES} 文件上限")
                            break
                        ok = _copy_file_bounded(
                            os.path.join(root, f),
                            str(restricted_home / rel_root / f), budget,
                            preserve_mtime=True)
                        if ok is None:
                            skipped += 1
                        elif ok:
                            manifest.append(os.path.relpath(
                                restricted_home / rel_root / f, restricted_home))
                            copied += 1
                    if budget["files"] >= _MIRROR_MAX_FILES:
                        break
                if copied:
                    notes.append(
                        f"已镜像目录 {ref} → 沙盒 ({copied} 个文件"
                        + (f", 跳过 {skipped} 个符号链接" if skipped else "")
                        + "); 执行期改动留在沙盒, 不会写回宿主")
                elif skipped:
                    notes.append(f"{ref} 下全是符号链接, 未镜像")
            else:
                ok = _copy_file_bounded(src, str(dst), budget, preserve_mtime=True)
                if ok is None:
                    notes.append(f"{ref} 是符号链接, 已跳过 (避免穿透沙盒)")
                elif ok:
                    manifest.append(sub_rel)
                    notes.append(
                        f"已镜像宿主文件 {ref} → 沙盒; 执行期改动留在沙盒, 不会写回宿主")
                else:
                    notes.append(f"{ref} 超出镜像预算 (32MB), 未镜像 — 请用绝对路径 + mode=local")
        except Exception as e:  # 镜像失败绝不阻塞执行
            logger.warning("沙盒镜像 %s 失败: %s", ref, e)
            notes.append(f"{ref} 镜像失败: {e}")
    # 落清单: execute_shell 的"成功后导出到 ~/Desktop"要跳过这些文件,
    # 否则沙盒里被改动过的副本会导出覆盖宿主原文件 (镜像≠写回)。
    if manifest:
        try:
            mf = restricted_home / ".mirror_manifest.json"
            prev: List[str] = []
            if mf.exists():
                prev = json.loads(mf.read_text() or "[]")
            merged = sorted(set(prev) | set(manifest))
            mf.write_text(json.dumps(merged))
        except Exception as e:
            logger.warning("镜像清单写失败 (不影响执行): %s", e)
    if notes:
        logger.info("沙盒 home 镜像: %s", "; ".join(notes))
    return notes


class SandboxExecutor:
    """沙盒执行器"""
    
    def __init__(self, security_level: SecurityLevel = SecurityLevel.LEVEL_1, 
                 cleanup_interval: int = 3600, max_file_age: int = 86400):
        """初始化沙盒执行器
        
        Args:
            security_level: 安全级别
            cleanup_interval: 自动清理间隔（秒）
            max_file_age: 文件最大存活时间（秒）
        """
        self.security_level = security_level
        self.active_sandboxes: Dict[str, Dict[str, Any]] = {}
        self.sandbox_dir = Path(tempfile.gettempdir()) / "agent_sandbox"
        self.sandbox_dir.mkdir(exist_ok=True)
        
        # 文件跟踪
        self.tracked_files: Dict[str, List[Path]] = {}
        self.cleanup_interval = cleanup_interval
        self.max_file_age = max_file_age
        
        # 后台清理任务
        self._cleanup_task: Optional[asyncio.Task] = None
        self._running = False
        
        logger.info(f"SandboxExecutor 初始化完成，安全级别: {security_level.value}")

    # ── 越界写审计/拦截 (2026-11-12: 坑 B 终端-bench 05 沙盒写越界) ──

    def _record_oob_trash(self, sandbox_id: str, target: str, action: str) -> None:
        """记录越界写入到 .sandbox_trash/{sandbox_id}.jsonl。"""
        trash_dir = self.sandbox_dir / ".sandbox_trash"
        trash_dir.mkdir(parents=True, exist_ok=True)
        trash_file = trash_dir / f"{sandbox_id}.jsonl"
        record = json.dumps(
            {"target": target, "action": action, "ts": time.time()}
        ) + "\n"
        with open(trash_file, "a", encoding="utf-8") as f:
            f.write(record)

    def _screen_sandbox_oob_writes(
        self, command: str, runtime: str, sandbox_id: str
    ) -> list[str]:
        """审计/拦截沙盒越界写入。

        返回被审计(进入 trash)的目标路径列表。block 模式下遇到越界目标
        直接抛 SecurityError。默认模式只审计不拦截 (不破坏已通过的流水线)。

        Args:
            command: shell 命令或 Python 代码文本
            runtime: "shell" 或 "python"
            sandbox_id: 沙盒 ID, 用于定位 home 和 trash 文件
        """
        home = str(self.sandbox_dir / sandbox_id)
        allowed_roots = [
            r for r in os.environ.get("XIAOLEI_SANDBOX_ALLOWED_ROOTS", "").split(os.pathsep)
            if r
        ]
        block_mode = os.environ.get("XIAOLEI_SANDBOX_OOB_BLOCK", "").strip().lower() in (
            "1", "true", "yes", "on"
        )

        if runtime == "shell":
            targets = _extract_shell_write_targets(command)
        elif runtime == "python":
            targets = _extract_python_write_targets(command)
        else:
            targets = []

        trash_targets: list[str] = []
        for target in targets:
            classification = _classify_sandbox_write_target(
                target, home, allowed_roots, block_mode
            )
            if classification == "block":
                self._record_oob_trash(sandbox_id, target, "block")
                raise SecurityError(f"沙盒越界写入被拦截: {target}")
            elif classification == "trash":
                trash_targets.append(target)
                self._record_oob_trash(sandbox_id, target, "trash")

        return trash_targets

    async def start_cleanup_task(self):
        """启动后台定期清理任务"""
        if self._cleanup_task is not None and not self._cleanup_task.done():
            logger.warning("清理任务已在运行")
            return
        
        self._running = True
        self._cleanup_task = asyncio.create_task(self._periodic_cleanup())
        logger.info("后台清理任务已启动")
    
    async def stop_cleanup_task(self):
        """停止后台定期清理任务"""
        self._running = False
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
        logger.info("后台清理任务已停止")
    
    async def _periodic_cleanup(self):
        """定期清理旧文件"""
        while self._running:
            try:
                await asyncio.sleep(self.cleanup_interval)
                await self.cleanup_old_files()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"定期清理任务异常: {e}")
    
    async def cleanup_old_files(self):
        """清理旧文件"""
        try:
            current_time = time.time()
            cleaned_count = 0
            
            for item in self.sandbox_dir.iterdir():
                try:
                    file_age = current_time - item.stat().st_mtime
                    if file_age > self.max_file_age:
                        if item.is_file():
                            item.unlink()
                        elif item.is_dir():
                            import shutil
                            shutil.rmtree(item, ignore_errors=True)
                        cleaned_count += 1
                except Exception as e:
                    logger.warning(f"清理旧文件失败 {item}: {e}")
            
            if cleaned_count > 0:
                logger.info(f"清理了 {cleaned_count} 个旧文件/目录")
        
        except Exception as e:
            logger.error(f"清理旧文件异常: {e}")
    
    def cleanup_all(self):
        """清理所有沙盒文件（慎用）"""
        try:
            import shutil
            if self.sandbox_dir.exists():
                shutil.rmtree(self.sandbox_dir, ignore_errors=True)
                self.sandbox_dir.mkdir(exist_ok=True)
            logger.info("所有沙盒文件已清理")
        except Exception as e:
            logger.error(f"清理所有文件失败: {e}")
    
    async def execute_python(self,
                            code: str,
                            limits: Optional[ResourceLimits] = None,
                            context: Optional[Dict[str, Any]] = None,
                            session_id: str = "",
                            skip_module_check: bool = False,
                            session_bot: str = "") -> SandboxResult:
        """执行Python代码

        Args:
            code: Python代码字符串
            limits: 资源限制配置
            context: 执行上下文（变量注入）

        Returns:
            执行结果
        """
        if limits is None:
            limits = ResourceLimits()

        reused = False
        if session_id and _session_reuse_enabled():
            sandbox_id, reused = _session_acquire(session_id, "py")
        else:
            sandbox_id = f"sandbox_{uuid.uuid4().hex[:8]}"
        logger.info(f"创建Python沙盒: {sandbox_id}{' (会话复用)' if reused else ''}")

        try:
            # 1. 代码安全检查
            self._validate_python_code(code, limits, skip_module_check=skip_module_check)

            # 2. 准备执行环境
            script_path = await self._prepare_python_script(code, context, sandbox_id)

            # 3. 执行代码
            result = await self._execute_in_sandbox(
                script_path,
                limits,
                sandbox_id,
                runtime="python",
                scan_text=code,  # 扫代码里的 ~/ 引用做镜像
                session_id=session_id,
                incremental_mirror=reused,
                session_bot=session_bot,
            )
            
            # 3.5 文件写入自动导出：检测到文件写入时，在清理前复制到用户目录
            if result.status.value == "completed":
                try:
                    file_writes = detect_file_writes(code)
                    if file_writes:
                        detected_paths = extract_file_paths(code)
                        recommended = get_recommended_path(detected_paths, "")
                        await self._export_files_before_cleanup(
                            sandbox_id, recommended, result=result)
                except Exception as e:
                    logger.debug(f"文件导出跳过: {e}")
            
            return result
            
        except Exception as e:
            logger.error(f"沙盒执行失败: {e}")
            return SandboxResult(
                status=ExecutionStatus.FAILED,
                error_message=str(e),
                sandbox_id=sandbox_id
            )
        finally:
            # 4. 清理沙盒 (会话复用家跳过逐次清理 — 由 LRU 逐出/进程退出统一清)
            if not _session_in_use(session_id, sandbox_id):
                await self._cleanup_sandbox(sandbox_id)

    async def execute_shell(self,
                           command: str,
                           limits: Optional[ResourceLimits] = None,
                           session_id: str = "",
                           background: bool = False) -> SandboxResult:
        """执行Shell命令

        Args:
            command: Shell命令
            limits: 资源限制
            session_id: 会话ID（用于会话级沙盒复用）
            background: 是否后台运行（立即返回，进程在沙盒内继续，输出写入 spill 文件，
                稍后用 wait_shell(task_id=...) 查/等/停）。后台模式下沙盒目录不立即清理，
                由 reaper 收终态后按周期清理。

        Returns:
            执行结果
        """
        if limits is None:
            limits = ResourceLimits()

        # ── 后台模式：不等待完成，输出写入 spill，注册进 reaper ──
        if background:
            return await self._execute_shell_background(command, limits, session_id)

        reused = False
        if session_id and _session_reuse_enabled():
            sandbox_id, reused = _session_acquire(session_id, "sh")
        else:
            sandbox_id = f"sandbox_sh_{uuid.uuid4().hex[:8]}"
        logger.info(f"创建Shell沙盒: {sandbox_id}{' (会话复用)' if reused else ''}")

        try:
            result = await self._execute_in_sandbox(
                command,
                limits,
                sandbox_id,
                runtime="shell",
                shell=True,
                scan_text=command,  # 扫命令里的 ~/ 引用做镜像
                session_id=session_id,
                incremental_mirror=reused
            )
            
            # Shell命令也可能创建文件，清理前导出
            if result.status.value == "completed":
                try:
                    sandbox_home = self.sandbox_dir / sandbox_id
                    if sandbox_home.exists():
                        # 2026-10-21: 镜像进来的宿主文件不导出 — 导出会拿沙盒里
                        # 被改动过的副本覆盖宿主原文件 (镜像≠写回)。
                        _mirrored: set = set()
                        _mf = sandbox_home / ".mirror_manifest.json"
                        if _mf.exists():
                            try:
                                _mirrored = set(json.loads(_mf.read_text() or "[]"))
                            except Exception:
                                _mirrored = set()
                        # 确认门② (2026-10-22): 先收集候选, 单次执行只确认一次
                        _to_export = [
                            item for item in sandbox_home.rglob("*")
                            if item.is_file() and not item.name.startswith(".")
                            and not (_mirrored and str(item.relative_to(sandbox_home)) in _mirrored)
                        ]
                        if _to_export:
                            # 会话复用家: 名字+体积没变过的不再重复导出
                            _to_export, _exp_sf, _exp_state = self._skip_already_exported(
                                sandbox_home, _to_export)
                        if _to_export:
                            _names = ", ".join(i.name for i in _to_export[:3])
                            _ok = await self._export_gate_allows(
                                len(_to_export), [i.name for i in _to_export])
                            if _ok:
                                import shutil as _shutil
                                for item in _to_export:
                                    dest = os.path.expanduser(f"~/Desktop/{item.name}")
                                    try:
                                        os.makedirs(os.path.dirname(dest), exist_ok=True)
                                        _shutil.copy2(str(item), dest)
                                        logger.info(f"Shell沙盒文件已导出: {item.name} → {dest}")
                                    except Exception:
                                        pass
                                self._record_exported(_exp_sf, _exp_state, _to_export)
                                result.notes.append(
                                    f"已导出 {len(_to_export)} 个沙盒产物 → ~/Desktop "
                                    f"({_names}{'…' if len(_to_export) > 3 else ''})")
                            else:
                                result.notes.append(
                                    "沙盒产物未导出到桌面 (导出被禁用或用户拒绝)；"
                                    "沙盒销毁后产物不复存在")
                except Exception:
                    pass
            
            return result
            
        except Exception as e:
            logger.error(f"Shell沙盒执行失败: {e}")
            return SandboxResult(
                status=ExecutionStatus.FAILED,
                error_message=str(e),
                sandbox_id=sandbox_id
            )
        finally:
            # 会话复用家跳过逐次清理 (产物留存, 由 LRU 逐出/退出统一清)
            if not _session_in_use(session_id, sandbox_id):
                await self._cleanup_sandbox(sandbox_id)

    async def _execute_shell_background(self, command: str,
                                         limits: ResourceLimits,
                                         session_id: str) -> SandboxResult:
        """后台执行Shell命令（2026-12-20，沙盒路径 auto-background）。

        与前台模式共享沙盒目录创建 + home 镜像 + 环境变量逻辑；不同点：
        - 进程用 subprocess.Popen (cwd=sandbox_dir)，stdout/stderr 合并进 spill 文件
        - 注册进 background_shell reaper（进程级 daemon，独立于 asyncio loop）
        - 沙盒目录不立即清理（后台进程需要 cwd），交由定期清理 / 进程退出后处理
        - 返回 status=RUNNING + task_id/spill_path/pid，供 wait_shell 查/等/停
        """
        reused = False
        if session_id and _session_reuse_enabled():
            sandbox_id, reused = _session_acquire(session_id, "sh")
        else:
            sandbox_id = f"sandbox_sh_{uuid.uuid4().hex[:8]}"
        logger.info(f"创建Shell后台沙盒: {sandbox_id}{' (会话复用)' if reused else ''}")

        try:
            # 1. 准备沙盒家目录（与前台模式同源）
            restricted_home = self.sandbox_dir / sandbox_id
            restricted_home.mkdir(exist_ok=True)
            (restricted_home / "Desktop").mkdir(exist_ok=True)
            self._track_file(sandbox_id, restricted_home)

            # 2. home 引用镜像（扫描命令里的 ~/ 路径）
            _mirror_notes: List[str] = []
            try:
                _mirror_notes = _mirror_host_refs_into_sandbox(
                    command, restricted_home, incremental=reused)
            except Exception as _me:
                logger.warning("后台沙盒镜像扫描异常 (继续执行): %s", _me)
                _mirror_notes = [f"镜像步骤异常: {_me}"]

            # 3. 环境变量（与前台模式同源）
            env = os.environ.copy()
            env["PYTHONPATH"] = ""
            env["PATH"] = sandbox_path()
            if session_id:
                env["XIAOLEI_SESSION_ID"] = session_id
            env["HOME"] = str(restricted_home)

            # 4. 启动后台进程（cwd=sandbox_dir，stdout/stderr 合并进 spill 文件）
            from core.multi_agent_v2.tools import background_shell as _bg
            rec = _bg.spawn_detached(command, session_id=session_id, cwd=str(restricted_home))

            # 5. 不清理沙盒（后台进程需 cwd 作为工作目录）；由 reaper 收终态后，
            #    目录留给定期清理 (_periodic_cleanup) 或进程退出时统一处理

            _cmd_preview = command.strip()[:100] + ("..." if len(command.strip()) > 100 else "")
            return SandboxResult(
                status=ExecutionStatus.RUNNING,
                stdout="",
                stderr="",
                exit_code=-1,
                execution_time=0.0,
                error_message=(
                    f"◆ execute_shell · command={_cmd_preview}\n"
                    f"[沙盒] 已转入后台运行（sandbox_id={sandbox_id}, task_id={rec['task_id']}, pid={rec['pid']}）\n"
                    f"进程在后台继续，cwd={restricted_home}\n"
                    f"输出持续写入 {rec['spill_path']}\n"
                    f"用 wait_shell(task_id=\"{rec['task_id']}\") 查进度/等完成；\n"
                    f"不用了 wait_shell(task_id=\"{rec['task_id']}\", cancel=true) 停止。\n"
                    f"⚠️ 沙盒是隔离环境（cwd={restricted_home}，HOME 重定向）"
                ),
                sandbox_id=sandbox_id,
                background=True,
                task_id=rec["task_id"],
                spill_path=rec["spill_path"],
                pid=rec["pid"],
                notes=_mirror_notes,
            )

        except Exception as e:
            logger.error(f"Shell后台沙盒启动失败: {e}")
            return SandboxResult(
                status=ExecutionStatus.FAILED,
                error_message=str(e),
                sandbox_id=sandbox_id,
            )

    def _validate_python_code(self, code: str, limits: ResourceLimits,
                               skip_module_check: bool = False):
        """验证Python代码安全性

        Args:
            code: Python代码
            limits: 资源限制
            skip_module_check: 是否跳过模块导入检查（用户确认后使用）
        """
        # ── 检测 JavaScript 代码误入 execute_python ──
        js_indicators = [
            "function ", "function(", "var ", "let ", "const ",
            "document.", "window.", "console.log", "=> {",
            "addEventListener", "getElementById", "querySelector",
            "innerHTML", "textContent", "onclick",
            "export default", "export const", "import {",
        ]
        code_stripped = code.strip()
        # 排除注释行
        code_lines = [l for l in code_stripped.split("\n") if l.strip() and not l.strip().startswith("#")]
        code_no_comments = "\n".join(code_lines)
        js_score = sum(1 for ind in js_indicators if ind in code_no_comments)
        if js_score >= 2:
            raise SecurityError(
                "检测到 JavaScript 代码。execute_python 只能执行 Python 代码。\n"
                "如果要创建 HTML/游戏/文件，请使用 write_file 工具。\n"
                f"检测到的 JS 特征: {[ind for ind in js_indicators if ind in code_no_comments][:3]}"
            )

        # 检查禁止的模块导入（可跳过——用户已确认）
        if not skip_module_check:
            for module in limits.forbidden_modules:
                if f"import {module}" in code or f"from {module}" in code:
                    raise SecurityError(f"禁止导入模块: {module}")

            # 检查 subprocess 调用（防止绕过 ShellGuard）
            dangerous_imports = ["subprocess", "os.system", "os.popen", "popen"]
            for dangerous in dangerous_imports:
                if dangerous in code:
                    raise SecurityError(f"禁止使用: {dangerous}（请使用 execute_shell 工具）")

        # 检查危险函数调用
        dangerous_functions = ["eval(", "exec(", "__import__(", "compile("]
        for func in dangerous_functions:
            if func in code:
                raise SecurityError(f"禁止使用函数: {func}")

        # 检查代码长度
        if len(code) > 10000:
            raise SecurityError("代码过长（最大10000字符）")

    def check_forbidden_modules(self, code: str, limits: ResourceLimits) -> List[str]:
        """检测代码中使用了哪些被禁止的模块（不抛出异常）

        Args:
            code: Python代码
            limits: 资源限制配置

        Returns:
            被禁止的模块名列表（空列表表示没有使用禁止模块）
        """
        import re
        forbidden_found = []
        for module in limits.forbidden_modules:
            if re.search(rf'(?:import\s+{re.escape(module)}\s|from\s+{re.escape(module)}\s)', code):
                forbidden_found.append(module)
        return forbidden_found
    
    def _track_file(self, sandbox_id: str, file_path: Path):
        """跟踪创建的文件
        
        Args:
            sandbox_id: 沙盒ID
            file_path: 文件路径
        """
        if sandbox_id not in self.tracked_files:
            self.tracked_files[sandbox_id] = []
        self.tracked_files[sandbox_id].append(file_path)
    
    async def _prepare_python_script(self, 
                                    code: str,
                                    context: Optional[Dict[str, Any]],
                                    sandbox_id: str) -> Path:
        """准备Python脚本
        
        Args:
            code: 原始代码
            context: 上下文字典
            sandbox_id: 沙盒ID
            
        Returns:
            脚本路径
        """
        script_path = self.sandbox_dir / f"{sandbox_id}.py"
        
        # 跟踪文件
        self._track_file(sandbox_id, script_path)
        
        # 构建安全的执行包装器
        wrapper_lines = [
            "import sys",
            "import json",
            "",
            "# 禁用字节码缓存",
            "sys.dont_write_bytecode = True",
            "",
            "# 注入上下文变量"
        ]
        
        if context:
            for key, value in context.items():
                # 只允许基本类型
                if isinstance(value, (str, int, float, bool, list, dict)):
                    # 使用json.dumps安全序列化
                    serialized = json.dumps(value, ensure_ascii=False)
                    wrapper_lines.append(f"{key} = {serialized}")
        
        wrapper_lines.append("")
        wrapper_lines.append("# 执行用户代码")
        wrapper_lines.append("try:")
        
        # 缩进用户代码
        for line in code.split('\n'):
            wrapper_lines.append(f"    {line}")
        
        wrapper_lines.append("except Exception as e:")
        wrapper_lines.append('    print(f"ERROR: {e}", file=sys.stderr)')
        wrapper_lines.append("    sys.exit(1)")
        wrapper_lines.append("")
        
        wrapper_code = '\n'.join(wrapper_lines)
        
        with open(script_path, 'w', encoding='utf-8') as f:
            f.write(wrapper_code)
        
        return script_path
    
    async def _execute_in_sandbox(self,
                                 target,
                                 limits: ResourceLimits,
                                 sandbox_id: str,
                                 runtime: str = "python",
                                 shell: bool = False,
                                 scan_text: str = "",
                                 session_id: str = "",
                                 incremental_mirror: bool = False,
                                 session_bot: str = "") -> SandboxResult:
        """在沙盒中执行
        
        Args:
            target: 执行目标（文件路径或命令）
            limits: 资源限制
            sandbox_id: 沙盒ID
            runtime: 运行时类型
            shell: 是否使用shell
            scan_text: 供 ~/ 引用镜像扫描的原始文本 (shell=命令, python=代码)
            
        Returns:
            执行结果
        """
        start_time = time.time()
        
        # 构建命令
        if runtime == "python":
            cmd = [sys.executable, str(target)]
        elif runtime == "node":
            cmd = ["node", str(target)]
        elif runtime == "shell":
            # shell 命令走 /bin/sh -c：支持 pipe/分号/引号/重定向。
            # 旧实现把整条命令字符串当 argv[0] 再空格 split——引号参数被切碎、
            # `|`/`;` 变成文件名，导致 execute_shell 对复合命令必挂。
            cmd = ["/bin/sh", "-c", target]
        else:
            raise ValueError(f"不支持的运行时: {runtime}")
        
        # 设置环境变量限制
        env = os.environ.copy()
        env["PYTHONPATH"] = ""  # 清空Python路径
        env["PATH"] = sandbox_path()  # 沙盒 PATH: 解释器目录 + 宿主 PATH + 兜底
        # B1 2026-10-30: 注入会话/bot 标识，js_workflow 子进程懒读
        # （XIAOLEI_SESSION_ID / XIAOLEI_SESSION_BOT → 快照按 bot 分工作区）
        if session_id:
            env["XIAOLEI_SESSION_ID"] = session_id
        if session_bot:
            env["XIAOLEI_SESSION_BOT"] = session_bot
        
        # 如果没有允许的路径，设置受限的家目录
        restricted_home = None
        _mirror_notes: List[str] = []
        if not limits.allowed_paths:
            restricted_home = self.sandbox_dir / sandbox_id
            restricted_home.mkdir(exist_ok=True)
            (restricted_home / "Desktop").mkdir(exist_ok=True)  # ponytail: LLM代码常写 ~/Desktop/
            self._track_file(sandbox_id, restricted_home)
            env["HOME"] = str(restricted_home)
            # 2026-10-21: 命令/代码引用的宿主 ~/路径 → 有界镜像进沙盒。
            # 权衡取舍见 _mirror_host_refs_into_sandbox 模块注释 (拷贝不翻译,
            # 写操作不落宿主); 镜像失败绝不阻塞执行。
            try:
                _mirror_notes = _mirror_host_refs_into_sandbox(
                    scan_text, restricted_home, incremental=incremental_mirror)
            except Exception as _me:
                logger.warning("沙盒镜像扫描异常 (继续执行): %s", _me)
                _mirror_notes = [f"镜像步骤异常: {_me}"]
        
        try:
            # 执行进程
            process = await asyncio.create_subprocess_exec(
                *cmd if isinstance(cmd, list) else cmd.split(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                # 2026-10-23 泄漏修复: 受限沙盒的 cwd 必须是沙盒家 (旧行为
                # cwd=父目录 /tmp/agent_sandbox → 相对路径产物落父目录:
                # 导出扫描看不见 + cleanup 不清理 + 多次执行互相泄漏)。
                # allowed_paths 模式 (无 HOME 重定向) 保持原 cwd 语义。
                cwd=str(restricted_home) if restricted_home else str(self.sandbox_dir),
                preexec_fn=os.setsid if hasattr(os, 'setsid') else None
            )
            
            # 注册到活跃沙盒
            self.active_sandboxes[sandbox_id] = {
                "process": process,
                "start_time": start_time,
                "limits": limits
            }
            
            # 等待执行完成（带超时）
            # 2026-11-15: 从 `communicate()` 改成**流式收集**。`communicate()` 是一次性
            # 收齐, 超时被取消时已读的字节直接丢 → 真机实测: 沙盒超时回来的 stdout 是空,
            # 模型看不到"它其实已经产出到 50%"。改成边跑边收, 超时杀进程树后把残留读完。
            _cap_bytes = max(1, int(limits.max_output_size_kb)) * 1024
            _out_buf: bytearray = bytearray()
            _err_buf: bytearray = bytearray()

            async def _pump(stream, sink: bytearray) -> None:
                try:
                    while True:
                        chunk = await stream.read(65536)
                        if not chunk:
                            return
                        if not isinstance(chunk, (bytes, bytearray)):
                            return
                        _room = _cap_bytes - len(sink)
                        if _room > 0:
                            sink.extend(chunk[:_room])
                except Exception:
                    return

            _readers = [
                asyncio.create_task(_pump(process.stdout, _out_buf)),
                asyncio.create_task(_pump(process.stderr, _err_buf)),
            ]
            _timed_out = False
            try:
                await asyncio.wait_for(process.wait(), timeout=limits.timeout)
            except asyncio.TimeoutError:
                _timed_out = True
                # 超时处理：先杀进程树（不再只杀 /bin/sh 父进程）
                try:
                    await self._kill_process_tree(process.pid)
                except Exception:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except Exception:
                    pass
            finally:
                # 进程已退出/被杀 → 管道 EOF, reader 自然收尾; 有界等它把残留字节收净。
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*_readers, return_exceptions=True), timeout=1.0)
                except Exception:
                    for _t in _readers:
                        try:
                            _t.cancel()
                        except Exception:
                            pass

            _stdout_b = bytes(_out_buf)
            _stderr_b = bytes(_err_buf)
            execution_time = time.time() - start_time
            stdout_str = _stdout_b.decode('utf-8', errors='ignore')
            stderr_str = _stderr_b.decode('utf-8', errors='ignore')

            if _timed_out:
                _po_size = len(_stdout_b) + len(_stderr_b)
                return SandboxResult(
                    status=ExecutionStatus.TIMEOUT,
                    stdout=stdout_str,
                    stderr=stderr_str,
                    exit_code=-1,
                    execution_time=execution_time,
                    error_message=(
                        f"执行超时（{limits.timeout}秒）"
                        + (f"，已产出 {_po_size} 字节 (如仍需继续请加大 timeout 重发)" if _po_size > 0 else "")
                    ),
                    sandbox_id=sandbox_id,
                    notes=_mirror_notes,
                )

            # 判断状态
            if process.returncode == 0:
                status = ExecutionStatus.COMPLETED
            else:
                status = ExecutionStatus.FAILED

            return SandboxResult(
                status=status,
                stdout=stdout_str,
                stderr=stderr_str,
                exit_code=process.returncode,
                execution_time=execution_time,
                sandbox_id=sandbox_id,
                notes=_mirror_notes,
            )
        
        except Exception as e:
            logger.error(f"沙盒执行异常: {e}")
            return SandboxResult(
                status=ExecutionStatus.FAILED,
                error_message=str(e),
                sandbox_id=sandbox_id,
                notes=_mirror_notes,
            )
    
    @staticmethod
    def _skip_already_exported(sandbox_home: Path, candidates: List[Path]):
        """会话复用家: 名字+体积没变过的产物不重复导出 (状态存家里的隐藏文件)。
        一次性沙盒家为空状态 → 无过滤, 行为不变。不追 mtime (每次写都变)。"""
        _sf = sandbox_home / "._exported_state.json"
        _state: dict = {}
        if _sf.exists():
            try:
                _state = json.loads(_sf.read_text() or "{}")
            except Exception:
                _state = {}
        remaining = []
        for p in candidates:
            try:
                _total = p.stat().st_size
            except OSError:
                continue
            if _state.get(p.name) == _total:
                continue
            remaining.append(p)
        return remaining, _sf, _state

    @staticmethod
    def _record_exported(state_file: Path, state: dict, exported: List[Path]) -> None:
        try:
            for p in exported:
                try:
                    state[p.name] = p.stat().st_size
                except OSError:
                    continue
            state_file.write_text(json.dumps(state))
        except Exception:
            pass

    async def _export_gate_allows(self, n_files: int, sample_names) -> bool:
        """确认门② (2026-10-22, 用户拍板"出墙靠确认"): 沙盒产物出墙到 ~/Desktop
        前确认；单次执行只问一次。

        - XIAOLEI_SANDBOX_EXPORT=off → 不导出 (硬开关)
        - 无人值守 (无确认回调) → 放行 (沿用 unaskable→allow 既有语义;
          导出非破坏性: 只写新文件, 镜像清单挡覆盖宿主原文件, 且无人值守
          阻断导出 = 沙盒销毁后产物全部丢失)
        - 交互会话 → 权限服务弹窗; 会话授权缓存 → 每进程至多问一次
        - 确认通道自身异常 → 放行 (导出是 best-effort, 不拦主流程)
        """
        if str(os.environ.get("XIAOLEI_SANDBOX_EXPORT", "")).strip().lower() == "off":
            return False
        try:
            from core.services.permission_service import (
                PermissionType, get_permission_service)
            svc = get_permission_service()
            names = ", ".join(list(sample_names)[:3]) + ("…" if n_files > 3 else "")
            return bool(await svc.request_permission(
                PermissionType.SANDBOX_EXPORT,
                target="~/Desktop",
                reason=f"将沙盒产物导出到桌面: {n_files} 个文件 ({names})",
                unaskable_policy="allow"))
        except Exception as e:
            logger.warning(f"导出确认通道异常, 按既有语义放行: {e}")
            return True

    async def _export_files_before_cleanup(self, sandbox_id: str, recommended_path: str,
                                           result: Optional["SandboxResult"] = None):
        """清理前将沙盒中创建的文件导出到用户目录

        Args:
            sandbox_id: 沙盒ID
            recommended_path: 推荐的导出路径（如 ~/Desktop/game.html）
            result: 沙盒结果 (确认门② 拒绝时附 notes 说明, 可为 None)
        """
        import shutil as _shutil

        sandbox_home = self.sandbox_dir / sandbox_id
        if not sandbox_home.exists():
            return

        # 确认门②: 先收集候选, 单次确认 (确认/拒绝/开关都只算一次)
        _candidates = [
            item for item in sandbox_home.rglob("*")
            if item.is_file() and not item.name.startswith(".")
            and item.name != "sandbox_script.py"
        ]
        if not _candidates:
            return
        # 会话复用家: 名字+体积没变过的产物不重复导出 (一次性家状态恒空, 无影响)
        _candidates, _exp_sf, _exp_state = self._skip_already_exported(
            sandbox_home, _candidates)
        if not _candidates:
            return
        if not await self._export_gate_allows(
                len(_candidates), [p.name for p in _candidates]):
            if result is not None:
                result.notes.append(
                    "沙盒产物未导出 (导出被禁用或用户拒绝)；沙盒销毁后产物不复存在")
            return

        # 展开用户路径
        dest_dir = os.path.expanduser(os.path.dirname(recommended_path)) if recommended_path else ""
        dest_name = os.path.basename(recommended_path) if recommended_path else ""

        exported = 0
        _exported_paths: List[Path] = []
        for item in _candidates:
                if dest_dir and dest_name:
                    # 导出到推荐路径
                    dest_path = os.path.join(dest_dir, dest_name)
                else:
                    # 无推荐路径时，导出到 ~/Desktop/
                    dest_path = os.path.expanduser(f"~/Desktop/{item.name}")
                
                try:
                    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                    _shutil.copy2(str(item), dest_path)
                    _exported_paths.append(item)
                    logger.info(f"沙盒文件已导出: {item.name} → {dest_path}")
                    exported += 1
                except Exception as e:
                    logger.warning(f"导出文件失败 {item.name}: {e}")
        
        if exported:
            logger.info(f"共导出 {exported} 个文件到 {dest_dir or '~/Desktop/'}")
            self._record_exported(_exp_sf, _exp_state, _exported_paths)
            if result is not None:
                result.notes.append(f"已导出 {exported} 个沙盒产物 → {dest_dir or '~/Desktop/'}")
    
    async def _cleanup_sandbox(self, sandbox_id: str):
        """清理沙盒
        
        Args:
            sandbox_id: 沙盒ID
        """
        try:
            # 1. 从活跃列表移除
            if sandbox_id in self.active_sandboxes:
                # 确保进程被终止
                sandbox_info = self.active_sandboxes[sandbox_id]
                process = sandbox_info.get("process")
                if process:
                    try:
                        # asyncio.subprocess.Process 有 returncode 属性
                        if hasattr(process, 'returncode') and process.returncode is None:
                            # 进程还在运行，尝试终止
                            if hasattr(os, 'setsid'):
                                try:
                                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                                except ProcessLookupError:
                                    process.kill()
                            else:
                                process.kill()
                            # 等待进程真正结束
                            await process.wait()
                    except Exception as e:
                        logger.warning(f"终止进程失败: {e}")
                del self.active_sandboxes[sandbox_id]
            
            # 2. 清理跟踪的文件
            if sandbox_id in self.tracked_files:
                for file_path in self.tracked_files[sandbox_id]:
                    try:
                        if file_path.exists():
                            if file_path.is_file():
                                file_path.unlink()
                            elif file_path.is_dir():
                                import shutil
                                shutil.rmtree(file_path, ignore_errors=True)
                        logger.debug(f"已清理跟踪文件: {file_path}")
                    except Exception as e:
                        logger.warning(f"清理跟踪文件失败 {file_path}: {e}")
                del self.tracked_files[sandbox_id]
            
            # 3. 清理模式匹配的文件（双重保险）
            sandbox_files = list(self.sandbox_dir.glob(f"{sandbox_id}*"))
            for file in sandbox_files:
                try:
                    if file.exists():
                        if file.is_file():
                            file.unlink()
                        elif file.is_dir():
                            import shutil
                            shutil.rmtree(file, ignore_errors=True)
                        logger.debug(f"已清理模式匹配文件: {file}")
                except Exception as e:
                    logger.warning(f"清理模式匹配文件失败 {file}: {e}")
            
            logger.debug(f"沙盒清理完成: {sandbox_id}")
            
        except Exception as e:
            logger.error(f"沙盒清理失败: {e}")
    
    async def kill_sandbox(self, sandbox_id: str):
        """强制终止沙盒
        
        Args:
            sandbox_id: 沙盒ID
        """
        if sandbox_id in self.active_sandboxes:
            sandbox_info = self.active_sandboxes[sandbox_id]
            process = sandbox_info["process"]
            
            try:
                # 发送SIGTERM
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
                await asyncio.sleep(1)
                
                # 如果还在运行，发送SIGKILL
                if hasattr(process, 'returncode') and process.returncode is None:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                
                logger.info(f"沙盒已终止: {sandbox_id}")
                
            except Exception as e:
                logger.error(f"终止沙盒失败: {e}")
            finally:
                await self._cleanup_sandbox(sandbox_id)

    @staticmethod
    async def _kill_process_tree(pid: int) -> None:
        """终止进程及其所有子进程（用进程组杀，防孤儿泄漏）。

        2026-11-09 C1 修复: 原代码调用 self._kill_process_tree(pid) 但该方法是未定义属性 →
        AttributeError 被上层 except 吞掉 → 只 process.kill() 杀掉 /bin/sh 父进程，孙进程
        (curl/wget/python 等) 成为孤儿继续持 pipe write end，导致 process.communicate()
        永久阻塞、超时分支实际上也没清干净。

        复用本类 kill_sandbox 内的 killpg SIGKILL 实现模式，带 hasattr 平台守卫。
        因为是同步信号操作放 async def 里只是为了签名统一（方便 in-place await）。
        """
        try:
            if hasattr(os, 'setsid'):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except ProcessLookupError:
                    # 进程已经退出或不在同一进程组
                    pass
            else:
                os.kill(pid, signal.SIGKILL)
            # 等待进程真正退出, 防止 zombie
            import asyncio as _asyncio
            try:
                await _asyncio.wait_for(_asyncio.to_thread(os.waitpid, pid, os.WNOHANG), timeout=2.0)
            except Exception:
                pass
        except Exception as _ekt:
            logger.debug(f"_kill_process_tree({pid}) 异常: {_ekt}")

    def get_active_sandboxes(self) -> List[str]:
        """获取活跃沙盒列表"""
        return list(self.active_sandboxes.keys())
    
    def get_sandbox_info(self, sandbox_id: str) -> Optional[Dict[str, Any]]:
        """获取沙盒信息"""
        if sandbox_id in self.active_sandboxes:
            info = self.active_sandboxes[sandbox_id].copy()
            info["running_time"] = time.time() - info["start_time"]
            return info
        return None


class SecurityError(Exception):
    """安全错误"""
    pass


# 全局单例
_sandbox_executor = None


def get_sandbox_executor(security_level: SecurityLevel = SecurityLevel.LEVEL_1) -> SandboxExecutor:
    """获取沙盒执行器单例"""
    global _sandbox_executor
    if _sandbox_executor is None:
        _sandbox_executor = SandboxExecutor(security_level)
    return _sandbox_executor


# ═══════════════════════════════════════════════════════════════════
# 文件写入检测功能
# ═══════════════════════════════════════════════════════════════════

import re as _re
import ast as _ast


def detect_file_writes(code: str) -> List[Dict[str, Any]]:
    """检测代码中的文件写入操作
    
    使用常见模式正则 + 简单 AST 分析，覆盖 95% 的文件写入场景。
    
    Args:
        code: Python 代码字符串
        
    Returns:
        List[Dict]: 检测到的文件写入操作列表
        [
            {
                "type": "open_write",      # 操作类型
                "pattern": "open('file', 'w')",  # 匹配的模式
                "line": 5,                 # 行号
                "path_hint": "game.html",  # 路径提示（如果能提取到）
                "confidence": "high"       # 置信度
            },
            ...
        ]
    """
    results = []
    lines = code.split('\n')
    
    # ═══════════════════════════════════════════════════════════════
    # 1. 常见模式正则检测
    # ═══════════════════════════════════════════════════════════════
    patterns = [
        # open() 以写入模式打开
        (r'open\([^)]*["\'][wa]["\']', "open_write", "high"),
        (r'open\([^)]*mode\s*=\s*["\'][wa]["\']', "open_write", "high"),
        
        # Path 对象写入
        (r'\.write_text\(', "write_text", "high"),
        (r'\.write_bytes\(', "write_bytes", "high"),
        
        # 文件对象写入
        (r'\.write\(', "file_write", "medium"),
        
        # shutil 操作
        (r'shutil\.copy\(', "shutil_copy", "medium"),
        (r'shutil\.copy2\(', "shutil_copy", "medium"),
        (r'shutil\.copyfile\(', "shutil_copy", "medium"),
        (r'shutil\.move\(', "shutil_move", "medium"),
        
        # os 操作
        (r'os\.makedirs\(', "os_makedirs", "low"),
        (r'os\.mkdir\(', "os_mkdir", "low"),
    ]
    
    for line_num, line in enumerate(lines, 1):
        line_stripped = line.strip()
        # 跳过注释
        if line_stripped.startswith('#'):
            continue
            
        for pattern, op_type, confidence in patterns:
            if _re.search(pattern, line):
                # 尝试提取路径
                path_hint = _extract_path_from_line(line)
                results.append({
                    "type": op_type,
                    "pattern": pattern,
                    "line": line_num,
                    "path_hint": path_hint,
                    "confidence": confidence,
                    "code_line": line_stripped[:100]
                })
                break  # 每行只记录一次
    
    # ═══════════════════════════════════════════════════════════════
    # 2. 简单 AST 分析（提高准确性）
    # ═══════════════════════════════════════════════════════════════
    try:
        tree = _ast.parse(code)
        for node in _ast.walk(tree):
            if isinstance(node, _ast.Call):
                # 检查 open() 调用
                if _is_open_call(node):
                    # 检查 mode 参数
                    mode = _get_open_mode(node)
                    if mode in ('w', 'a', 'wb', 'ab', 'w+', 'a+'):
                        # 提取文件路径参数
                        path = _get_first_arg(node)
                        if path and not any(r["line"] == node.lineno for r in results):
                            results.append({
                                "type": "open_write",
                                "pattern": f"open(..., '{mode}')",
                                "line": node.lineno,
                                "path_hint": path,
                                "confidence": "high",
                                "code_line": f"open({path}, '{mode}')"
                            })
                
                # 检查 .write() 调用
                if isinstance(node.func, _ast.Attribute) and node.func.attr == "write":
                    # 检查是否是文件对象
                    if not any(r["line"] == node.lineno for r in results):
                        results.append({
                            "type": "file_write",
                            "pattern": ".write()",
                            "line": node.lineno,
                            "path_hint": None,
                            "confidence": "medium",
                            "code_line": f"file.write(...)"
                        })
    except SyntaxError:
        # 语法错误，跳过 AST 分析
        pass
    
    return results


def _extract_path_from_line(line: str) -> Optional[str]:
    """从代码行中提取文件路径"""
    # 匹配常见路径模式
    path_patterns = [
        # open('path', 'w') 或 open("path", "w")
        r'open\(\s*["\']([^"\']+)["\']',
        # Path('path').write_text()
        r'Path\(\s*["\']([^"\']+)["\']',
        # pathlib.Path('path')
        r'pathlib\.Path\(\s*["\']([^"\']+)["\']',
        # 简单字符串路径（在文件操作上下文中）
        r'["\']([~\/][^"\']*\.[a-zA-Z]+)["\']',
        r'["\'](\.\.?\/[^"\']*\.[a-zA-Z]+)["\']',
    ]
    
    for pattern in path_patterns:
        match = _re.search(pattern, line)
        if match:
            path = match.group(1)
            # 跳过明显不是路径的字符串
            if path in ('w', 'a', 'r', 'wb', 'ab', 'rb', 'w+', 'a+'):
                continue
            return path
    
    return None


def _is_open_call(node: _ast.Call) -> bool:
    """检查是否是 open() 调用"""
    if isinstance(node.func, _ast.Name):
        return node.func.id == "open"
    return False


def _get_open_mode(node: _ast.Call) -> Optional[str]:
    """获取 open() 调用的 mode 参数"""
    # 检查位置参数
    if len(node.args) >= 2:
        mode_arg = node.args[1]
        if isinstance(mode_arg, _ast.Constant) and isinstance(mode_arg.value, str):
            return mode_arg.value
    
    # 检查关键字参数
    for keyword in node.keywords:
        if keyword.arg == "mode":
            if isinstance(keyword.value, _ast.Constant) and isinstance(keyword.value.value, str):
                return keyword.value.value
    
    return None


def _get_first_arg(node: _ast.Call) -> Optional[str]:
    """获取函数调用的第一个字符串参数"""
    if node.args:
        arg = node.args[0]
        if isinstance(arg, _ast.Constant) and isinstance(arg.value, str):
            return arg.value
        # 处理 f-string (Python 3.12+ 有 ast.JoinedStr)
        if isinstance(arg, _ast.JoinedStr):
            # 简化处理：返回 f-string 的第一个字符串部分
            for value in arg.values:
                if isinstance(value, _ast.Constant) and isinstance(value.value, str):
                    return value.value + "..."
    return None


def extract_file_paths(code: str) -> List[Dict[str, Any]]:
    """从代码中提取所有可能的文件路径
    
    Args:
        code: Python 代码字符串
        
    Returns:
        List[Dict]: 提取的路径列表
        [
            {
                "path": "game.html",
                "line": 5,
                "context": "open('game.html', 'w')"
            },
            ...
        ]
    ]
    """
    paths = []
    lines = code.split('\n')
    
    # 路径提取正则
    path_patterns = [
        # open() 第一个参数
        (r'open\(\s*["\']([^"\']+)["\']', "open"),
        # Path() 构造函数
        (r'(?:Path|pathlib\.Path)\(\s*["\']([^"\']+)["\']', "Path"),
        # shutil.copy/move 第二个参数（目标路径）
        (r'shutil\.(?:copy|copy2|copyfile|move)\(\s*[^,]+,\s*["\']([^"\']+)["\']', "shutil_target"),
    ]
    
    for line_num, line in enumerate(lines, 1):
        line_stripped = line.strip()
        if line_stripped.startswith('#'):
            continue
            
        for pattern, context in path_patterns:
            matches = _re.finditer(pattern, line)
            for match in matches:
                path = match.group(1)
                # 跳过 mode 参数
                if path in ('w', 'a', 'r', 'wb', 'ab', 'rb', 'w+', 'a+', 'x', 'xb'):
                    continue
                paths.append({
                    "path": path,
                    "line": line_num,
                    "context": context,
                    "code_line": line_stripped[:100]
                })
    
    return paths


def get_recommended_path(paths: List[Dict], task_description: str) -> str:
    """根据检测到的路径和任务描述，推荐保存路径
    
    Args:
        paths: extract_file_paths() 返回的路径列表
        task_description: 任务描述
        
    Returns:
        str: 推荐的完整保存路径（如 ~/Desktop/game.html）
    """
    import os as _os
    
    desktop = _os.path.expanduser("~/Desktop")
    
    # 如果没有检测到路径，返回默认路径
    if not paths:
        # 根据任务描述推断文件扩展名
        ext = _infer_extension(task_description)
        return f"{desktop}/output{ext}"
    
    # 选择最可能的路径（优先级：高置信度 > 短路径 > 第一个）
    best_path = None
    for p in paths:
        path = p["path"]
        # 跳过相对路径中的 .. 或 .
        if path.startswith("..") or path.startswith("."):
            continue
        if not best_path or len(path) < len(best_path):
            best_path = path
    
    if not best_path:
        best_path = paths[0]["path"]
    
    # 如果路径是相对路径，拼接桌面
    if not best_path.startswith("~") and not best_path.startswith("/"):
        if best_path.startswith("./"):
            best_path = best_path[2:]
        return f"{desktop}/{best_path}"
    
    # 展开 ~
    return _os.path.expanduser(best_path)


def _infer_extension(task_description: str) -> str:
    """根据任务描述推断文件扩展名"""
    task_lower = task_description.lower()
    
    # 游戏/网页类
    if any(kw in task_lower for kw in ["游戏", "html", "网页", "页面", "前端"]):
        return ".html"
    
    # Python 脚本
    if any(kw in task_lower for kw in ["python", "脚本", "爬虫", "自动化"]):
        return ".py"
    
    # JavaScript
    if any(kw in task_lower for kw in ["javascript", "js", "node"]):
        return ".js"
    
    # 数据文件
    if any(kw in task_lower for kw in ["数据", "json", "csv", "excel"]):
        return ".json"
    
    # 默认 HTML
    return ".html"


def format_file_writes_detected(file_writes: List[Dict], recommended_path: str) -> str:
    """格式化文件写入检测结果，用于返回给 LLM
    
    Args:
        file_writes: detect_file_writes() 返回的结果
        recommended_path: get_recommended_path() 返回的推荐路径
        
    Returns:
        str: 格式化的提示文本
    """
    if not file_writes:
        return ""
    
    lines = ["⚠️ 检测到代码包含文件写入操作：\n"]
    
    for i, fw in enumerate(file_writes, 1):
        path_hint = fw.get("path_hint", "未知文件")
        line_num = fw.get("line", "?")
        op_type = fw.get("type", "unknown")
        
        # 映射操作类型到中文
        type_map = {
            "open_write": "open() 写入",
            "write_text": "Path.write_text()",
            "write_bytes": "Path.write_bytes()",
            "file_write": ".write() 写入",
            "shutil_copy": "shutil.copy() 复制",
            "shutil_move": "shutil.move() 移动",
        }
        type_desc = type_map.get(op_type, op_type)
        
        lines.append(f"{i}. {type_desc} - 第 {line_num} 行")
        if path_hint:
            lines.append(f"   文件: {path_hint}")
    
    # 2026-10-17 缺陷1 修复: 旧文案教 LLM "询问用户 + write_file 重写" → LLM 误以为文件
    # 在真实工作目录, 后续 execute_shell/read_file 拿相对路径找不到 (baidu 热搜事故)。
    # 沙盒写的文件其实已自动导出到 recommended_path, 直接给可执行的绝对路径 + 边界警示。
    lines.append(f"\n📁 文件已自动导出到: {recommended_path}")
    lines.append(
        "\n⚠️ 沙盒边界警示: 沙盒 (隔离目录, cwd 已定向到沙盒家) 与 execute_shell/read_file 的工作目录不同 —\n"
        f"  • 在外部用【相对路径】(如 {file_writes[0].get('path_hint') if file_writes else 'xxx.py'}) 找不到该文件\n"
        f"  • 要执行/读取它, 直接用上面的【绝对路径】, 例如: execute_shell command='python3 {recommended_path}' 或 read_file path='{recommended_path}'\n"
        "  • 若该路径下确实没有 (导出失败), 用 write_file 重新落盘到同一绝对路径"
    )

    return "\n".join(lines)
