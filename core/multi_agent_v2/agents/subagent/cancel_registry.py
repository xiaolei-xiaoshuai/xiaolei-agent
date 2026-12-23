"""M9: 子代理统一取消注册表 — call_key/session_id → 运行句柄 + 合成 canceled 工具结果。

对齐 OpenCode agent.go:117-152 activeRequests (sessionID → cancel func) 模式:
  - tool_handler 外层 asyncio.wait_for (tool_handler.py) 与 tool_executor 420s
    兜底超时触发时手里**没有 session_id** (spawn 还没返回), 只能回裸错误 —
    既无 state 也无 partial, 主代理无法区分"被取消/超时"与"崩了"。
  - 注册时机:
      * tool_handler._handle_task / _handle_orchestrate 起跑 → register_call
        (call_key 由 executor 注入 args["_cancel_key"], 无 executor 时 handler 自生成);
      * spawn_subagent / spawn_background 起跑 → register_session (挂到同一 entry)。
  - 释放时机: 会话终态 → release_session; 调用返回 → release_call; 合成
    synthesize_canceled_result → 整体释放。全部幂等; entry 只在
    "调用方已释放 且 无活跃会话" 时真正摘除 (防泄漏, 也防 handler finally
    先于 executor 兜底释放导致查不到)。
  - 合成: 外层/兜底超时 → 未终态会话补写终态 (state=interrupted +
    metadata["partial"], 复用 M3/M4/M5 的 partial 契约), 返回
    {success, state, partial, canceled, trigger, output} 替代裸错误。

红线 (对齐 AGENTS.md / 方案①):
  - 本注册表只记录与合成, **不主动 cancel asyncio.Task** — 硬取消仍由各层
    wait_for 自己负责; interrupt_agent 的软打断保持消息边界语义 (非 kill),
    这里只登记"已请求取消"意图 (mark_cancel_requested) 供合成结果辨识。
  - 模块级零包内 import (types/SQLite 全部函数内 lazy import) — 与 spawn/
    tool_handler 任意方向引用都不成环。
"""
import logging
import time
from typing import Any, Dict, List, Optional
from uuid import uuid4

logger = logging.getLogger(__name__)

# 合成结果的触发源 (对外可观测, 主代理据 trigger 区分超时来源)
TRIGGER_OUTER_TIMEOUT = "outer_timeout"      # tool_handler 外层 wait_for 到点
TRIGGER_EXECUTOR_GUARD = "executor_guard"    # tool_executor 420s 兜底到点
TRIGGER_CANCEL = "cancel_requested"          # 显式取消请求

# 合成结果里 state 的未知占位 (session 未创建/不在管理器时)
STATE_UNKNOWN = "unknown"


class _CancelEntry:
    """一次子代理调用的注册条目 — call_key 与挂靠的若干 session 共享。"""
    __slots__ = ("call_key", "sessions", "handle", "cancel_requested",
                 "reason", "created_at", "call_done")

    def __init__(self, call_key: str, call_done: bool):
        self.call_key = call_key
        self.sessions: List[str] = []     # 本次调用下已登记的子代理 session_id
        self.handle: Optional[Any] = None  # 最近登记的 asyncio.Task (仅观测, 不主动 cancel)
        self.cancel_requested = False      # 是否已请求取消 (interrupt_agent 软打断登记)
        self.reason = ""                   # 取消原因
        self.created_at = time.time()
        self.call_done = call_done         # 调用方是否已释放 (无调用方的纯会话登记为 True)


class CancelRegistry:
    """session_id / call_key → 运行条目 的进程内注册表 (单例见 get_cancel_registry)。"""

    def __init__(self):
        self._by_call: Dict[str, _CancelEntry] = {}
        self._by_session: Dict[str, _CancelEntry] = {}

    # ── 注册侧 ──────────────────────────────────────────────

    def register_call(self, call_key: str = "") -> str:
        """登记一次工具调用 (幂等)。call_key 为空则生成。返回 key。

        调用方 (tool_handler) 在 await 前登记, 返回/finally 时 release_call。
        """
        key = str(call_key or "").strip() or uuid4().hex[:12]
        entry = self._by_call.get(key)
        if entry is None:
            entry = _CancelEntry(key, call_done=False)
            self._by_call[key] = entry
        else:
            entry.call_done = False  # 调用等待方出现 (会话先登记的场景)
        return key

    def register_session(self, session_id: str, call_key: str = "",
                         handle: Optional[Any] = None) -> None:
        """子代理起跑登记: session 挂到 call_key 对应 entry (无 call_key 则独立成条)。

        幂等: 同 session 重复登记只刷新 handle。
        """
        sid = str(session_id or "")
        if not sid:
            return
        # 2026-10-20: 子代理调度角色标记 —— 只有子代理会走到这里 (主代理不登记),
        # 在这里打标比在 spawn/react_core 的每个 LLM 调用点传参省事:
        # 之后这个任务 (及它创建的子任务) 里所有 LLM 调用排队时自动降优先级,
        # 主代理的请求能插到前面 (见 core/engine/provider_health.provider_queue_slot)。
        try:
            from core.engine.provider_health import mark_agent_role
            mark_agent_role("subagent")
        except Exception:
            pass
        entry = self._by_session.get(sid)
        if entry is not None:
            if handle is not None:
                entry.handle = handle
            return
        key = str(call_key or "").strip()
        entry = self._by_call.get(key) if key else None
        if entry is None:
            # 无等待方 (纯后台/直调 spawn): call_done=True, 有 call_key 时仍进
            # _by_call 以便按 key 合成; 后到的 register_call 同 key 会翻回 False。
            entry = _CancelEntry(key, call_done=True)
            if key:
                self._by_call[key] = entry
        if sid not in entry.sessions:
            entry.sessions.append(sid)
        self._by_session[sid] = entry
        if handle is not None:
            entry.handle = handle

    def mark_cancel_requested(self, key: str, reason: str = "") -> bool:
        """登记"已请求取消"意图 (interrupt_agent 软打断调用)。

        只打标记, **不 kill 任何任务** — 软打断仍在消息边界生效 (红线)。
        key 可以是 session_id 或 call_key; 未注册 → False (不静默假装成功)。
        """
        k = str(key or "").strip()
        if not k:
            return False
        entry = self._by_session.get(k) or self._by_call.get(k)
        if entry is None:
            logger.debug(f"M9 取消意图登记跳过 (未注册的 key={k[:12]}...): 不在取消注册表")
            return False
        entry.cancel_requested = True
        entry.reason = str(reason or "")[:200]
        return True

    # ── 释放侧 ──────────────────────────────────────────────

    def release_call(self, call_key: str) -> None:
        """调用方返回后释放 (幂等)。仅标记; 仍有活跃会话时 entry 保留,
        保证 executor 兜底超时在 handler finally 之后仍能按 key 查到会话。"""
        key = str(call_key or "").strip()
        if not key:
            return
        entry = self._by_call.get(key)
        if entry is None:
            return
        entry.call_done = True
        self._prune(entry)

    def release_session(self, session_id: str) -> None:
        """会话终态后释放 (幂等) — spawn_subagent/_bg_run 收尾时调用。"""
        sid = str(session_id or "")
        if not sid:
            return
        entry = self._by_session.pop(sid, None)
        if entry is None:
            return
        try:
            entry.sessions.remove(sid)
        except ValueError:
            pass
        self._prune(entry)
        # 2026-10-20: 名下一个活跃子代理都没有了 → 把调度角色还原成主代理。
        # 前台子代理是在**父任务**里跑的 (tool_handler 用 await asyncio.wait_for,
        # 不开新任务), 起跑打的 "subagent" 标会留在父任务上下文里, 不复位的话
        # 主代理派过一次子代理之后自己也会被降优先级 (等于功能失效)。
        if not self._by_session:
            try:
                from core.engine.provider_health import clear_agent_role
                clear_agent_role()
            except Exception:
                pass

    def _prune(self, entry: _CancelEntry) -> None:
        """唯一真正摘除 entry 的路径: 调用方已释放 且 名下无活跃会话。"""
        if entry.call_done and not entry.sessions:
            if entry.call_key and self._by_call.get(entry.call_key) is entry:
                del self._by_call[entry.call_key]

    # ── 合成侧 (M9 核心) ────────────────────────────────────

    def synthesize_canceled_result(
        self,
        call_key: str,
        trigger: str = TRIGGER_OUTER_TIMEOUT,
        detail: str = "",
        output_tag: str = "task_error",
    ) -> Dict[str, Any]:
        """外层/兜底超时 → 合成带 state + partial 的工具结果, 并整体释放 entry。

        - 名下未终态会话补写终态 (state="interrupted" + metadata["partial"],
          JSON 落盘 + SQLite 终态回写, 复用 M7 写法), 主代理拿得到可续接断点。
        - 会话已在终态 (例如完成校验前被掐) 不改写 state, 只带出其 partial。
        - 返回 dict 与既有超时错误同构 (success/error/output), 额外携带
          state/session_id/partial/canceled/trigger — 替代裸错误。
        """
        key = str(call_key or "").strip()
        entry = self._by_call.pop(key, None) if key else None

        canceled = False
        cancel_reason = ""
        err_text = detail or f"子代理调用已中止 (trigger={trigger})"
        state = STATE_UNKNOWN
        partial: Optional[Dict[str, Any]] = None
        sid_out = ""

        if entry is None:
            err_text = detail or f"子代理调用已中止 (trigger={trigger}), 无注册会话可查"
        else:
            canceled = entry.cancel_requested
            cancel_reason = entry.reason
            if canceled and cancel_reason:
                err_text = f"{err_text} (取消原因: {cancel_reason})"
            for sid in list(entry.sessions):
                _st, _pa = self._finalize_session(sid, trigger, err_text, canceled)
                if sid_out == "":
                    sid_out, state, partial = sid, _st, _pa
                # 摘除 session 索引
                if self._by_session.get(sid) is entry:
                    del self._by_session[sid]
            entry.sessions.clear()
            # entry 已从 _by_call pop, 无需再 prune

        # 拼 output — 与 M5 <task> XML 同风格, 主代理可直接读 state/partial
        _lines = [
            f"<{output_tag} state=\"{state}\" trigger=\"{trigger}\">",
            err_text,
            f"session={sid_out}" if sid_out else "session=(尚未创建)",
        ]
        if partial:
            _lines.append("<partial>")
            _lines.append(f"rounds_done={partial.get('rounds_done', '?')}")
            _lines.append(f"phase={partial.get('phase', '?')}")
            _lines.append(f"error={partial.get('error', '')}")
            _fr = partial.get("files_read") or []
            if _fr:
                _lines.append(f"files_read={len(_fr)}")
            _lines.append("</partial>")
        _lines.append(f"</{output_tag}>")

        logger.warning(
            f"M9 合成取消结果: trigger={trigger} call_key={key[:12] if key else ''} "
            f"session={sid_out or '-'} state={state} partial={'有' if partial else '无'}"
        )
        # M9: partial 键仅在真有断点时挂 — 守住 M5 既有契约 "无断点的结果不带
        # partial 键" (test_hard_timeout_does_not_get_partial 按键存在性断言)。
        _out = {
            "success": False,
            "error": err_text,
            "state": state,
            "session_id": sid_out,
            "canceled": canceled,
            "trigger": trigger,
            "output": "\n".join(_lines),
        }
        if partial is not None:
            _out["partial"] = partial
        return _out

    def _finalize_session(self, sid: str, trigger: str, err_text: str,
                          canceled: bool) -> "tuple":
        """把被掐断的会话补写成终态 (state=interrupted + partial), 返回 (state, partial)。

        best-effort: 读/写任何一步失败都只 debug, 绝不阻塞合成结果返回。
        """
        state = STATE_UNKNOWN
        partial: Optional[Dict[str, Any]] = None
        try:
            from .types import get_session_manager, _TERMINAL_STATES
        except Exception as e:
            logger.debug(f"M9 终态补写跳过 (types 不可用): {e}")
            return state, partial
        try:
            sess = get_session_manager().get(sid)
        except Exception as e:
            logger.debug(f"M9 终态补写跳过 (读会话失败 sid={sid}): {e}")
            sess = None
        if sess is None:
            return state, partial
        try:
            if sess.state not in _TERMINAL_STATES:
                sess.state = "interrupted"
                if not sess.error:
                    sess.error = err_text
                _p = sess.metadata.get("partial")
                if not isinstance(_p, dict) or not _p:
                    # M6 检查点的 rounds_done/phase 即部分结果 — 复用 partial 契约
                    _p = {
                        "rounds_done": int(sess.metadata.get("rounds_done", 0) or 0),
                        "phase": str(getattr(sess, "phase", "") or "blocked"),
                        "error": err_text,
                        "files_read": sess.metadata.get("files_touched", []),
                    }
                    sess.metadata["partial"] = _p
                partial = sess.metadata.get("partial")
                if not sess.end_time:
                    sess.end_time = time.time()
                try:
                    get_session_manager()._save_session(sess)
                except Exception as e:
                    logger.debug(f"M9 终态 JSON 落盘失败 (不影响返回): {e}")
                # C10 (2026-11-18): SQLite 终态回写退役 —— 子代理会话流水走 JSONL
                # 账本; 上方 session_manager._save_session JSON 终态落盘（M6 检查点）照旧。
                # 回滚 = 恢复旧块: StandardSessionDB().upsert(sid, "interrupted",
                #     parent_id=..., meta={"phase": ..., "trigger": ..., "canceled": ...})
            else:
                # 已终态: 不改写, 带出既有 partial (若在)
                partial = sess.metadata.get("partial") or None
            state = sess.state
        except Exception as e:
            logger.debug(f"M9 终态补写异常 (不影响返回): {e}")
            state = getattr(sess, "state", STATE_UNKNOWN)
        return state, partial

    # ── 观测/测试辅助 ───────────────────────────────────────

    def active_call_keys(self) -> List[str]:
        return list(self._by_call.keys())

    def active_session_ids(self) -> List[str]:
        return list(self._by_session.keys())

    def entry_count(self) -> int:
        return len(self._by_call)


# ════════════════════════════════════════════════════════════════
# 进程级单例 + 模块级便捷函数 (spawn / tool_handler / tool_executor 薄封装引用)
# ════════════════════════════════════════════════════════════════

_registry = CancelRegistry()


def get_cancel_registry() -> CancelRegistry:
    return _registry


def register_call(call_key: str = "") -> str:
    return _registry.register_call(call_key)


def register_session(session_id: str, call_key: str = "",
                     handle: Optional[Any] = None) -> None:
    _registry.register_session(session_id, call_key=call_key, handle=handle)


def release_call(call_key: str) -> None:
    _registry.release_call(call_key)


def release_session(session_id: str) -> None:
    _registry.release_session(session_id)


def mark_cancel_requested(key: str, reason: str = "") -> bool:
    return _registry.mark_cancel_requested(key, reason=reason)


def synthesize_canceled_result(call_key: str, trigger: str = TRIGGER_OUTER_TIMEOUT,
                               detail: str = "", output_tag: str = "task_error") -> Dict[str, Any]:
    return _registry.synthesize_canceled_result(
        call_key, trigger=trigger, detail=detail, output_tag=output_tag)
