"""fleet_live 端到端 pty 冒烟测试 — 真实终端全链路 (真 cbreak / 真键读线程 / 真 alt-screen 帧
+ fd 级静音 / 关层回放零丢失)。

test_fleet_live.py 全是纯函数面 (select/read 可注入, bus 假对象)。本测试第一次在
**真 pty** 上验证"效果到底成不成立"的完整回路 (治 2026-10-13 用户实跑反馈
"TUI 没有成功" 的首道防线):

  子进程 (pty slave 作 fd0/fd1 = 真 TTY):
    1. TTY 下 fleet_live_guard() 必须返回真 FleetLiveGuard (不是 no-op 门控)
    2. 向 bus 发假事件 (子代理卡 + 主代理工具)
    3. async with guard (真 cbreak + 键读线程 + bus 订阅) **进入后**才发 READY
       (cbreak 未生效前父进程发键会落 cooked 行规程队列 → 覆盖层永不打开),
       期间每 0.4s print AGENT-TICK-{i} 模拟执行期 agent 流水 (spinner/Rich 就是这类 fd1 写者)
  父进程 (pty master 驱动):
    4. 写 \x1b[D (←) → master 必须收到 ?1049h + 三区帧 (含子代理区标题/提示行)
    5. 开层→关层窗口内 master 见到的 tick 必须**全部**带 dim 样式前缀
       (\x1b[38;5;245m = live 流水面板的受控渲染); 任何**裸** tick (无样式前缀)
       = fd 静音漏了 → 画面被 agent 流水撕花的铁证必抓
    6. live 面板至少显示过一次流水尾部 (0.5s 自排程刷新链在工作)
    7. 写 q → master 必须收到 ?1049l, 且回放补齐所有静音期 tick
    8. tick 序号 0..N **连续无断档** (窗口内面板副本除外, 裸字节口径 —
       每条 agent 输出恰好显示一次 = 零丢失证明)
    9. 子进程 exit 0

2026-10-30 批 17b (flaky 重归因): 2026-10-29「对话视图接管三区」把 _redraw 默认
mode 定为 chat → 开层首帧改画 render_conversation, 帧里不再出现「子代理区」标题
(卡片视图行) → 第 4 步帧内容断言同步: 按开层后 area=sub 的两种渲染通道取标题
并集 (chat 默认「对话 · 按智能体分段」/ cards 回退「子代理区」), 渲染通道切换不误杀。

安全约定: 子进程 env HOME→tmp_path (用户态 ~/.xiaolei 全落 tmp, 不碰生产目录),
零外网; 非 posix / 缺 .venv 时 skip。红了先单独重跑再归因。
"""
import fcntl
import os
import pty
import re
import select as _sel
import struct
import subprocess
import termios
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"

CHILD = r'''
import asyncio, os, sys, time
from cli.fleet_live import FleetLiveGuard, fleet_live_guard
from core.multi_agent_v2.agents.subagent.events import (
    AgentEvent, EventKind, get_event_bus, MAIN_AGENT_SID,
)

g = fleet_live_guard()
assert isinstance(g, FleetLiveGuard), "guard 落 no-op: " + type(g).__name__

async def main():
    bus = get_event_bus()
    bus.publish(AgentEvent(0.0, "smoke1", "smoke1", "冒烟任务",
                           EventKind.STATE.value, {"state": "running"}))
    bus.publish(AgentEvent(0.0, MAIN_AGENT_SID, "main", "主代理",
                           "tool_end", {"tool": "web_search", "ok": True,
                                         "args_summary": "query=百度热搜",
                                         "result_summary": "3 条"}))
    async with g:
        # READY 必须在 guard 进入**之后**发 (cbreak + reader 线程已就位, 回显已关):
        # 父进程一看到 READY 就发 ←, 若 cbreak 未生效键会落在 cooked 行规程队列
        # 被滞留/丢弃 → 覆盖层永不打开 (2026-10-13 冒烟首跑即此竞态, 已复现修复)
        sys.stderr.write("READY\n")
        sys.stderr.flush()
        deadline = time.time() + float(os.environ.get("FLEET_SMOKE_S", "8"))
        i = 0
        while time.time() < deadline:
            await asyncio.sleep(0.4)
            # 模拟执行期 agent 流水 (spinner 8帧/秒 / Rich 日志就是这类 fd1 写者):
            # 开层后必须全落静音 pipe (master 不可见), q 后随 ?1049l 一次性回放
            print(f"AGENT-TICK-{i}", flush=True)
            i += 1

asyncio.run(main())
sys.stderr.write("DONE\n")
sys.stderr.flush()
'''


def tick_nums(data: bytes):
    return sorted(int(m) for m in re.findall(rb"AGENT-TICK-(\d+)", data))


def _read_stderr_until(p, token: str, timeout_s: float) -> bytes:
    """子进程 stderr (pipe) 非阻塞等到 token — 失败时返回已累积内容供诊断。"""
    fd = p.stderr.fileno()
    out = b""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r, _, _ = _sel.select([fd], [], [], 0.2)
        if r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            if token.encode() in out:
                return out
    return out


def _pump_until(master_fd, buf: bytes, needle: bytes, timeout_s: float) -> bytes:
    """pty master 非阻塞读到 needle (超时返回已累积 buf, 断言由调用方做)。"""
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        r, _, _ = _sel.select([master_fd], [], [], 0.1)
        if r:
            try:
                chunk = os.read(master_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            if needle in buf:
                return buf
    return buf


def _dump(buf: bytes) -> str:
    """尾部 1500 字节可读形式。ESC 字节转义为字面量 \\x1b — 断言消息里的裸
    转义序列会被 pytest 终端输出解释 (?1049h/H/K 光标跳动清行), 把诊断段撕没。"""
    return buf[-1500:].decode(errors="replace").replace("\x1b", "\\x1b")


def _dbg_log(tmp_path) -> str:
    """子进程 XIAOLEI_FLEET_LIVE_DEBUG 探针流水 (HOME→tmp_path, 不碰生产目录)。"""
    p = tmp_path / ".xiaolei" / "fleet_live_debug.log"
    try:
        return p.read_text(errors="replace")[-4000:]
    except Exception:
        return "(无 debug log)"


@pytest.mark.skipif(os.name != "posix" or not VENV_PY.exists(),
                    reason="pty 冒烟仅 posix + 需 .venv")
def test_fleet_live_pty_smoke(tmp_path):
    master, slave = pty.openpty()
    # 钉死子进程终端尺寸 24x80 (ioctl winsize + COLUMNS/LINES env, py3.13 shutil 优先读
    # env) — 与发起 shell 的终端尺寸解耦, 帧预算 (24-2=22 行) 在 CI/任意终端下一致。
    # (面板行出不了帧的根因是 _frame_budget 误用 TerminalSize.rows → 静默降 4, 已修;
    # 守卫 tests/regress/test_regress_fleet_frame_budget_lines.py)
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_CURRENT_TEST", "FLEET_SMOKE_S")}
    env["HOME"] = str(tmp_path)       # 生产目录写保护: ~/.xiaolei 全落 tmp
    env["COLUMNS"] = "80"
    env["LINES"] = "24"
    env["XIAOLEI_FLEET_LIVE"] = "1"
    env["XIAOLEI_FLEET_LIVE_DEBUG"] = "1"   # 探针流水落 tmp_path/.xiaolei, 失败时随断言带出
    # 批 17b: guard 真性口径 — fleet_live_guard 的门控 (子进程读 XIAOLEI_FLEET_LIVE
    # !=0 才返回真 guard) 依赖子进程 env。子进程继承的是**父** env; 若本测试在干净
    # 环境/其他文件先改过 os.environ 跑 (run_tests.sh env -i 只转发 PATH/HOME/TZ 等),
    # 显式设父 env 保证口径稳定。
    os.environ["XIAOLEI_FLEET_LIVE"] = "1"
    env["FLEET_SMOKE_S"] = "8"
    p = subprocess.Popen(
        [str(VENV_PY), "-c", CHILD],
        stdin=slave, stdout=slave, stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT), env=env,
    )
    os.close(slave)
    buf = b""
    try:
        err = _read_stderr_until(p, "READY", timeout_s=120)
        assert b"READY" in err, (
            f"子进程未到按键阶段 (导入失败? gate 失败?):\n{_dump(err)}")

        os.write(master, b"\x1b[D")  # ← 打开覆盖层
        buf = _pump_until(master, buf, b"\x1b[?1049h", 15)
        assert b"\x1b[?1049h" in buf, (
            f"按 ← 未见进 alt-screen 转义 — master 收到:\n{_dump(buf)}\n"
            f"[debug log]\n{_dbg_log(tmp_path)}")
        # ?1049h 与首帧是两次独立写 (转义走 sys.stdout, 帧走保留终端 fd _write_term) —
        # 命中 needle 时帧可能尚未入 buf, 再排空到 \x1b[H (帧必以 home 起) 才断言;
        # 帧写路径真挂了 (swallow) 后续 0.5s 面板 tick 也必带 \x1b[H, 兜底仍会暴露
        buf = _pump_until(master, buf, b"\x1b[H", 5)
        # ANSI 转义逐字符插入 (class:fleet_title 等 256 色), in 操作会失败 — 先剥离
        _ANSI_RE = re.compile(rb"\x1b\[[0-9;]*m")
        _plain = _ANSI_RE.sub(b"", buf)
        # 批 17b: 帧标题按 mode 路由 — 默认 chat 模式画 render_conversation
        # (2026-10-29 对话视图接管三区), 帧里出现的是「对话 · 按智能体分段」
        # (开层按 ← 后 area=sub), 不再是卡片视图的「子代理区」标题。断言取两态
        # 并集 (cards 回退态 / chat 默认态 任一出现即通过), 渲染通道切换不误杀。
        assert ("子代理区".encode("utf-8") in _plain
                or "对话 · 按智能体分段".encode("utf-8") in _plain), (
            f"帧内无子代理区/对话视图标题:\n{_dump(buf)}\n[debug log]\n{_dbg_log(tmp_path)}")
        assert b"\x1b[H" in buf, (
            f"帧必须 home 原位重绘 (否则画面持续下滚):\n{_dump(buf)}\n"
            f"[debug log]\n{_dbg_log(tmp_path)}")

        # 静音窗口: 再排空 2.5s (≥6 次 tick)。哨兵 needle 永不到达 → 排满 2.5s
        # (不用 AGENT-TICK 作 needle — pre-open tick 已入 buf 会触发提前返回, 窗口缩短)
        # **必须接返回值**: buf 是 bytes 不可变, pump 内 `buf += chunk` 只改局部副本 —
        # 丢弃返回值 = 丢掉整个窗口读到的字节 (面板帧 2..N 全在这段里, 2026-10-13 冒烟
        # 首跑即因此假失败: win 只余首帧, "刷新链没起" 是错觉, 链实际在工作)
        buf = _pump_until(master, buf, b"\x1b[FLEET-NEVER]", 2.5)
        open_at = buf.find(b"\x1b[?1049h")
        os.write(master, b"q")  # 关闭
        buf = _pump_until(master, buf, b"\x1b[?1049l", 10)
        assert b"\x1b[?1049l" in buf, f"按 q 未见退出 alt-screen 转义 — master 收到:\n{_dump(buf)}"
        close_at = buf.find(b"\x1b[?1049l")

        win = buf[open_at:close_at]
        DIM = b"\x1b[38;5;245m"
        # 诊断面: win 帧计数 + 头部 hex — 区分"面板帧没到 master"与"帧到了但内容不匹配"
        win_diag = (
            f"\n[win diag] frames(win)={win.count(b'\x1b[H')} frames(buf)={buf.count(b'\x1b[H')}"
            f" win[:400]hex={win[:400].hex(' ')}")
        # ① 正向: live 流水面板渲染过至少一次 tick 尾部 (0.5s 自排程刷新链在工作)
        assert re.search(rb"\x1b\[38;5;245mAGENT-TICK-\d+", win), (
            "live 流水面板从未显示过尾部 (0.5s 刷新链没起?):\n" + _dump(win)
            + win_diag + f"\n[debug log]\n{_dbg_log(tmp_path)}")
        # ② 负向: 窗口内任何 tick 都必须带 dim 前缀 (= 面板受控渲染)。
        # 裸 tick (无前缀) = fd 静音漏了 → 画面被 agent 流水撕花, 必抓
        leak = [m.start() for m in re.finditer(rb"AGENT-TICK-\d+", win)
                if win[m.start() - len(DIM):m.start()] != DIM]
        assert not leak, (
            "开层期间 agent tick 裸漏到终端 (fd 静音未生效, 撕花):\n"
            + _dump(win[max(0, leak[0] - 200):leak[0] + 200]) + win_diag
            + f"\n[debug log]\n{_dbg_log(tmp_path)}")

        # ③ 回放/零丢失: **裸字节口径**连续性检查 (窗口内面板副本是受控展示, 排除):
        # 开层前裸 tick + 关层后 (回放 + 关层后裸 tick) 必须 0..N 连续无断档
        # (静音期 tick 只能经关层回放回来 — 断档 = 有 agent 输出丢了)
        err = _read_stderr_until(p, "DONE", timeout_s=30)
        assert b"DONE" in err, f"子进程未收尾:\n{_dump(err)}"
        # **同样必须接返回值** (不可变 bytes 陷阱, 同 2.5s 窗口): 回放字节 (静音期 tick)
        # 全在这段涌出 — 丢弃返回值则 buf[close_at:] 为空, 连续性检查退化成测空切片
        buf = _pump_until(master, buf, b"\x1b[FLEET-NEVER]", 6)
        nums = tick_nums(buf[:open_at]) + tick_nums(buf[close_at:])
        nums.sort()
        assert nums == list(range(len(nums))), (
            f"agent tick 序号断档/重复 (回放零丢失被破, 裸字节口径): {nums}")

        p.wait(timeout=30)
        assert p.returncode == 0, f"子进程退出码 {p.returncode}"
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=10)
        try:
            os.close(master)
        except OSError:
            pass
