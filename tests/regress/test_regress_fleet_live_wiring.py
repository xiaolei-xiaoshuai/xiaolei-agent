"""执行期智能体视图覆盖层 — 接线与门控 no-op 回归守卫。

根因 (2026-10-13): ← 键切智能体视图此前只在 pt-app "等待输入且输入行为空" 时可用
(见 cli/pt_app.py fleet 绑定门 `not self._input_buffer.text`), 执行期间终端无任何
按键通道 — spinner 的 "esc to interrupt" 只是打印文案没人读键, 用户反馈"执行过程中
没法用, TUI 设计不好"。修复: cli/fleet_live.py (按键侦听线程 + alt-screen 覆盖层,
纯 stdlib; 线程只转发键名绝不碰 bus) + 接线。

接线面变更 (2026-10-13 当日二次修复, 原 repl.py 包法迁移至此): 守卫 owner 从
cli/repl.py 自然语言分支移入 cli/handlers/chat_handler.py 的 handle_smart_request /
handle_smart_request_with_history — 因为 one-shot argv (xiaolei "任务")、/agent·/chat·
/smart 命令、session 续接等入口同样跑 handle_smart_request, 只包 REPL 会漏掉全部
其它入口 (用户实跑 "生成分析报告" 看不到覆盖层的根因)。重入 (澄清弹窗重跑) 由
fleet_live._ACTIVE_GUARD 哨兵 passive 化。

守卫目标 (先红后绿, 最小面):
  1. 源读断言 (chat_handler.py): guard = _fleet_live_guard() / async with guard:
     行必须在 agent.execute(task) 行之前 — 包住执行期。两处 (with_history + smart_request)。
  2. XIAOLEI_FLEET_LIVE=0: guard 不进 termios (tcgetattr 哨兵不触) — 硬开关可关。
  3. 非 TTY stdin: guard 不进 termios 不起线程 — 管道/批处理/CI 自动 no-op。
"""
import asyncio
import threading
from pathlib import Path

import termios

REPO_ROOT = Path(__file__).resolve().parents[2]
CHAT_HANDLER_PY = REPO_ROOT / "cli" / "handlers" / "chat_handler.py"


def _line_no(content: str, needle: str) -> int:
    for i, line in enumerate(content.splitlines()):
        if needle in line:
            return i
    raise AssertionError(f"chat_handler.py 未找到 {needle!r} — 接线被移动或丢失")


def test_chat_handler_guard_wraps_execute():
    """两处 agent.execute(task) 前都必须有 guard 创建 + async with (包执行期)。

    迁移自原 test_repl_guard_wraps_smart_request_execution (repl.py 源读) —
    接线语义变更 (owner 下移到 handler 覆盖全部入口), 按回归约定迁移并注明。
    """
    content = CHAT_HANDLER_PY.read_text(encoding="utf-8")
    lines = content.splitlines()
    gs = [i for i, ln in enumerate(lines) if "guard = _fleet_live_guard()" in ln]
    ws = [i for i, ln in enumerate(lines) if "async with guard:" in ln]
    es = [i for i, ln in enumerate(lines) if "result = await agent.execute(task)" in ln]
    assert len(gs) == len(ws) == len(es) == 2, (
        f"期望 handle_smart_request/_with_history 两处各包一次, 实际 "
        f"guard={len(gs)} with={len(ws)} exec={len(es)}")
    for i in range(len(es)):
        assert gs[i] < ws[i] < es[i], (
            f"方法 {i + 1} 接线行序错误: guard={gs[i] + 1} with={ws[i] + 1} exec={es[i] + 1} "
            f"(with 必须在 exec 前 — 否则覆盖层不在执行期)")


class _SentinelTcgetattrError(Exception):
    pass


def _install_termios_sentinel(monkeypatch):
    """tcgetattr/tcsetattr/setcbreak 全打哨兵 — 任一触碰即测试失败。"""
    def _boom(*_a, **_kw):
        raise _SentinelTcgetattrError("termios 不应在 no-op 门控路径被触碰")
    monkeypatch.setattr(termios, "tcgetattr", _boom)
    monkeypatch.setattr(termios, "tcsetattr", _boom)
    import tty
    monkeypatch.setattr(tty, "setcbreak", _boom)


def test_env_off_guard_noop(monkeypatch):
    """XIAOLEI_FLEET_LIVE=0 → no-op 上下文, 不碰 termios 不起线程。"""
    monkeypatch.setenv("XIAOLEI_FLEET_LIVE", "0")
    _install_termios_sentinel(monkeypatch)
    from cli.fleet_live import _NoopGuard, fleet_live_guard

    guard = fleet_live_guard()
    assert isinstance(guard, _NoopGuard)

    async def _run():
        async with guard:
            await asyncio.sleep(0)

    asyncio.run(_run())
    assert "fleet-live-keys" not in [t.name for t in threading.enumerate()], \
        "no-op 门控不起键读线程"


def test_non_tty_guard_noop(monkeypatch):
    """stdin 非 TTY (管道/批处理) → no-op, 不碰 termios。"""
    monkeypatch.delenv("XIAOLEI_FLEET_LIVE", raising=False)

    class _Pipe:
        def isatty(self):
            return False

        def write(self, *args):  # 排空任何误写 — 本测试零写断言
            return 0

    import sys
    monkeypatch.setattr(sys, "stdin", _Pipe())
    monkeypatch.setattr(sys, "stdout", _Pipe())
    _install_termios_sentinel(monkeypatch)
    from cli.fleet_live import _NoopGuard, fleet_live_guard

    guard = fleet_live_guard()
    assert isinstance(guard, _NoopGuard)

    async def _run():
        async with guard:
            await asyncio.sleep(0)

    asyncio.run(_run())
    assert "fleet-live-keys" not in [t.name for t in threading.enumerate()], \
        "非 TTY no-op 不起键读线程"
