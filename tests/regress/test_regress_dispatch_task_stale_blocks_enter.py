"""回归守卫: _dispatch_task 残留导致 ENTER 假死锁 (2026-11-17 用户现场)。

现场: TUI 能打字但 ENTER 发不出消息, 底栏显示"就绪" (spinner 信号源 ≠ _dispatch_task)。
根因: 某条 handler 异常退出路径没清 _dispatch_task, 残留非 None task →
      _dispatch_running() 误判"执行中" → 后续 ENTER 全被当"排队"处理 → 死锁。

守卫锁定:
  1. _dispatch_running(): done 的 task 不算"正在跑" (放行 ENTER, 不排队)。
  2. _dispatch_running(): 非 None 且未 done 的 task 才算"正在跑" (保留排队语义)。
  3. repl.py 循环开头防御性清理 _dispatch_task (set_dispatch_task(None) 在设新 task 前)。
"""
import asyncio
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_PTAPP = _REPO / "cli" / "pt_app.py"
_REPL = _REPO / "cli" / "repl.py"


def _make_session():
    """构造最小 PTInputSession stub (不启动 app, 只测 _dispatch_running 逻辑)。"""
    import cli.pt_app as pa
    s = pa.PTInputSession.__new__(pa.PTInputSession)
    s._dispatch_task = None
    return s


class TestDispatchRunningDoneTask:
    def test_done_task_not_running(self):
        """done 的 task (残留) 不算正在跑 — 放行 ENTER。"""
        from cli.pt_app import PTInputSession
        s = _make_session()
        loop = asyncio.new_event_loop()
        task = loop.create_task(asyncio.sleep(0))
        loop.run_until_complete(task)
        loop.close()
        s._dispatch_task = task  # 已完成 task 残留
        assert s._dispatch_running() is False, "done task 应放行 ENTER (不排队)"

    def test_none_task_not_running(self):
        from cli.pt_app import PTInputSession
        s = _make_session()
        s._dispatch_task = None
        assert s._dispatch_running() is False

    def test_pending_task_running(self):
        """未 done 的 task (真在跑) 仍算正在跑 — 保留排队语义。"""
        s = _make_session()
        loop = asyncio.new_event_loop()
        task = loop.create_task(asyncio.sleep(30))  # 长任务, 不会立刻 done
        s._dispatch_task = task
        try:
            assert s._dispatch_running() is True, "未完成 task 应判'执行中' (排队语义保留)"
        finally:
            task.cancel()
            loop.close()


class TestReplDefensiveClear:
    def test_loop_starts_with_clear(self):
        """repl.py 循环开头先 set_dispatch_task(None) 再设新 task。"""
        src = _REPL.read_text(encoding="utf-8")
        # 找 set_dispatch_task(asyncio.current_task()) 调用点, 其前一行应是 set_dispatch_task(None)
        lines = src.splitlines()
        for i, ln in enumerate(lines):
            if "set_dispatch_task(asyncio.current_task())" in ln:
                # 前 3 行内应有 set_dispatch_task(None)
                prev = "\n".join(lines[max(0, i - 3):i])
                assert "set_dispatch_task(None)" in prev, (
                    "设新 dispatch task 前应防御性清一次 (防残留假死锁)"
                )
                return
        raise AssertionError("repl.py 找不到 set_dispatch_task(asyncio.current_task()) 调用点")
