"""回归守卫: TUI 事件循环停摆看门狗 (cli/tui_watchdog.py, 2026-12-17 现场基建)。

现场根因: 子代理执行期 TUI「按 esc 退不出、输入框输不进」= 事件循环被某帧卡死
(或终端态异常), 活进程已重启无栈可抓; 静态扫描把公共 async 路径全验干净, 堵点在
罕见路径。本看门狗是活性探针: 循环卡死超阈值 → 自动落诊断快照 (线程栈 + asyncio task
全貌), 把「间歇性无法静态复现的卡死」变成「可定位」事件。

本守卫验证看门狗**本身**是对的 (不依赖真实计时, 用 fake loop 确定性驱动):
  - 健康循环 → 探针按时回收, 不判停摆、不落快照;
  - 停摆循环 (探针收不到回执) → 判停摆 + 落一份快照 (含 task/thread 段);
  - 冷却窗口内同波停摆只落一份 (不刷屏);
  - 闭环/循环已销毁 → 静默不判停摆 (正常退出路径);
  - env XIAOLEI_TUI_LOOP_WATCHDOG=0 → 回滚关闭 (不起线程);
  - 真事件循环集成: 阻塞循环线程 → 真判停摆 + 快照里有该循环的 task。
"""

import asyncio
import threading
import time

from cli.tui_watchdog import TuiLoopWatchdog, watchdog_enabled


class FakeLoop:
    """最小 loop 替身: 决定 call_soon_threadsafe 的回调是否「被执行」。

    run_callbacks=True  → 健康循环 (回调即时执行, 探针能回收);
    run_callbacks=False → 停摆循环 (回调排进 pending 永不执行, 探针超时);
    closed=True         → 已关闭 (正常退出, 探针应静默)。
    """

    def __init__(self, closed=False, run_callbacks=False):
        self._closed = closed
        self._run = run_callbacks
        self._pending = []

    def is_closed(self):
        return self._closed

    def call_soon_threadsafe(self, cb, *args):
        if self._run:
            cb()
        else:
            self._pending.append(cb)


def _mk(tmp_path, **kw):
    kw.setdefault("dump_dir", str(tmp_path))
    return TuiLoopWatchdog(**kw)


def test_healthy_loop_probe_recovers_no_dump(tmp_path):
    wd = _mk(tmp_path, loop=FakeLoop(run_callbacks=True),
             interval=0.01, threshold=0.1, cooldown=0.5, enabled=True)
    assert wd._probe_once() is True, "健康循环探针应回收"
    assert wd.stall_count == 0
    assert wd.dump_paths == [], "健康不应落快照"
    assert wd.last_lag_s >= 0.0


def test_stalled_loop_detects_and_dumps(tmp_path):
    loop = FakeLoop(run_callbacks=False)
    wd = _mk(tmp_path, loop=loop,
             interval=0.01, threshold=0.05, cooldown=10.0, enabled=True)
    assert wd._probe_once() is False, "停摆循环探针应判停摆"
    assert wd.stall_count == 1
    assert len(wd.dump_paths) == 1, "停摆应落一份快照"
    snap = open(wd.dump_paths[0], encoding="utf-8").read()
    assert "停摆" in snap
    assert "asyncio tasks" in snap, "快照必须含 task 全貌段"
    assert "线程栈" in snap, "快照必须含线程栈段"
    assert "探针" in snap and "未回收" in snap


def test_cooldown_suppresses_repeat_dumps(tmp_path):
    wd = _mk(tmp_path, loop=FakeLoop(run_callbacks=False),
             interval=0.01, threshold=0.05, cooldown=10.0, enabled=True)
    wd._probe_once()
    wd._probe_once()  # 同波停摆, 冷却内
    assert wd.stall_count == 2, "两次都判停摆"
    assert len(wd.dump_paths) == 1, "冷却窗口内只落一份, 不刷屏"


def test_closed_loop_is_silent(tmp_path):
    wd = _mk(tmp_path, loop=FakeLoop(closed=True),
             interval=0.01, threshold=0.05, enabled=True)
    assert wd._probe_once() is True, "闭环是正常退出, 不判停摆"
    assert wd.stall_count == 0 and wd.dump_paths == []


def test_env_off_disables_watchdog(monkeypatch, tmp_path):
    monkeypatch.setenv("XIAOLEI_TUI_LOOP_WATCHDOG", "0")
    assert watchdog_enabled() is False
    wd = TuiLoopWatchdog(FakeLoop(run_callbacks=False), dump_dir=str(tmp_path))
    assert wd.enabled is False, "默认 enabled=None 读 env → off"
    wd.start()
    assert wd.running is False, "off 时 start() 不起线程 (回滚路径)"
    # 显式 enabled=True 仍可强开 (测试/排障)。
    wd2 = TuiLoopWatchdog(FakeLoop(run_callbacks=False),
                          dump_dir=str(tmp_path), enabled=True)
    assert wd2.enabled is True


def test_real_loop_blocked_detects_stall(tmp_path):
    """真事件循环集成: 把循环线程卡住 → 探针真超时 → 落快照, 且快照里有该循环 task。"""
    loop = asyncio.new_event_loop()
    loop_ready = threading.Event()
    loop_thread = threading.Thread(
        target=lambda: (loop.call_soon(loop_ready.set), loop.run_forever()),
        daemon=True,
    )
    loop_thread.start()
    assert loop_ready.wait(timeout=5.0), "loop 未起来"

    wd = TuiLoopWatchdog(loop, interval=0.1, threshold=0.4,
                         cooldown=30.0, dump_dir=str(tmp_path))
    wd.start()
    try:
        # 先等一次健康探针 (确认真能回收), 再阻塞循环线程 1.2s (> threshold 0.4s)。
        time.sleep(0.3)
        assert wd.stall_count == 0, "阻塞前不应判停摆"
        # 把一个阻塞回调排进循环 → 循环线程被卡 1.2s, 期间探针收不到回执。
        loop.call_soon_threadsafe(time.sleep, 1.2)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and wd.stall_count == 0:
            time.sleep(0.05)
        assert wd.stall_count >= 1, "阻塞循环线程后应判停摆"
        assert len(wd.dump_paths) >= 1
        snap = open(wd.dump_paths[0], encoding="utf-8").read()
        assert "asyncio tasks" in snap
    finally:
        wd.stop()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5.0)
        loop.close()


def test_start_stop_idempotent(tmp_path):
    wd = TuiLoopWatchdog(FakeLoop(run_callbacks=True),
                         interval=0.01, threshold=0.05, dump_dir=str(tmp_path))
    wd.start()
    assert wd.running is True
    wd.start()  # 幂等, 不重复起线程
    wd.stop()
    assert wd.running is False
    wd.stop()  # 再 stop 不抛
