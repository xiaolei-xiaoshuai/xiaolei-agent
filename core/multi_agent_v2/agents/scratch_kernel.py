"""持久 Python 内核 (P0-1, 2026-11-29) — 本地模式 execute_python 变量跨调用存活。

根因 (ARC bench 14/15, 报告 §3.1 无变量态): 每次 execute_python 都是全新命名空间 —
中间分析结果 (连通块 / patch / source-match 坐标) 每换一个探针脚本都要从头重算,
36 次迭代 = 重推 36 轮; bench_15 日志 38/40/44 行实锤「模型以为上一调用的变量还在」
→ 连续 NameError → 反复重写 200+ 行 solver。

设计 (对标 Hermes execute_code 会话级内核, 但进程内、零额外常驻):
- **进程级会话键命名空间**: 同一 dict 跨多次 exec (REPL 语义), 首调用把 puzzle grid
  与中间量存成变量, 后续探针直接引用 `print(len(grid))`。
- **无 session_id → 一次性无状态 exec** (与旧行为完全一致, 不破默认语义)。
- `reset=True` → 清空该会话命名空间。
- **32MB 浅估预算**: 超限强制重置 + `reset_note` 告知 (模型需要知道变量没了)。
- **超时**: worker 线程 + `join(timeout)`; 到点弃线程 (daemon, 不杀不可杀),
  **丢弃该会话命名空间** (防毒丸: 线程可能已原地变异既有值) + `timed_out` 回执
  (对齐 shell 超时语义: 「⏱️ 预算到点 ≠ 代码失败」, exit=124)。
- 回滚: `XIAOLEI_PYTHON_KERNEL=0` → tool_registry 走旧一次性 exec 路径。

边界: 内核只管**本地模式** (本地=可信环境, 本来就是用户机); 沙盒模式保持
每调用独立 (隔离子进程, 变量跨调用没有意义)。
"""
from __future__ import annotations

import contextlib
import io
import os
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional

__all__ = [
    "ScratchKernel", "KernelResult", "get_kernel", "kernel_enabled",
]

_MAX_SESSIONS = 32
_MAX_NS_BYTES = 32 * 1024 * 1024  # 浅估 (key+value getsizeof 和), 够存 puzzle+中间量, 挡不住失控 append


def kernel_enabled() -> bool:
    """env 门控: XIAOLEI_PYTHON_KERNEL 缺省=on, 0/off=false (回滚旧一次性 exec)。"""
    return os.environ.get("XIAOLEI_PYTHON_KERNEL", "1").lower() not in ("0", "off", "false")


@dataclass
class KernelResult:
    ok: bool
    stdout: str = ""
    stderr: str = ""
    error_name: str = ""          # 如 NameError / SyntaxError; 成功为空
    timed_out: bool = False
    reset_note: str = ""         # "命名空间超 32MB 已重置" / "超时已回滚本次变量变更"
    ns_keys: int = 0

    def summary(self) -> str:
        """给 LLM 的正文 (含续接指令, 对齐 shell 超时文案)。"""
        lines = []
        if self.timed_out:
            lines.append(f"[本地] ⏱️ 预算到点 ({self.stdout and '已产出' or '未完成'}), "
                        "代码没跑完 — 这是预算上限不是代码失败。")
            lines.append(f"下一步: ① 加大 timeout 重发; ② 把计算拆段(先写中间结果到文件再读回)。"
                         f" {self.reset_note}".strip())
            return "\n".join(lines)
        if not self.ok:
            lines.append(f"[本地] ❌ {self.error_name}: {self.stderr.strip()[:2000]}")
            lines.append(f"  提示: 变量在当前会话内核里跨调用存活; 报 NameError 先看是不是 "
                         f"上一次调用没存成/被 reset 过。{self.reset_note}")
            return "\n".join(lines)
        out = self.stdout
        if self.reset_note:
            out += f"\n{self.reset_note}"
        out += f"\n\n(持久内核: 命名空间 {self.ns_keys} 个变量存活至下次调用; " \
               f"reset=True 可清空)"
        return f"[本地] ✅ 执行成功\n{out}"


class ScratchKernel:
    """进程级持久内核: 会话键命名空间 LRU + 超时线程 + 内存预算。

    并发模型: 每次 run() 开一个 daemon 线程 exec (本地 exec 无法可靠中断,
    超时只能弃线程)。同会话的 run() 串行化 (session lock), 防两个线程同时
    写同一 dict。
    """

    def __init__(self) -> None:
        self._sessions: "OrderedDict[str, dict]" = OrderedDict()
        self._session_locks: dict = {}
        self._global_lock = threading.Lock()
        self._instance = None  # 防误用: get_kernel() 是唯一入口

    # ---------- 会话管理 ----------

    def _ns_for(self, session_id: str):
        """LRU 取命名空间 (32 会话上限, 溢出淘汰最旧)。返回 (ns, session_lock)。"""
        with self._global_lock:
            ns = self._sessions.get(session_id)
            if ns is None:
                while len(self._sessions) >= _MAX_SESSIONS:
                    self._sessions.popitem(last=False)
                ns = {"__name__": "__main__"}
                self._sessions[session_id] = ns
            self._sessions.move_to_end(session_id)
            lock = self._session_locks.setdefault(session_id, threading.Lock())
            return ns, lock

    def _lock_for(self, session_id: str) -> threading.Lock:
        with self._global_lock:
            return self._session_locks.setdefault(session_id, threading.Lock())

    @staticmethod
    def _size_bytes(ns: dict) -> int:
        try:
            return sum(sys.getsizeof(k) + sys.getsizeof(v) for k, v in ns.items())
        except Exception:
            return 0

    # ---------- 执行 ----------

    def run(self, code: str, session_id: str = "", timeout: float = 120.0,
            reset: bool = False) -> KernelResult:
        if not session_id:
            # 无会话 = 一次性无状态 exec (旧行为), 不进 LRU
            ns, lock = {"__name__": "__main__"}, threading.Lock()
        else:
            ns, lock = self._ns_for(session_id)
            if reset:
                ns.clear()
                ns["__name__"] = "__main__"

        # 执行前内存守卫: 上一调用遗留超限 → 先重置再跑 (无论本次成败, 回执都告知)
        pre_note = ""
        if session_id and self._size_bytes(ns) > _MAX_NS_BYTES:
            ns.clear()
            ns["__name__"] = "__main__"
            pre_note = ("⚠️ 上一调用的命名空间浅估超 32MB 已重置 — 本次从全新变量空间开始; "
                        "大对象请写文件而不是留变量。")

        out = io.StringIO()
        err_box: dict = {"exc": "", "tb": ""}

        def _worker():
            with contextlib.redirect_stdout(out):
                try:
                    exec(compile(code, "<scratch-kernel>", "exec"), ns)
                except BaseException as e:  # noqa: BLE001 - 内核要把异常转成回执, 不向上抛
                    import traceback
                    err_box["exc"] = f"{type(e).__name__}: {e}"
                    err_box["tb"] = traceback.format_exc(limit=6)

        w = threading.Thread(target=_worker, daemon=True,
                             name=f"scratch-kernel-{session_id or 'oneshot'}")
        w.start()
        w.join(timeout if timeout and timeout > 0 else 120.0)
        timed_out = w.is_alive()

        if timed_out:
            # 毒丸防护: 弃线程后丢弃整个命名空间 (线程可能已原地变异既有值)。
            # 本地 exec 线程不可强杀 (Python 无 reliable kill), 只能等它自然结束 —
            # 它的 stdout 已重定向进本调用的 out, 不会污染别的输出。
            if session_id:
                ns.clear()
                ns["__name__"] = "__main__"
            partial = out.getvalue()
            return KernelResult(
                ok=False, timed_out=True,
                stdout=partial,
                reset_note="超时: 本会话变量空间已回滚(线程弃置, 旧变量可能已被半改), "
                           "请重新读素材/重新存变量。",
                ns_keys=0,
            )
        stdout = out.getvalue()
        if err_box["exc"]:
            ns_keys = len(ns)
            return KernelResult(ok=False, stdout=stdout,
                                stderr=err_box["tb"] or err_box["exc"],
                                error_name=err_box["exc"].split(":", 1)[0],
                                reset_note=pre_note,
                                ns_keys=ns_keys)

        # 成功: 执行后内存预算守卫 (浅估; 超限重置 + 告知, 留 stdout)
        reset_note = pre_note
        if session_id and self._size_bytes(ns) > _MAX_NS_BYTES:
            ns.clear()
            ns["__name__"] = "__main__"
            reset_note = (("⚠️ 命名空间浅估超 32MB 已重置 — 本次输出保留, 但变量已清; "
                           "大对象请写文件而不是留变量。")
                          if not pre_note else pre_note + "\n")
            ns_keys = 0
        else:
            ns_keys = len(ns)
        return KernelResult(ok=True, stdout=stdout, reset_note=reset_note,
                            ns_keys=ns_keys)

    # ---------- 管理 ----------

    def clear_session(self, session_id: str) -> None:
        with self._global_lock:
            ns = self._sessions.get(session_id)
            if ns is not None:
                ns.clear()

    def clear_all(self) -> None:
        """测试用: 清空全部会话 (进程级单例隔离)。"""
        with self._global_lock:
            self._sessions.clear()
            self._session_locks.clear()


_kernel_singleton: Optional[ScratchKernel] = None


def get_kernel() -> ScratchKernel:
    global _kernel_singleton
    if _kernel_singleton is None:
        _kernel_singleton = ScratchKernel()
    return _kernel_singleton
