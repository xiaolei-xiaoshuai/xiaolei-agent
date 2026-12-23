"""provider 健康心跳 + 进程内请求队列 (2026-10-20)。

# 为什么需要

并发一多就被 provider 限流是**常态**, 不该因为"撞了几次 429"就判它挂了:
- 4 个子代理同时发 7k prompt → provider 侧排队, TTFT 从 10s 膨胀到 68s;
- 各自重试 → 自己把自己限死 (实测最挤的 10 秒里塞了 22 次失败)。

# 两个东西

1. **心跳** (`ProviderHeartbeat`): 记每个 provider "最近一次真成功"的时间。
   判定规则 (用户 2026-10-20 拍板, 窗口 3 分钟):
   - 正在失败, 但 3 分钟内**有任何一个调用成功** → 队列在走, 继续等;
     主代理/子代理/记忆/总结共用同一个出口, 所以"并发多"反而是优势;
   - 正在失败, 且 3 分钟内**一次成功都没有** → 判定"限流且排队不动", 交故障转移;
   - 停电已进入慢性阶段 (成功只是零星续命) → 绝对上限 (默认 10 分钟) 兜底,
     不许被一个可有可无的小请求无限续命。
2. **FIFO 队列** (`FifoGate`): 同 provider 的请求按到达顺序排队。
   旧实现 (`llm_backend.provider_inflight`) 是"计数 + 轮询抢位", 谁抢到算谁的,
   不保证公平; 这里补上先来后到 + 可取消。

# 设计约束 (本仓库踩过的坑, 勿改)

- **不建模块级 `asyncio.Queue` / `asyncio.Semaphore`**: 它们绑事件循环, 第二次
  `asyncio.run()` 会 RuntimeError("bound to a different event loop")。
  这里用 `threading.Lock` + heap + `asyncio.sleep` 轮询, 跨 loop 安全。
- **排队超时 fail-open**: 削峰可以失效, 但绝不把"排队"变成"卡死"。
- **可取消**: 调用方被取消 (Esc / 子代理超时) 时把票从队里摘掉,
  否则"幽灵请求"还会发出去烧额度。
- **不增加容量**: provider 只给 N RPM, 队列只让等待有序, 不会更快。
  所以"心跳判死 + 换模型"这层保底必须在。

守卫: tests/regress/test_regress_provider_heartbeat_stall.py
      tests/regress/test_regress_provider_fifo_queue.py
"""

from __future__ import annotations

import asyncio
import contextvars
import heapq
import os
from contextlib import asynccontextmanager
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

# ── 默认参数 (env 可调) ────────────────────────────────────────────────
_HEARTBEAT_WINDOW_DEFAULT = 180.0   # 3 分钟: 这么久零成功 → 判定排队不动
_STALL_CAP_DEFAULT = 600.0          # 10 分钟: 慢性停电的绝对上限
_QUEUE_LIMIT_DEFAULT = 2            # 同 provider 在飞上限 (0 = 关闭队列)
_QUEUE_PATIENCE_DEFAULT = 90.0      # 排队耐心, 到点 fail-open 放行
_POLL_S = 0.02


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except Exception:
        return default


def heartbeat_window() -> float:
    """心跳窗口 (秒): 这么久一次成功都没有 → 判定排队不动。"""
    return max(1.0, _env_float("XIAOLEI_PROVIDER_HEARTBEAT_WINDOW",
                               _HEARTBEAT_WINDOW_DEFAULT))


def stall_abs_cap() -> float:
    """绝对上限 (秒): 慢性停电最多靠零星成功续这么久。"""
    return max(heartbeat_window(),
               _env_float("XIAOLEI_PROVIDER_STALL_CAP", _STALL_CAP_DEFAULT))


def queue_limit() -> int:
    """同 provider 在飞上限; 0/负数 = 关闭队列 (回滚开关)。

    测试环境 (`XIAOLEI_TEST_MODE=1`) 默认关闭: 队列是削峰机制, 不该让单测里的
    假 client 互相排队 (会让本来瞬间完成的用例等满 patience)。
    显式设了 `XIAOLEI_PROVIDER_QUEUE` 时以显式值为准 —— 队列守卫测试靠这个开闸。
    """
    _raw = os.environ.get("XIAOLEI_PROVIDER_QUEUE")
    if _raw is None:
        if str(os.environ.get("XIAOLEI_TEST_MODE", "")).strip() in ("1", "true", "True"):
            return 0
        return _QUEUE_LIMIT_DEFAULT
    try:
        return max(0, int(_raw))
    except Exception:
        return _QUEUE_LIMIT_DEFAULT


def queue_patience() -> float:
    """排队耐心上限 (秒): 到点 fail-open, 不把排队升级成卡死。"""
    return max(1.0, _env_float("XIAOLEI_PROVIDER_QUEUE_PATIENCE",
                               _QUEUE_PATIENCE_DEFAULT))


# ── 修⑤ (2026-11-04, P1-2): 慢熔断旋钮 ─────────────────────────────────
# 弱 provider「慢但一直成功」现场: 心跳只看成功与否 (Agnes 40~128s/次全 ok
# → 绿灯 → 不故障转移), 节点预算内有效产出机会不足。修⑤ 在 note_success
# 记每次成功延迟, 按窗口算 p95, 连续 N 窗 p95 > 阈值 → 降并发 + 告警。
# 默认 p95 > 90s 持续 2 窗 (180s) 触发; <=0 关闭。
_SLOW_WINDOW_DEFAULT = 90.0    # p95 阈值 (秒), <=0 关闭慢熔断
_SLOW_STREAK_DEFAULT = 2       # 连续触发窗口数, <1 关闭


def slow_window_threshold() -> float:
    """慢熔断 p95 阈值 (秒)。<=0 关闭慢熔断 (回滚老行为)。"""
    try:
        return float(os.environ.get("XIAOLEI_PROVIDER_SLOW_WINDOW",
                                   str(_SLOW_WINDOW_DEFAULT)))
    except (TypeError, ValueError):
        return _SLOW_WINDOW_DEFAULT


def slow_streak_windows() -> int:
    """慢熔断需连续触发的窗口数。<1 关闭。"""
    try:
        return int(os.environ.get("XIAOLEI_PROVIDER_SLOW_STREAK",
                                 str(_SLOW_STREAK_DEFAULT)))
    except (TypeError, ValueError):
        return _SLOW_STREAK_DEFAULT


# ══════════════════════════════════════════════════════════════════════
# 心跳
# ══════════════════════════════════════════════════════════════════════
class ProviderHeartbeat:
    """记"这个 provider 最近一次真成功是什么时候" (线程锁保护, 不绑 loop)。

    三个时间戳的语义 (别混):
      - `_streak_start`: 本轮**连续失败**起点, 一有成功就清 (零成功窗口用它判);
      - `_last_fail`   : 上一次失败的时刻, 用来判断"中间到底安静过没有";
      - `_outage_start`: 本次**停电**起点, 只有当"安静够久" (>= 窗口没再失败)
                         或真正恢复时才清 —— 零星成功**不能**把它清零,
                         否则一个 50ms 的小请求能把硬上限永久架空。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_ok: Dict[str, float] = {}
        self._streak_start: Dict[str, float] = {}   # 本轮连续失败起点 (成功即清)
        self._last_fail: Dict[str, float] = {}      # 上一次失败时刻
        self._outage_start: Dict[str, float] = {}   # 本次"停电"起点 (不轻易清)
        self._chronic: set = set()
        self._ok_total: Dict[str, int] = {}
        self._fail_total: Dict[str, int] = {}
        # 修⑤ (2026-11-04): 成功延迟环形缓冲 (供慢熔断 p95 窗口判定)
        # key=provider, value=[(时刻, 延迟秒), ...] — note_success 记入,
        # 按 heartbeat_window 修剪; slow_state 按窗口分段算 p95。
        self._success_latencies: Dict[str, List[Tuple[float, float]]] = {}
        # 慢熔断连续窗口计数 (慢的窗口段计数, 快则清零)
        self._slow_streak: Dict[str, int] = {}

    # ── 记录 ──────────────────────────────────────────────────────
    def note_success(self, provider: Optional[str], now: Optional[float] = None,
                     latency_s: Optional[float] = None) -> None:
        p = provider or "default"
        _now = time.monotonic() if now is None else now
        with self._lock:
            self._last_ok[p] = _now
            self._streak_start.pop(p, None)
            self._ok_total[p] = self._ok_total.get(p, 0) + 1
            _last_fail = self._last_fail.get(p)
            _out = self._outage_start.get(p)
            if _last_fail is None or (_now - _last_fail) >= heartbeat_window():
                # 距离上次失败已经安静够久 → 真的恢复了, 关掉停电计时
                self._outage_start.pop(p, None)
                self._chronic.discard(p)
            elif _out is not None and (_now - _out) >= heartbeat_window():
                # 故障还在持续 (刚刚才失败过), 这次成功只是"续命":
                # 进慢性阶段 —— 停电计时继续走, 到硬上限照样判死
                self._chronic.add(p)
            # 修⑤ (2026-11-04): 记成功延迟供慢熔断 p95 窗口判定
            # 保留最近 2×heartbeat_window 内的成功延迟 (慢熔断按 2 段判定,
            # 每段 = 一个窗口; 修剪到 2 窗口防无限增长)
            if latency_s is not None:
                self._success_latencies.setdefault(p, []).append((_now, latency_s))
                _w = heartbeat_window()
                _cutoff = _now - 2 * _w
                self._success_latencies[p] = [
                    (t, d) for t, d in self._success_latencies[p] if t >= _cutoff
                ]

    def note_failure(self, provider: Optional[str], now: Optional[float] = None) -> None:
        p = provider or "default"
        _now = time.monotonic() if now is None else now
        with self._lock:
            _last_fail = self._last_fail.get(p)
            if _last_fail is None or (_now - _last_fail) >= heartbeat_window():
                # 中间安静过 (或第一次失败) → 开一段新的停电, 旧计时作废
                self._outage_start[p] = _now
                self._chronic.discard(p)
            elif p not in self._outage_start:
                self._outage_start[p] = _now
            self._last_fail[p] = _now
            self._streak_start.setdefault(p, _now)
            self._fail_total[p] = self._fail_total.get(p, 0) + 1

    # ── 查询 ──────────────────────────────────────────────────────
    def state(self, provider: Optional[str], now: Optional[float] = None,
              window: Optional[float] = None, cap: Optional[float] = None) -> Dict[str, Any]:
        """返回该 provider 的心跳状态。

        stalled=True 的两个理由:
          - ``queue_stalled``: 连续失败已 >= 窗口, 期间零成功 (排队不动);
          - ``absolute_cap``: 慢性停电总时长已到硬上限 (零星成功续不动了)。
        """
        p = provider or "default"
        _now = time.monotonic() if now is None else now
        _w = heartbeat_window() if window is None else window
        _cap = stall_abs_cap() if cap is None else cap
        with self._lock:
            _ok = self._last_ok.get(p)
            _st = self._streak_start.get(p)
            _out = self._outage_start.get(p)
            _chronic = p in self._chronic
            _ok_total = self._ok_total.get(p, 0)
            _fail_total = self._fail_total.get(p, 0)
        failing_s = None if _st is None else _now - _st
        outage_s = None if _out is None else _now - _out
        ok_age_s = None if _ok is None else _now - _ok
        stalled, reason = False, ""
        if failing_s is not None and failing_s >= _w:
            stalled, reason = True, "queue_stalled"
        if _chronic and outage_s is not None and outage_s >= _cap:
            stalled, reason = True, "absolute_cap"
        return {
            "provider": p,
            "stalled": stalled,
            "reason": reason,
            "window": _w,
            "cap": _cap,
            "last_ok_age_s": ok_age_s,
            "failing_s": failing_s,
            "outage_s": outage_s,
            "chronic": _chronic,
            # "队列在走": 窗口内还有成功 (限流只是排队, 不是挂了)
            "moving": bool(ok_age_s is not None and ok_age_s <= _w),
            "ok_total": _ok_total,
            "fail_total": _fail_total,
        }

    def stalled_providers(self) -> List[str]:
        """当前判定为"排队不动"的 provider 名单 (给用户提示用)。"""
        with self._lock:
            names = set(self._last_ok) | set(self._streak_start)
        return [n for n in sorted(names) if self.state(n)["stalled"]]

    def slow_state(self, provider: Optional[str], now: Optional[float] = None) -> Dict[str, Any]:
        """修⑤ (2026-11-04): 慢熔断判定 — 窗口内成功延迟 p95 + 连续慢窗口数。

        返回 dict:
          - ``slow_stalled``: 连续 N 窗 p95 > 阈值 → True (降并发/告警);
          - ``p95_s``: 窗口内成功延迟 p95 (无成功 → None);
          - ``slow_streak``: 当前连续慢窗口数;
          - ``threshold`` / ``windows``: 判据参数 (env 当前值)。

        判定: 窗口 = heartbeat_window()。把窗口内的成功延迟按时间分段,
        每段样本数 >= 3 才算 p95 (< 3 → None, 防单次慢调用误触发);
        连续 N 个有样本段 p95 > threshold → slow_stalled=True;
        某段快 (p95 <= threshold) → 清零 streak。
        """
        p = provider or "default"
        _now = time.monotonic() if now is None else now
        _threshold = slow_window_threshold()
        _streak_needed = slow_streak_windows()
        with self._lock:
            _samples = list(self._success_latencies.get(p, []))
            _w = heartbeat_window()
        # 窗口内无样本 → 无慢判定 (streak 清零)
        if not _samples:
            with self._lock:
                self._slow_streak[p] = 0
            return {
                "provider": p, "slow_stalled": False, "p95_s": None,
                "slow_streak": 0, "threshold": _threshold,
                "windows": _streak_needed,
            }
        # 按窗口分段 (窗口 = heartbeat_window), 算每段 p95 + 样本数
        _segs = self._slow_segs_p95(_samples, _w, _now)
        # _segs: 段 0 = 最旧, 段 N-1 = 最新
        # 连续慢窗口判定: 从最新段 (N-1) 往回逐段检查 p95 > threshold 且样本 >= 3
        _slow_run = 0
        for _k in range(len(_segs) - 1, -1, -1):
            _vals = _segs[_k]
            if not _vals:
                # 段无样本 → 跳过 (不清 streak, 也不累加)
                continue
            if len(_vals) < 3:
                # 样本太少不判 (防单次慢调用误触发)
                continue
            _p95 = sorted(_vals)[-1]  # 小样本近似 p95 = max
            if _p95 > _threshold:
                _slow_run += 1
            else:
                _slow_run = 0  # 快段清零
                break
        # 更新连续慢计数
        with self._lock:
            self._slow_streak[p] = _slow_run
            _cur_streak = _slow_run
            # p95_s = 窗口内所有样本的 p95 (无样本 → None)
            _all_vals = [d for t, d in _samples]
            if _all_vals:
                _sorted = sorted(_all_vals)
                _p95_all = _sorted[min(len(_sorted) - 1, int(len(_sorted) * 0.95))]
            else:
                _p95_all = None
        _slow_stalled = (
            _threshold > 0 and _streak_needed >= 1
            and _cur_streak >= _streak_needed
        )
        return {
            "provider": p,
            "slow_stalled": _slow_stalled,
            "p95_s": _p95_all,
            "slow_streak": _cur_streak,
            "threshold": _threshold,
            "windows": _streak_needed,
        }

    @staticmethod
    def _slow_segs_p95(samples, window: float, now: float) -> List[List[float]]:
        """把成功延迟按 window 分段, 返回每段样本列表 (空段 → [])。

        段索引: k = int(age // window), age = now - t。
        k=0 是**最新段** [now-w, now), k=1 是 [now-2w, now-w), ...
        返回 list 的下标 0 = 最旧段, 下标 N-1 = 最新段 (按 k 倒序)。
        每段保留原始延迟值列表供 slow_state 按样本数 + p95 判定。
        """
        if window <= 0:
            return []
        # 最多取最近 8 段 (默认 2 窗 streak 只需 2 段, 8 段留足余量)
        _n_segs = 8
        # 先按 k 分桶 (k 从 0 起: 0=最新, 越大=越旧)
        _buckets: Dict[int, List[float]] = {}
        for t, d in samples:
            _age = now - t
            if _age < 0:
                continue
            _k = int(_age // window)
            if _k >= _n_segs:
                continue  # 超出最近 N 段, 丢弃
            _buckets.setdefault(_k, []).append(d)
        # 反转: 返回列表[0] = 最旧 (k 最大), 列表[-1] = 最新 (k=0)
        _all_ks = list(range(_n_segs - 1, -1, -1))
        return [_buckets.get(k, []) for k in _all_ks]

    def slow_providers(self, now: Optional[float] = None) -> List[str]:
        """当前 slow_stalled=True 的 provider 名单 (降并发/告警用)。

        对每个有成功延迟记录的 provider 调 slow_state(now), 返回 slow_stalled=True
        的那些。now 不传 = 当前时刻 (time.monotonic())。
        """
        with self._lock:
            names = list(self._success_latencies.keys())
        _now = time.monotonic() if now is None else now
        return [n for n in names if self.slow_state(n, now=_now)["slow_stalled"]]

    def reset(self) -> None:
        with self._lock:
            self._last_ok.clear()
            self._streak_start.clear()
            self._last_fail.clear()
            self._outage_start.clear()
            self._chronic.clear()
            self._ok_total.clear()
            self._fail_total.clear()
            self._success_latencies.clear()
            self._slow_streak.clear()


# ══════════════════════════════════════════════════════════════════════
# FIFO 队列
# ══════════════════════════════════════════════════════════════════════
class FifoGate:
    """per-provider 先来后到队列 (heap: 优先级, 票号)。

    - 入队拿一张票, 只轮到队头且有槽位才放行; 其余 `asyncio.sleep` 轮询。
    - 取消/超时把票摘掉 (可取消), 超时则 fail-open 放行但不占槽。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._active: Dict[str, int] = {}
        self._peak: Dict[str, int] = {}
        self._heap: Dict[str, List[Tuple[int, int]]] = {}   # provider -> [(-prio, ticket)]
        self._ticket_provider: Dict[int, str] = {}
        self._overflow = 0
        self._cancelled = 0
        self._granted = 0

    # ── 内部 (全部在锁内) ────────────────────────────────────────
    def _new_ticket(self, provider: str, priority: int) -> int:
        with self._lock:
            self._seq += 1
            _t = self._seq
            heapq.heappush(self._heap.setdefault(provider, []), (-priority, _t))
            self._ticket_provider[_t] = provider
            return _t

    def _try_grant(self, provider: str, ticket: int, limit: int) -> Optional[bool]:
        """True=拿到槽; False=还没轮到/没空位; None=票已不在队里。"""
        with self._lock:
            _heap = self._heap.get(provider) or []
            if ticket not in self._ticket_provider:
                return None
            if not _heap or _heap[0][1] != ticket:
                return False                      # 不是队头 (先来后到)
            if self._active.get(provider, 0) >= limit:
                return False
            heapq.heappop(_heap)
            self._ticket_provider.pop(ticket, None)
            _n = self._active.get(provider, 0) + 1
            self._active[provider] = _n
            if _n > self._peak.get(provider, 0):
                self._peak[provider] = _n
            self._granted += 1
            return True

    def _drop(self, ticket: int) -> bool:
        """把票从队里摘掉 (取消/超时)。返回是否真摘到了。"""
        with self._lock:
            _p = self._ticket_provider.pop(ticket, None)
            if _p is None:
                return False
            _heap = self._heap.get(_p)
            if _heap:
                _heap[:] = [it for it in _heap if it[1] != ticket]
                heapq.heapify(_heap)
            return True

    # ── 对外 ────────────────────────────────────────────────────
    async def acquire(self, provider: Optional[str], priority: int = 0,
                      patience: Optional[float] = None) -> bool:
        """排队等槽。True=持槽 (用完必须 release); False=闸门关闭或 fail-open 放行。"""
        _limit = queue_limit()
        if _limit <= 0:
            return False
        _p = provider or "default"
        _patience = queue_patience() if patience is None else patience
        _ticket = self._new_ticket(_p, priority)
        _t0 = time.monotonic()
        try:
            while True:
                _r = self._try_grant(_p, _ticket, _limit)
                if _r is True:
                    return True
                if _r is None:                    # 票被别人摘走 → 当作放行
                    return False
                if _patience is not None and (time.monotonic() - _t0) >= _patience:
                    # fail-open: 削峰可以失效, 但不能把排队变成卡死
                    self._drop(_ticket)
                    with self._lock:
                        self._overflow += 1
                    return False
                await asyncio.sleep(_POLL_S)
        except BaseException:
            # 取消 (Esc / 子代理超时) → 摘票, 别留下"幽灵请求"
            if self._drop(_ticket):
                with self._lock:
                    self._cancelled += 1
            raise

    def release(self, provider: Optional[str]) -> None:
        _p = provider or "default"
        with self._lock:
            _n = self._active.get(_p, 0)
            if _n <= 1:
                self._active.pop(_p, None)
            else:
                self._active[_p] = _n - 1

    def depth(self, provider: Optional[str] = None) -> int:
        with self._lock:
            if provider is not None:
                return len(self._heap.get(provider or "default") or [])
            return sum(len(h) for h in self._heap.values())

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "limit": queue_limit(),
                "active": dict(self._active),
                "peak": dict(self._peak),
                "queued": {p: len(h) for p, h in self._heap.items() if h},
                "granted": self._granted,
                "overflow": self._overflow,
                "cancelled": self._cancelled,
            }

    def reset(self) -> None:
        with self._lock:
            self._seq = 0
            self._active.clear()
            self._peak.clear()
            self._heap.clear()
            self._ticket_provider.clear()
            self._overflow = self._cancelled = self._granted = 0


# ── 单例 (无 loop 绑定, 可跨 asyncio.run) ─────────────────────────────
HEARTBEAT = ProviderHeartbeat()
GATE = FifoGate()

# 重入标记: 队列槽里再走一次 chat() (故障转移/自调用) 不能二次排队 → 死锁。
# 记的是**持有槽位的那一个 asyncio Task**, 不是布尔值 —— ContextVar 会被
# `create_task` 复制给子任务, 用布尔值会让"父任务持槽时新建的子代理"整条绕过队列。
_SLOT_OWNER: contextvars.ContextVar[Optional[object]] = contextvars.ContextVar(
    "xiaolei_provider_slot_owner", default=None)

# ── 谁在排队 (2026-10-20: 主代理优先) ─────────────────────────────────
# 主代理 = 用户眼前那把活, 子代理 = 可以慢一点的并行探查。同一条队列里,
# 主代理的请求必须能插到子代理前面, 否则 4 个子代理一涌, 用户要干等两三分钟。
#
# 角色用 ContextVar 传: `spawn_subagent` 起跑时会调 `cancel_registry.register_session`
# (只有子代理走这条路, 主代理不走) —— 那里打个标, 子代理任务里后续所有 LLM 调用
# (含它创建的孙任务) 自动降优先级, 不需要 LLM 调用点自己传参。
MAIN_PRIORITY = 10
SUBAGENT_PRIORITY = 0
_AGENT_ROLE: contextvars.ContextVar[str] = contextvars.ContextVar(
    "xiaolei_agent_role", default="main")


def mark_agent_role(role: str) -> None:
    """标记当前任务 (及它随后创建的子任务) 的调度角色。"""
    _AGENT_ROLE.set("subagent" if role != "main" else "main")


def agent_role() -> str:
    return _AGENT_ROLE.get()


def clear_agent_role() -> None:
    """还原成主代理 (子代理会话全部释放后调用, 防止标记泄漏到父任务)。"""
    _AGENT_ROLE.set("main")


def role_priority() -> int:
    """当前角色的排队优先级 (主代理高, 子代理低)。"""
    return MAIN_PRIORITY if _AGENT_ROLE.get() == "main" else SUBAGENT_PRIORITY


@asynccontextmanager
async def provider_queue_slot(provider: Optional[str], priority: Optional[int] = None):
    """`async with provider_queue_slot("agnes")` — 同 provider 先来后到。

    priority 不传就按角色自动取 (主代理 MAIN_PRIORITY / 子代理 SUBAGENT_PRIORITY)。
    yield 的是 bool: True=持槽, False=闸门关闭/fail-open/重入 (都无需 release)。
    """
    _task = asyncio.current_task()
    if _task is not None and _SLOT_OWNER.get() is _task:
        yield False                           # 同一任务重入: 已经有槽, 直接放行
        return
    _prio = role_priority() if priority is None else priority
    _token = _SLOT_OWNER.set(_task)
    _holds = False
    try:
        _holds = await GATE.acquire(provider, priority=_prio)
        yield _holds
    finally:
        _SLOT_OWNER.reset(_token)
        if _holds:
            GATE.release(provider)


def reset_all() -> None:
    """测试用: 清空心跳与队列单例。"""
    HEARTBEAT.reset()
    GATE.reset()
