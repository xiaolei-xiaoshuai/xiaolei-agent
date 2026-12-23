"""Shell 超时自动转后台 + wait_shell 数据面 (2026-12-20 P0)。

对齐 Claude Code 的 auto-background 语义（2.1.346 逆向结论，见
Hermes 执行记录 2026-12-20-ClaudeCode超时机制逆向调研）：

  - 前台预算到点**不杀进程** —— 命令转入后台继续跑；
  - 输出持续流进 spill 文件（模型用 read_file 随时看进度，**不要重发命令**）；
  - 完成时发一条 best-effort 总线事件（tool_end + auto_backgrounded），
    模型侧用 `wait_shell(task_id)` 主动等待/查状态/停；
  - 后台硬顶 `XIAOLEI_SHELL_BG_CAP`（默认 7200s ≈ CC 的 "about 2 hours"），
    到顶杀进程组；`<=0` = 不设顶。

回滚：`XIAOLEI_SHELL_BG_ON_TIMEOUT=0/off/false` → 恢复旧「到点杀进程树」行为
（默认 on）。

红线（与既有超时链路同口径）：
  - reaper 是**进程级 daemon 线程**：轮 `proc.poll()` / 挂钟 cap，不依赖任何
    asyncio loop —— 子代理 loop 拆掉后 cap 与收尾仍生效（对齐 spawn.py
    「判死绳不许变成新的固定墙」的同款结构：外层兜底独立于内层事件循环）。
  - 事件发射 best-effort：任何异常不得改变主流程（与 events.emit 的红线一致）。
  - 记录 LRU 有界（_MAX_RECORDS=32）：超限淘汰最旧一条（无论状态），
    被淘者文件留在盘上，模型手里的 task_id 变成 unknown（文案如实说）。
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from typing import Dict, List, Optional

# ── env 单一来源 ────────────────────────────────────────────────────────
_ON_ENV = "XIAOLEI_SHELL_BG_ON_TIMEOUT"   # 默认 on; 0/off/false/no 回滚旧杀行为
_CAP_ENV = "XIAOLEI_SHELL_BG_CAP"         # 默认 7200s; <=0 = 不设顶
_CAP_DEFAULT_S = 7200
_MAX_RECORDS = 32        # 记录 LRU 上限（内存有界；文件留在盘上）
_REAPER_TICK_S = 0.5     # reaper 轮询节拍
_KILL_GRACE_S = 5.0      # 杀进程组后等它退出的上限（与 tool_registry 同款）


def bg_on_timeout_enabled() -> bool:
    """超时自动转后台开关。默认开；`0/off/false/no`（大小写不敏感）= 回滚旧行为。"""
    try:
        v = str(os.environ.get(_ON_ENV, "")).strip().lower()
    except Exception:
        return True
    return v not in ("0", "off", "false", "no")


def bg_cap_seconds() -> int:
    """后台硬顶（秒）。默认 7200；`<0` 归一为 0 = 不设顶（仅调试）。"""
    try:
        v = int(os.environ.get(_CAP_ENV, str(_CAP_DEFAULT_S)))
    except (TypeError, ValueError):
        return _CAP_DEFAULT_S
    return 0 if v < 0 else v


def spill_dir() -> str:
    """后台 shell 输出落盘目录（走 data_path → 尊重 XIAOLEI_STATE_DIR, 测试落临时目录）。"""
    try:
        from core.paths import data_path
        d = str(data_path("shell_bg"))
    except Exception:
        d = os.path.join(os.path.expanduser("~/.xiaolei"), "shell_bg")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


# ── 注册表（进程级单例）──────────────────────────────────────────────
_LOCK = threading.Lock()
_TASKS: Dict[str, Dict] = {}      # task_id → record（含 proc/fout 私有位）
_COUNTER = 0
_reaper_thread: Optional[threading.Thread] = None
_reaper_lock = threading.Lock()

# 记录里的私有位（不进 status() 公开面）
_PRIV_KEYS = ("proc", "fout", "started_mono")


def _public(rec: Dict) -> Dict:
    """status 公开面：不暴露 proc/文件句柄，只给可序列化的事实位。"""
    out = {k: v for k, v in rec.items() if k not in _PRIV_KEYS}
    try:
        out["output_bytes"] = os.path.getsize(rec["spill_path"])
    except Exception:
        out["output_bytes"] = 0
    return out


def _kill_tree(proc: subprocess.Popen) -> None:
    """杀整个进程组（Popen start_new_session=True 起跑 → pgid == pid）。
    与 tool_registry._kill_shell_tree 同口径：只 kill 父进程会留孤儿。"""
    import signal
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        return
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def _emit_bg_event(rec: Dict, state: str) -> None:
    """完成/被停 → 总线事件（best-effort 红线：绝不影响调用方主流程）。"""
    try:
        from core.multi_agent_v2.agents.subagent.events import EventKind, emit
        emit(
            EventKind.TOOL_END,
            str(rec.get("session_id") or "main"),
            "", "",
            tool="execute_shell",
            background_task=rec["task_id"],
            auto_backgrounded=True,
            state=state,
            exit_code=rec.get("exit_code"),
            spill=rec.get("spill_path", ""),
            command=str(rec.get("command", ""))[:120],
        )
    except Exception:
        pass


# ── 生命周期 ────────────────────────────────────────────────────────────

def spawn_detached(command: str, session_id: str = "", cwd: Optional[str] = None) -> Dict:
    """起一个「出生即指向 spill 文件」的后台 shell（stdout/stderr 合并进同一文件）。

    返回**内部记录**（含 `proc`/`fout` 私有位 + task_id/spill_path 事实位）——唯一调用方
    `_run_local_shell_detached` 需要 `rec["proc"]` 去 `_proc.wait(timeout)`；公开读面
    （status/wait/list_tasks/cancel）才走 `_public` 剥掉句柄。Popen 失败会清场后原样
    抛出——调用方应把异常视为本次执行失败，而不是静默吞。

    `cwd`：进程的工作目录（缺省当前进程 cwd）。沙盒后台命令需传沙盒家目录作为 cwd，
    使相对路径产物落在沙盒内而不污染宿主。
    """
    global _COUNTER
    with _LOCK:
        _COUNTER += 1
        task_id = f"shbg_{int(time.time())}_{_COUNTER:04d}"
        rec: Dict = {
            "task_id": task_id,
            "command": str(command),
            "session_id": str(session_id or ""),
            "cwd": str(cwd) if cwd else "",
            "state": "running",
            "exit_code": None,
            "started_at": time.time(),
            # 硬顶判定用的单调钟基准（reaper 拿 time.monotonic() 比；wall 时钟 started_at
            # 会因机器睡眠/时钟跳变失真，cap 判定不能挂在它上面——对齐 CC「时钟跳变识别」）。
            "started_mono": time.monotonic(),
            "finished_at": None,
            "spill_path": os.path.join(spill_dir(), f"{task_id}.log"),
            "bg_cap_s": bg_cap_seconds(),
            "pid": None,
        }
        _TASKS[task_id] = rec
        _evict_oldest_locked()
        try:
            fout = open(rec["spill_path"], "ab", buffering=0)
        except Exception:
            _TASKS.pop(task_id, None)
            raise
        rec["fout"] = fout
    try:
        proc = subprocess.Popen(
            command, shell=True,
            stdout=fout, stderr=fout, start_new_session=True,
            cwd=cwd or None,
        )
    except Exception:
        try:
            fout.close()
        except Exception:
            pass
        with _LOCK:
            _TASKS.pop(task_id, None)
        raise
    with _LOCK:
        rec["proc"] = proc
        rec["pid"] = proc.pid
    ensure_reaper()
    return rec


def _evict_oldest_locked() -> None:
    """记录 LRU 上限：超限淘汰最旧一条（被淘文件留在盘上，task_id 失效）。"""
    overflow = len(_TASKS) - _MAX_RECORDS
    if overflow <= 0:
        return
    for rec in sorted(_TASKS.values(), key=lambda r: r.get("started_at") or 0)[:overflow]:
        _TASKS.pop(rec["task_id"], None)


def _finish_locked(rec: Dict, state: str, exit_code: Optional[int]) -> None:
    """调用方持 _LOCK：收尾 + 关文件（事件在锁外发，避免发布回调拖住注册表）。"""
    rec["state"] = state
    rec["exit_code"] = exit_code
    rec["finished_at"] = time.time()
    try:
        rec.get("fout").close()
    except Exception:
        pass


def ensure_reaper() -> None:
    """reaper 单例 daemon 线程（0.5s 一拍）：收终态 + 硬顶杀 + 泄漏淘汰。"""
    global _reaper_thread
    with _reaper_lock:
        if _reaper_thread is not None and _reaper_thread.is_alive():
            return
        t = threading.Thread(target=_reaper_loop, name="shell-bg-reaper", daemon=True)
        _reaper_thread = t
        t.start()


def _reaper_loop() -> None:
    while True:
        try:
            _reap_once()
        except Exception:
            pass
        time.sleep(_REAPER_TICK_S)


def _reap_once() -> None:
    finished: List[tuple] = []
    with _LOCK:
        for rec in list(_TASKS.values()):
            if rec.get("state") != "running":
                continue
            proc = rec.get("proc")
            if proc is None:
                continue
            rc = None
            try:
                rc = proc.poll()
            except Exception:
                rc = None
            if rc is not None:
                _finish_locked(rec, "done", rc)
                finished.append((rec, "done"))
                continue
            cap = int(rec.get("bg_cap_s") or 0)
            _started_mono = rec.get("started_mono", rec.get("started_at", 0))
            if cap > 0 and (time.monotonic() - _started_mono) >= cap:
                # 对齐 CC「moved to background … stopped after [X] ms」的硬顶。
                _kill_tree(proc)
                try:
                    rc = proc.wait(timeout=_KILL_GRACE_S)
                except Exception:
                    rc = None
                _finish_locked(rec, "killed_cap", rc)
                finished.append((rec, "killed_cap"))
    for rec, state in finished:
        _emit_bg_event(rec, state)


def status(task_id: str) -> Optional[Dict]:
    """task_id → status 公开面；未知（被 LRU 淘汰/别进程生成）→ None。"""
    with _LOCK:
        rec = _TASKS.get(str(task_id or "").strip())
        if rec is None:
            return None
        return _public(rec)


def wait(task_id: str, timeout_s: float) -> Optional[Dict]:
    """有界等待：running → 每 0.2s 查一次直到非 running 或到点；到点仍 running 原样返回。
    `timeout_s <= 0` = 单次状态检查（不阻塞）。未知 task → None。"""
    deadline = time.monotonic() + max(0.0, float(timeout_s or 0.0))
    while True:
        st = status(task_id)
        if st is None:
            return None
        if st["state"] != "running" or time.monotonic() >= deadline:
            return st
        time.sleep(0.2)


def cancel(task_id: str) -> Optional[Dict]:
    """停后台任务（杀进程组，对齐 CC 的 TaskStop 语义）。已是终态 → 原样返回该状态。"""
    with _LOCK:
        rec = _TASKS.get(str(task_id or "").strip())
        if rec is None:
            return None
        if rec.get("state") != "running":
            return _public(rec)
        proc = rec.get("proc")
        if proc is not None:
            _kill_tree(proc)
            try:
                rc = proc.wait(timeout=_KILL_GRACE_S)
            except Exception:
                rc = None
            _finish_locked(rec, "cancelled", rc)
        else:
            _finish_locked(rec, "cancelled", None)
        _emit_bg_event(rec, "cancelled")
    return status(task_id)


def list_tasks(limit: int = 10) -> List[Dict]:
    """最近 N 条（running 优先，其次按开始时间倒序）。"""
    with _LOCK:
        recs = list(_TASKS.values())
    recs.sort(key=lambda r: (r.get("state") != "running", -(r.get("started_at") or 0)))
    return [_public(r) for r in recs[: max(0, int(limit or 0))]]


def spill_tail(task_id: str, chars: int = 3000) -> tuple:
    """(尾部文本, 文件总字节数)；文件不存在/读失败 → ("", 0)。只读末尾 chars 字节。"""
    st = status(task_id)
    if st is None:
        return "", 0
    path = st.get("spill_path", "")
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if size > chars:
                f.seek(size - chars)
            data = f.read()
        return data.decode("utf-8", "replace"), size
    except Exception:
        return "", 0


def read_spill(path: str, limit_bytes: int = 8 * 1024 * 1024) -> bytes:
    """成功路径回读 spill 文件（带上限，与 tool_registry 单流 8MiB 口径一致）。"""
    try:
        with open(path, "rb") as f:
            return f.read(limit_bytes)
    except Exception:
        return b""
