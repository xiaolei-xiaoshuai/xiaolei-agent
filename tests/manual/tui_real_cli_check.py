#!/usr/bin/env python3
"""真实 `cli.py` 的 TUI 日志区拖选/复制 验收脚本 (手工运行, 不进 pytest)。

为什么要单独一个脚本
--------------------
日志区拖选的坐标链路横跨三层, 单元测试只能覆盖其中两层:

    SGR 字节 → prompt_toolkit 解析 → Window 包装器(yx↔rowcol) → LogControl

`Window` 那一层**只有真 Application + 真终端尺寸**才跑得起来 (它按实际渲染出的
格子建 rowcol_to_yx)。2026-11-08 的「在空行上按下就选中上面一大片」就是这一层
的 KeyError 兜底 `Point(0,0)` 造成的 —— 单测完全看不见, 必须真跑。

跑法
----
    .venv/bin/python tests/manual/tui_real_cli_check.py

它会:
  1. 用 pty 起真的 `cli.py` (44x110, TERM=xterm-256color);
  2. 用一台最小 VT100 网格把输出"画"回来, 于是知道第几行第几列是什么字;
  3. 灌真 SGR 鼠标序列 (32=左键拖拽 / 35=裸移动 / 0M=按下 / 0m=抬起);
  4. 读真剪贴板 (`pbpaste`) 逐行比对。

注意: 会读写系统剪贴板, 会起真进程。文件名不是 test_*.py,
pytest 不会收集, 只能手工跑。
"""
from __future__ import annotations

import fcntl
import os
import re
import select
import struct
import subprocess
import sys
import termios
import time

ROWS, COLS = 44, 110
def _find_repo() -> str:
    """向上找含 cli.py 的仓库根 (本脚本在 tests/manual/ 下)。"""
    d = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        if os.path.isfile(os.path.join(d, "cli.py")):
            return d
        d = os.path.dirname(d)
    raise SystemExit("找不到仓库根 (含 cli.py 的目录)")


REPO = _find_repo()
VENV_PY = os.path.join(REPO, ".venv", "bin", "python")

_CSI = re.compile(r"\x1b\[([0-9;?]*)([a-zA-Z@`])")
_OSC = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


def _cw(ch: str) -> int:
    try:
        from prompt_toolkit.utils import get_cwidth

        return max(0, get_cwidth(ch))
    except Exception:
        return 1


class Grid:
    """把任意字节流"画"到 rows x cols 的格子上 (只认光标定位 / 擦除 / 换行)。"""

    def __init__(self, rows: int, cols: int):
        self.rows, self.cols = rows, cols
        self.g = [[" "] * cols for _ in range(rows)]
        self.y = self.x = 0
        self._pending = ""

    def feed(self, data: str) -> None:
        data = self._pending + data
        self._pending = ""
        i, n = 0, len(data)
        while i < n:
            ch = data[i]
            if ch == "\x1b":
                m = _CSI.match(data[i:])
                if m:
                    self._csi(m.group(1), m.group(2))
                    i += m.end()
                    continue
                m = _OSC.match(data[i:])
                if m:
                    i += m.end()
                    continue
                i += 1
                continue
            if ch == "\n":
                self.y = min(self.rows - 1, self.y + 1)
                self.x = 0
            elif ch == "\r":
                self.x = 0
            elif ch == "\b":
                self.x = max(0, self.x - 1)
            elif ch >= " ":
                w = _cw(ch)
                if 0 <= self.y < self.rows and 0 <= self.x < self.cols:
                    self.g[self.y][self.x] = ch
                    for k in range(1, w):
                        if self.x + k < self.cols:
                            self.g[self.y][self.x + k] = ""
                self.x = min(self.cols - 1, self.x + w)
            i += 1

    def _csi(self, params: str, cmd: str) -> None:
        if params.startswith("?"):
            return
        nums = [int(p) for p in params.split(";") if p.isdigit()] if params else []
        a = nums[0] if nums else 0
        b = nums[1] if len(nums) > 1 else 0
        if cmd in ("H", "f"):
            self.y = min(self.rows - 1, max(0, (a or 1) - 1))
            self.x = min(self.cols - 1, max(0, (b or 1) - 1))
        elif cmd == "A":
            self.y = max(0, self.y - (a or 1))
        elif cmd == "B":
            self.y = min(self.rows - 1, self.y + (a or 1))
        elif cmd == "C":
            self.x = min(self.cols - 1, self.x + (a or 1))
        elif cmd == "D":
            self.x = max(0, self.x - (a or 1))
        elif cmd == "G":
            self.x = min(self.cols - 1, max(0, (a or 1) - 1))
        elif cmd == "J":
            if a in (2, 3):
                self.g = [[" "] * self.cols for _ in range(self.rows)]
            elif a == 0:
                self._clear_eol()
                for yy in range(self.y + 1, self.rows):
                    self.g[yy] = [" "] * self.cols
        elif cmd == "K":
            if a == 0:
                self._clear_eol()
            elif a == 2:
                self.g[self.y] = [" "] * self.cols

    def _clear_eol(self) -> None:
        for xx in range(self.x, self.cols):
            self.g[self.y][xx] = " "

    def lines(self):
        return ["".join(r).rstrip() for r in self.g]


class Cli:
    def __init__(self):
        self.master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ,
                    struct.pack("HHHH", ROWS, COLS, 0, 0))
        env = dict(os.environ)
        env.update(TERM="xterm-256color", XIAOLEI_TUI="1", PYTHONUNBUFFERED="1")
        env.pop("XIAOLEI_TUI_MOUSE", None)

        def _preexec():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        self.p = subprocess.Popen(
            [VENV_PY, "cli.py"], cwd=REPO, env=env,
            stdin=slave, stdout=slave, stderr=slave,
            preexec_fn=_preexec, close_fds=True,
        )
        os.close(slave)
        self.buf = bytearray()

    def read(self, quiet: float = 0.3, total: float = 0.0) -> None:
        end = time.time() + total
        while True:
            wait = min(quiet, max(0.0, end - time.time()))
            r, _, _ = select.select([self.master], [], [], wait)
            if r:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    return
                if not data:
                    return
                self.buf.extend(data)
            elif time.time() >= end:
                return

    def send(self, text: str) -> None:
        os.write(self.master, text.encode("utf-8"))

    def grid(self) -> Grid:
        g = Grid(ROWS, COLS)
        g.feed(self.buf.decode("utf-8", "replace"))
        return g

    def alive(self) -> bool:
        return self.p.poll() is None

    def close(self) -> None:
        try:
            self.send("\x03")
            time.sleep(0.3)
            self.p.terminate()
            self.p.wait(timeout=3)
        except Exception:
            try:
                self.p.kill()
            except Exception:
                pass
        try:
            os.close(self.master)
        except Exception:
            pass


def pbpaste() -> str:
    return subprocess.run(["pbpaste"], capture_output=True,
                          timeout=5).stdout.decode("utf-8", "replace")


def pbcopy(text: str) -> None:
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), timeout=5)


def drag(cli: Cli, y0: int, y1: int, x: int = 8, settle: float = 0.8) -> str:
    """真 SGR 拖选: 按下 → 逐步左键拖拽 → 抬起, 返回剪贴板内容。"""
    pbcopy("SENTINEL")
    cli.send(f"\x1b[<0;{x};{y0}M")
    time.sleep(0.10)
    step = 1 if y1 > y0 else -1
    for y in range(y0 + step, y1 + step, step):
        cli.send(f"\x1b[<32;{x};{y}M")
        time.sleep(0.045)
    cli.send(f"\x1b[<0;{x};{y1}m")
    cli.read(quiet=0.25, total=settle)
    return pbpaste()


def main() -> int:
    cli = Cli()
    fails = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {name}{'' if ok else '  <- ' + detail}")
        if not ok:
            fails.append(name)

    cli.read(quiet=0.5, total=18)          # 等启动屏 + TUI 起来
    screen = cli.grid().lines()
    check("TUI 起来了 (有输入行)", any(l.startswith(">") for l in screen),
          "没看到 '>' 输入行")

    # ① 精确性: 静态屏上各种拖选, 逐行比对
    for a, b in [(19, 17), (17, 19), (24, 14), (14, 24), (21, 18)]:
        got = drag(cli, a, b)
        c = 8 - 1
        lo, hi = min(a, b), max(a, b)
        rows = [screen[i - 1] for i in range(lo, hi + 1)]
        want = [rows[0][c:]] + rows[1:-1] + [rows[-1][:c + 1]]
        gl = [l.rstrip() for l in got.split("\n")]
        wl = [w.rstrip() for w in want]
        check(f"拖 {a}->{b} 逐行一致 ({len(wl)} 行)", gl == wl,
              f"got={gl!r} want={wl!r}")
        check(f"拖 {a}->{b} 无 ANSI 杂质", got.count("\x1b") == 0, repr(got[:60]))

    # ② 空行端点 (2026-11-08 「上面一大片」现场): 空行上按下也要准
    blank = [i + 1 for i, l in enumerate(screen[:40]) if not l.strip()]
    if blank:
        y = blank[0]
        got = drag(cli, y, y - 2)
        check(f"空行({y})上按下不跳顶 (行数恰 3)", len(got.split("\n")) == 3,
              f"{len(got.split(chr(10)))} 行: {got!r}")

    # ③ 稳定性: 复制完裸移动 / stray UP 不许改剪贴板
    a1 = drag(cli, 19, 17)
    for y in (24, 6, 30, 12):
        cli.send(f"\x1b[<35;8;{y}M")       # 不按键的移动
        time.sleep(0.04)
    cli.send("\x1b[<0;8;26m")              # 没有按下态的抬起
    cli.read(quiet=0.25, total=0.6)
    check("裸移动 / stray UP 不改剪贴板", pbpaste() == a1,
          f"{pbpaste()[:40]!r} != {a1[:40]!r}")

    # ④ 边跑边拖: 输出在刷时行数必须严格等于跨行数。
    #    先跑一遍 /help 把缓冲区堆够 (否则可视区没铺满, 行号会越界被跳过,
    #    那是脚本自己的前提没满足, 不是产品行为), 再在第二遍刷屏时开拖。
    cli.send("/help\r")
    cli.read(quiet=0.3, total=2.0)
    cli.send("/help\r")
    time.sleep(0.18)
    got = drag(cli, 26, 14, settle=1.2)
    lines = got.split("\n")
    check("边跑边拖 12 行 = 13 行", len(lines) == 13, f"{len(lines)} 行")
    check("边跑边拖无重复行",
          not any(lines[i] and lines[i] == lines[i - 1] for i in range(1, len(lines))))
    check("边跑边拖无 ANSI 杂质", got.count("\x1b") == 0)

    # ⑤ 反馈落点: 分隔线闪 toast, 日志区不留痕
    g = cli.grid().lines()
    check("分隔线出现已复制", any("已复制" in l for l in g[38:42]),
          repr([l for l in g[38:42] if l.strip()]))
    check("日志区没有提示行", not any("已复制" in l for l in g[:38]))
    time.sleep(1.9)
    cli.read(quiet=0.25, total=0.5)
    check("toast 1.6s 后自动消失",
          not any("已复制" in l for l in cli.grid().lines()[38:42]))

    check("全程无崩溃屏", "Press ENTER" not in "\n".join(cli.grid().lines()))
    check("进程存活", cli.alive())
    cli.close()

    print()
    print("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}")
    return 0 if not fails else 1


if __name__ == "__main__":
    raise SystemExit(main())
