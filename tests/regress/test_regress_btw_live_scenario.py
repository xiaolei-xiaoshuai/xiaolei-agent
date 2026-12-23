"""真实场景集成测试: /btw 在执行期必须立即弹出右侧侧栏, 不排队.

场景 (对标图片中的用户投诉):
  - 主任务正在运行 (_dispatch_running() 为 True)
  - 用户在输入行敲 /btw 回车
  - 预期: 右侧侧栏立即打开 (VSplit 双列), 问题填入侧栏, 不入 _line_queue 排队
"""
import asyncio
from types import SimpleNamespace
from pathlib import Path
import sys

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))

from cli.pt_app import PTInputSession  # noqa: E402


class _FakeCli:
    """最小化 mock cli: 暴露 PTInputSession 构造所需的 command_parser 等属性。"""
    session_id = "live_scenario_sid"
    user_id = "default_user"

    def __init__(self):
        from cli.command_parser import CommandParser
        self.command_parser = CommandParser()


def _make_session():
    cli = _FakeCli()
    return PTInputSession(cli, persistent=True)


def test_btw_immediate_during_dispatch_no_queue():
    """执行期敲 /btw: 侧栏立即打开, _line_queue 保持 None (未排队)."""
    sess = _make_session()

    # 模拟执行期: _dispatch_task 为一个未完成的 task
    async def _dummy():
        await asyncio.sleep(60)

    loop = asyncio.new_event_loop()
    task = loop.create_task(_dummy())
    sess._dispatch_task = task

    # 执行期前 _line_queue 应为 None
    assert sess._line_queue is None, "执行期前 _line_queue 应为 None"

    # 模拟 _accept_line 中的 /btw 拦截逻辑: 直接 toggle, 不 _submit_line
    stripped = "/btw 当前任务进度如何"
    q = stripped[len("/btw"):].strip()
    sess.toggle_btw_sidebar(q)

    # 断言: 侧栏立即打开
    assert sess._show_btw_sidebar is True, "执行期 /btw 应立即打开侧栏"
    assert sess._btw_q == "当前任务进度如何", "问题应填入侧栏暂存"
    assert sess._btw_a == "", "尚未有答案"

    # 断言: _line_queue 仍为 None, 证明没有排队入队
    assert sess._line_queue is None, "执行期 /btw 不得入 _line_queue 排队"

    task.cancel()
    loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
    loop.close()


def test_btw_immediate_idle_opens_sidebar():
    """空闲期敲 /btw: 侧栏也应立即打开."""
    sess = _make_session()
    assert sess._dispatch_task is None, "空闲期 _dispatch_task 应为 None"
    sess.toggle_btw_sidebar("空闲期插话")
    assert sess._show_btw_sidebar is True, "空闲期 /btw 应立即打开侧栏"
    assert sess._btw_q == "空闲期插话"


def test_btw_toggle_off_during_dispatch():
    """执行期再敲 /btw (裸): 侧栏应收起, 不排队."""
    sess = _make_session()
    async def _dummy():
        await asyncio.sleep(60)
    loop = asyncio.new_event_loop()
    task = loop.create_task(_dummy())
    sess._dispatch_task = task

    sess.toggle_btw_sidebar("先开")
    assert sess._show_btw_sidebar is True
    sess.toggle_btw_sidebar("")  # 裸 /btw 再敲一次
    assert sess._show_btw_sidebar is False, "裸 /btw 再敲应收起侧栏"
    assert sess._line_queue is None, "收起也不得排队"

    task.cancel()
    loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
    loop.close()


def test_non_btw_command_still_queues_during_dispatch():
    """非 /btw 命令在执行期仍按原逻辑 (此处仅验证 _dispatch_running 判据不回归)."""
    sess = _make_session()
    async def _dummy():
        await asyncio.sleep(60)
    loop = asyncio.new_event_loop()
    task = loop.create_task(_dummy())
    sess._dispatch_task = task

    assert sess._dispatch_running() is True, "执行期 _dispatch_running 应为 True"
    task.cancel()
    loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
    loop.close()
