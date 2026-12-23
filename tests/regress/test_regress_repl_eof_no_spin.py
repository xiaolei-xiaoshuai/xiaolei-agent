"""回归守卫: 输入流结束 (Ctrl-D / 管道读完) 必须**退出**, 不能在 EOF 上空转烧 CPU。

## 怎么发现的 (2026-10-20 真机实测)

用管道喂命令跑 `python3 cli.py`:

```bash
printf '/sessions 百度\\n/switch 1b9a6925\\n' | python3 cli.py
```

结果进程**永不退出**, 60 秒打出 **53 万个提示符** (实测 `grep -c xiaolei` = 532109),
只能 `kill -9`。

## 根因

`input()` 在 EOF 抛 `EOFError`, 但两条输入路径都把它**吞成 ""**:

- `cli/prompt.py::get_styled_input` — `except (EOFError, KeyboardInterrupt): return ""`
- `cli/pt_app.py::get_input_async` — `except (EOFError, KeyboardInterrupt): return ""`

而 REPL 主循环是:

```python
user_input = await self._read_line()
if not user_input:
    continue          # ← EOF 与"敲了个空回车"完全一样 → 永远 continue
```

真实终端里按 **Ctrl-D** 走的是 pt 路径 → 同样空转 (用户的电脑会被这个烧掉)。

## 修法

1. EOF 与"空回车"分开: `get_styled_input(raise_on_eof=True)` / pt 的
   `get_input`/`get_input_async` 一律**重新抛 EOFError**; Ctrl-C 仍返回 ""
2. `REPL.run()` 捕到 EOFError → 打一行"再见"并退出
3. 兜底防空转: 2 秒内空读 ≥200 次 → 判定输入源已断, 退出 (人敲不出这个速度)
4. 聊天模式 (`get_chat_input`, 循环在别人负责的 chat_handler.py 里) → EOF 时顺手
   把 `cli.chat_mode` 关掉, 循环条件自然结束
"""

import asyncio
import builtins

import pytest

from cli.prompt import get_chat_input, get_styled_input
from cli.repl import REPL


# ── 1) EOF 与"空回车"必须可区分 ──────────────────────────────────────────

def _eof_input(*_a, **_kw):
    raise EOFError


def test_styled_input_raises_eof_when_asked(monkeypatch):
    monkeypatch.setattr("cli.prompt._console", type("C", (), {"input": staticmethod(_eof_input)})())
    cli = type("Cli", (), {"session_id": "", "chat_mode": False})()

    with pytest.raises(EOFError):
        get_styled_input(cli, raise_on_eof=True)


def test_styled_input_keeps_old_contract_by_default(monkeypatch):
    """默认仍返回 "" —— 老调用方 (脚本/一次性命令) 行为不变。"""
    monkeypatch.setattr("cli.prompt._console", type("C", (), {"input": staticmethod(_eof_input)})())
    cli = type("Cli", (), {"session_id": "", "chat_mode": False})()

    assert get_styled_input(cli) == ""


def test_chat_input_closes_chat_mode_on_eof(monkeypatch):
    """聊天模式的循环不在本模块 (`while cli.chat_mode: if not x: continue`),

    所以 EOF 时在这里收口 —— 否则它会顶着一个死输入源无限空转。
    """
    monkeypatch.setattr("cli.prompt._console", type("C", (), {"input": staticmethod(_eof_input)})())
    cli = type("Cli", (), {"session_id": "", "chat_mode": True})()

    assert get_chat_input(cli) == ""
    assert cli.chat_mode is False, "EOF 后聊天模式没关 → 外层 while 会继续空转"


# ── 2) prompt_toolkit 路径: Ctrl-D 不能被吞成 "" ───────────────────────────

def _bare_pt_session(run_async):
    from cli.pt_app import PTInputSession

    sess = PTInputSession.__new__(PTInputSession)
    sess._panel_filled = False
    sess._input_buffer = type("B", (), {"text": ""})()
    sess._app = type("A", (), {"run_async": staticmethod(run_async)})()
    return sess


def test_pt_get_input_async_reraises_eof():
    async def _run():
        raise EOFError

    with pytest.raises(EOFError):
        asyncio.run(_bare_pt_session(_run).get_input_async())


def test_pt_get_input_async_ctrl_c_is_empty():
    async def _run():
        raise KeyboardInterrupt

    assert asyncio.run(_bare_pt_session(_run).get_input_async()) == ""


# ── 3) REPL 主循环: EOF 退出 + 防空转兜底 ─────────────────────────────────

class _FakeCli:
    def __init__(self):
        self.running = True
        self.session_id = ""
        self.chat_mode = False

    def print_welcome(self):
        pass


def _repl(monkeypatch, read_line):
    cli = _FakeCli()
    r = REPL.__new__(REPL)          # 跳过 _setup_completer (会碰 readline)
    r.cli = cli
    r.completer = type("C", (), {"save_history": lambda self: None})()
    r._pt_session = None
    r._empty_reads = 0
    r._empty_since = 0.0
    monkeypatch.setattr(REPL, "_read_line", read_line)
    return r, cli


def test_repl_exits_on_eof(monkeypatch):
    async def _eof(self):
        raise EOFError

    r, cli = _repl(monkeypatch, _eof)

    asyncio.run(asyncio.wait_for(r.run(), timeout=5))
    assert cli.running is False, "EOF 后 REPL 还在跑 (会空转)"


def test_repl_does_not_spin_on_endless_empty_input(monkeypatch):
    """兜底: 就算某条路仍把 EOF 吞成 "", 也不能无限空转 (旧: 60s 50 万次)。"""
    calls = {"n": 0}

    async def _empty(self):
        calls["n"] += 1
        return ""

    r, cli = _repl(monkeypatch, _empty)

    asyncio.run(asyncio.wait_for(r.run(), timeout=5))   # 超时 = 空转未停 = 失败
    assert cli.running is False
    assert calls["n"] < 1000, f"空读了 {calls['n']} 次才停, 等于没兜住"


def test_repl_still_handles_normal_commands(monkeypatch):
    """防空转不能误伤正常输入: 一条命令 + 一条 exit 就要干净退出。"""
    seq = ["/help", "exit"]

    async def _read(self):
        return seq.pop(0) if seq else ""

    r, cli = _repl(monkeypatch, _read)
    seen = []

    async def _handle(parsed):
        seen.append(parsed)

    r.cli.handle_command = _handle
    r.cli.handle_quit = _handle
    r.cli.command_parser = type("P", (), {"parse": staticmethod(lambda s: s)})()
    monkeypatch.setattr(builtins, "print", print, raising=False)

    asyncio.run(asyncio.wait_for(r.run(), timeout=5))
    assert "/help" in seen
    assert cli.running is False
