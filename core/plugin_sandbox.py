"""插件子进程沙盒 — P1-1 第二阶段 (子进程 exec + 结果回传)

插件模块 exec (__init__.py) 与工具 handler 执行发生在独立子进程
(``python -m core.plugin_sandbox``), 父进程只收 JSON 可序列化元数据
(schema / 门控结果 / 工具结果 / 可序列化的 MCP 声明)。
隔离目标: 插件加载/执行写坏的全局态 (sys.modules / 进程 env / 线程) 不影响父进程。

协议 (JSON lines; 子进程 stdout 出, stdin 入, 首行必须是 descriptor):
  parent → {"op":"call","id":N,"tool":name,"args":{...}}
  child  → {"op":"ready","tools":{...},"mcp_servers":{...},"unsupported":[...]}
  child  → {"op":"result","id":N,"ok":true,"result":...} | {"op":"result","id":N,"ok":false,"error":...}

约束 (插件作者须知):
- 工具参数/结果必须 JSON 可序列化 (跨进程边界)
- 同一 worker 的调用被串行化 (单锁); 并发需求走多插件多 worker
- handler 崩溃/挂死: 子进程被杀并自动重启重试 1 次, 仍失败返回结构化错误
- 不支持沙盒化的面: register_memory_provider / register_cli_command /
  register_platform / register_context_engine — 子进程只记入 unsupported 审计
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import select
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_CALL_TIMEOUT = 120
DEFAULT_LOAD_TIMEOUT = 15
_STDERR_RING_LEN = 20


# ═════════════════════════════════════════════════════════════
# 子进程侧 — worker main (python -m core.plugin_sandbox)
# ═════════════════════════════════════════════════════════════

class _CollectingContext:
    """沙盒内替身 ctx — 只收集 JSON 可序列化的声明, handler 留在子进程"""

    def __init__(self, plugin_name: str):
        self._plugin_name = plugin_name
        self.tools: Dict[str, Dict[str, Any]] = {}
        self.mcp_servers: Dict[str, Dict[str, Any]] = {}
        self.unsupported: List[str] = []

    def _stamp(self, kwargs: dict) -> dict:
        kwargs["source_plugin"] = self._plugin_name
        return kwargs

    # ── 可序列化面 ──
    def register_tool(self, name, handler, schema, toolset="misc",
                     check_fn=None, requires_env=(), emoji=""):
        self.tools[name] = {
            "handler": handler,           # 仅子进程内部用, 不回传
            "schema": schema or {},
            "toolset": toolset,
            "requires_env": list(requires_env or ()),
            "emoji": emoji,
            "check_fn": check_fn,
            "source_plugin": self._plugin_name,
        }
        return None

    def register_mcp_server(self, name, command="", url="", **kw):
        self.mcp_servers[name] = {"command": command, "url": url}
        return None

    # ── 不可跨进程面 → 审计, 不静默 ──
    def register_skill_provider(self, *a, **kw):
        self.unsupported.append(f"skill_provider:{(a or ('',))[0] if a else '?'}")
        return None

    def register_llm_provider(self, *a, **kw):
        self.unsupported.append(f"llm_provider:{a[0] if a else '?'}")
        return None

    def register_memory_provider(self, *a, **kw):
        self.unsupported.append("memory_provider")
        return None

    def register_cli_command(self, *a, **kw):
        self.unsupported.append(f"cli_command:{a[0] if a else '?'}")
        return None

    def register_platform(self, *a, **kw):
        self.unsupported.append("platform")
        return None

    def register_context_engine(self, *a, **kw):
        self.unsupported.append("context_engine")
        return None


def _eval_gate(meta: Dict[str, Any]) -> bool:
    """门控结果在子进程算 (env 与父进程同源, 结果 bool 可回传)"""
    missing = [v for v in meta.get("requires_env", []) if not os.environ.get(v)]
    if missing:
        return False
    check_fn = meta.get("check_fn")
    if check_fn is not None:
        try:
            return bool(check_fn())
        except Exception:
            return False
    return True


def _worker_main() -> int:
    # 首行 stdin = descriptor
    line = sys.stdin.readline()
    if not line:
        return 1
    desc = json.loads(line)
    module_path = desc["module_path"]
    plugin_name = desc.get("plugin_name", "unknown")

    ctx = _CollectingContext(plugin_name)
    load_error = ""
    try:
        spec = importlib.util.spec_from_file_location(
            f"xiaolei_plugin_{plugin_name}", module_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        register_fn = getattr(mod, "register", None)
        if callable(register_fn):
            register_fn(ctx)
    except Exception as e:
        load_error = f"{type(e).__name__}: {e}"

    tools_payload: Dict[str, Dict[str, Any]] = {}
    _wire: Dict[str, Any] = {}
    for _tname, _meta in ctx.tools.items():
        _handler = _meta.pop("handler")
        _meta.pop("check_fn", None)
        _meta["gate_pass"] = _eval_gate(_meta)
        tools_payload[_tname] = _meta
        _wire[_tname] = _handler

    print(json.dumps({
        "op": "ready",
        "tools": tools_payload,
        "mcp_servers": ctx.mcp_servers,
        "unsupported": ctx.unsupported,
        "load_error": load_error,
    }), flush=True)
    if load_error:
        # 加载失败: 保持进程存活不划算 — 父进程见 load_error 即弃用
        pass

    while True:
        raw = sys.stdin.readline()
        if not raw:
            break
        try:
            req = json.loads(raw)
        except Exception:
            continue
        if req.get("op") != "call":
            continue
        _id = req.get("id", 0)
        _tool = req.get("tool", "")
        _args = req.get("args") or {}
        _handler = _wire.get(_tool)
        if _handler is None:
            print(json.dumps({"op": "result", "id": _id, "ok": False,
                              "error": f"sandbox tool '{_tool}' 未注册"}), flush=True)
            continue
        try:
            res = _handler(_args)
            if inspect.iscoroutine(res):
                res = asyncio.run(res)
            payload = json.loads(json.dumps(res, default=str))  # 强制 JSON 可序列化
            print(json.dumps({"op": "result", "id": _id, "ok": True, "result": payload},
                             default=str), flush=True)
        except Exception as e:
            print(json.dumps({"op": "result", "id": _id, "ok": False,
                              "error": f"{type(e).__name__}: {e}"}), flush=True)
    return 0


# ═════════════════════════════════════════════════════════════
# 父进程侧 — worker 监督
# ═════════════════════════════════════════════════════════════

class SandboxWorkerError(Exception):
    pass


class SandboxPluginWorker:
    """一个沙盒插件 = 一个子进程。懒启动, 崩溃自动重启 1 次/调用。"""

    def __init__(self, descriptor: Dict[str, Any], load_timeout: float = DEFAULT_LOAD_TIMEOUT):
        self._descriptor = dict(descriptor)
        self._load_timeout = load_timeout
        self._call_timeout = float(descriptor.get("call_timeout", DEFAULT_CALL_TIMEOUT))
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._seq = 0
        self._buf = b""
        self._stderr_tail: List[str] = []
        self._tools_meta: Dict[str, Dict[str, Any]] = {}

    # ── 进程管理 ──
    def _spawn(self) -> None:
        repo_root = self._descriptor.get("repo_root") or os.getcwd()
        env = os.environ.copy()
        env["PYTHONPATH"] = repo_root + os.pathsep + env.get("PYTHONPATH", "")
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "core.plugin_sandbox"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(repo_root),
            env=env,
        )
        self._stderr_tail = []

        def _drain_stderr() -> None:
            try:
                for _line in self._proc.stderr:
                    self._stderr_tail.append(_line.decode("utf-8", "replace").rstrip())
                    if len(self._stderr_tail) > _STDERR_RING_LEN:
                        self._stderr_tail.pop(0)
            except Exception:
                pass

        threading.Thread(target=_drain_stderr, daemon=True).start()
        self._buf = b""
        self._proc.stdin.write(
            (json.dumps(self._descriptor) + "\n").encode("utf-8"))
        self._proc.stdin.flush()

    def _read_op(self, op: str, timeout: float) -> Dict[str, Any]:
        """阻塞读 stdout 直到拿到指定 op 的 JSON 行 (等待匹配 id 由调用方传 op='result')"""
        deadline = time.monotonic() + timeout
        while True:
            # 先消费已有缓冲
            while b"\n" in self._buf:
                _line, self._buf = self._buf.split(b"\n", 1)
                if not _line.strip():
                    continue
                try:
                    msg = json.loads(_line.decode("utf-8"))
                except Exception:
                    continue
                if msg.get("op") == op:
                    return msg
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SandboxWorkerError(f"沙盒 {op} 超时 ({timeout}s)")
            if self._proc.poll() is not None:
                self._drain_eof()
                raise SandboxWorkerError(
                    f"沙盒子进程退出 (code={self._proc.returncode}): "
                    f"{' | '.join(self._stderr_tail[-3:])}")
            _ready, _, _ = select.select([self._proc.stdout], [], [], min(0.2, remaining))
            if _ready:
                # os.read 只读"已有字节" (select 保证), 不会像 .read(n) 阻塞到读满
                try:
                    _chunk = os.read(self._proc.stdout.fileno(), 65536)
                except OSError:
                    _chunk = b""
                if _chunk:
                    self._buf += _chunk
                elif self._proc.poll() is not None:
                    self._drain_eof()
                    raise SandboxWorkerError(
                        f"沙盒子进程退出: {' | '.join(self._stderr_tail[-3:])}")

    def _drain_eof(self) -> None:
        try:
            while True:
                chunk = self._proc.stdout.read(4096)
                if not chunk:
                    break
                self._buf += chunk
        except Exception:
            pass

    def _send(self, msg: Dict[str, Any]) -> None:
        self._proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        self._proc.stdin.flush()

    # ── 公开 API ──
    def start(self) -> Dict[str, Any]:
        with self._lock:
            self._spawn()
            msg = self._read_op("ready", self._load_timeout)
            if msg.get("load_error"):
                # 不能在此 close() — 持有 self._lock 会死锁; 直接杀进程
                try:
                    self._proc.kill()
                except Exception:
                    pass
                self._proc = None
                raise SandboxWorkerError(f"插件加载失败: {msg['load_error']}")
            self._tools_meta = {
                n: {k: v for k, v in m.items() if not k.startswith("_")}
                for n, m in (msg.get("tools") or {}).items()
            }
            return msg

    def _ensure_started(self) -> None:
        """确认子进程活着 (先 wait 收尸消除僵尸误判), 死/未起则重启并等 ready。"""
        if self._proc is not None:
            try:
                self._proc.wait(timeout=0.3)  # 已退出→收尸, poll() 结果才可靠
            except subprocess.TimeoutExpired:
                pass
            if self._proc.poll() is not None:
                try:
                    self._proc.kill()
                except Exception:
                    pass
                self._spawn()
                self._read_op("ready", self._load_timeout)
            return
        self._spawn()
        self._read_op("ready", self._load_timeout)

    def call_tool(self, tool: str, args: Optional[Dict[str, Any]] = None,
                  timeout: Optional[float] = None) -> Dict[str, Any]:
        """RPC 调子进程里的 handler; 子进程死掉/管道竞态自动重启重试 1 次。"""
        _timeout = timeout if timeout is not None else self._call_timeout
        with self._lock:
            self._seq += 1
            _id = self._seq
            for _attempt in (1, 2):
                try:
                    self._ensure_started()
                except SandboxWorkerError as e:
                    if _attempt == 2:
                        return {"success": False,
                                "error": f"沙盒插件启动失败: {e}"}
                    continue
                try:
                    self._send({"op": "call", "id": _id, "tool": tool,
                                 "args": args or {}})
                    msg = self._read_op("result", _timeout)
                    if msg.get("id") != _id:  # 串号 (异常路径) → 重试一次
                        continue
                    if not msg.get("ok"):
                        return {"success": False,
                                "error": msg.get("error", "sandbox error"),
                                "result": None}
                    _res = msg.get("result")
                    if isinstance(_res, dict) and "success" in _res:
                        return _res
                    return {"success": True, "result": _res}
                except (SandboxWorkerError, OSError) as e:
                    # 管道竞态 (写向已死子进程 → BrokenPipe 等) 一律按"子进程死"处理
                    _detail = str(e)
                    if _attempt == 2:
                        return {"success": False,
                                "error": f"沙盒工具调用失败: {_detail}"}
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                    continue
            return {"success": False, "error": "沙盒工具调用失败: 重启后仍失败"}

    def close(self) -> None:
        with self._lock:
            if self._proc and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
            self._proc = None

    __del__ = close  # 兜底, 幂等


def make_sandbox_handler(worker: SandboxPluginWorker, tool: str,
                         timeout: Optional[float] = None):
    """给 ToolRegistration 的 handler 槽位 — 异步代理, 实现在子进程里。"""

    async def _handler(args=None, ctx=None):
        return await asyncio.to_thread(worker.call_tool, tool, args or {}, timeout)

    _handler.__name__ = f"sandbox_{tool}"
    return _handler


def start_sandbox(descriptor: Dict[str, Any],
                  load_timeout: float = DEFAULT_LOAD_TIMEOUT
                  ) -> Tuple[bool, Dict[str, Any], Optional[SandboxPluginWorker]]:
    """父进程侧入口: 起 worker 并等 ready。返回 (ok, ready_payload, worker)。"""
    worker = SandboxPluginWorker(descriptor, load_timeout=load_timeout)
    try:
        ready = worker.start()
        return True, ready, worker
    except SandboxWorkerError as e:
        worker.close()
        logger.warning("插件沙盒启动失败: %s", e)
        return False, {"load_error": str(e)}, None


if __name__ == "__main__":
    sys.exit(_worker_main())
