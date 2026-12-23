"""TUI 输出桥 — 全屏 TUI 模式下把 stdout/stderr 收进日志缓冲区 (2026-10-29)。

背景 (对标 OpenCode `internal/tui`):
    OpenCode 进 alt screen 后, 整屏由 TUI 自己画: 上面是可滚动 viewport, 下面是
    固定高度输入区。本仓库过去是 `full_screen=False` + "回车就退出 app", 输出直接
    写 stdout —— 执行期间没有输入框, 长输出会把输入框顶出屏幕。

本模块负责"接管输出"这一半:
    * `LogBuffer`   — 行缓冲: 处理 `\\n` 分 行, `\\r` 原地重写 (spinner / StreamView
      活动线), 剥掉光标移动类 ANSI (只保留 SGR 颜色)。
    * `LogControl`  — prompt_toolkit UIControl: 只渲染可视窗口内的行 (不整屏拍平,
      几千行也不卡), 支持 `scroll_back` 上翻。
    * `TuiStream`   — sys.stdout/stderr 替身 (isatty=True, Rich 会自动出彩色 ANSI),
      写入即喂 LogBuffer 并触发重绘。
    * 全局开关 / 会话登记: `activate() / deactivate() / active_session()`, 供
      `pt_confirm`、curses 选择器、`input()` 兜底判断"现在是不是全屏 TUI"。

红线: 非 TUI 场景零影响 —— 本模块不被导入也不改 sys.stdout。
"""
from __future__ import annotations

import builtins
import collections
import io
import sys
import threading
import weakref
from typing import Any, Callable, List, Optional, Tuple

try:  # prompt_toolkit 是 TUI 的硬依赖; 不存在时退化为可导入的桩 (非 TUI 路径不受影响)
    from prompt_toolkit.layout.controls import UIControl
except Exception:  # pragma: no cover
    class UIControl:  # type: ignore[no-redef]
        """最小桩 — 只为让本模块在无 prompt_toolkit 环境可导入。"""

        def reset(self) -> None:
            return None

# ── ANSI 处理 ────────────────────────────────────────────────────────────────

_CSI_RE = r"\x1b\[[0-9;?]*[@-~]"
_OSC_RE = r"\x1b\].*?(?:\x07|\x1b\\)"
_ESC_RE = r"\x1b[@-Z\\-_]"


def strip_control(text: str, keep_sgr: bool = True) -> str:
    """剥掉光标移动 / 清行 / OSC 等控制序列, 保留 SGR 颜色 (`\\x1b[...m`)。

    Rich Live / 进度条会写 `\\x1b[1A\\x1b[2K` 这类"把光标挪回去重画"的序列;
    在行缓冲模型里它们没有意义 (我们按行落账), 留着会变成可见垃圾。
    """
    if not text or "\x1b" not in text:
        return text
    import re

    def _csi(m) -> str:
        seq = m.group(0)
        if keep_sgr and seq.endswith("m"):
            return seq
        return ""

    text = re.sub(_CSI_RE, _csi, text)
    text = re.sub(_OSC_RE, "", text)
    text = re.sub(_ESC_RE, "", text)
    # 其余单字符控制符 (响铃 / 退格等) 一律丢弃, 只留 \n \r \t 和 SGR 用的 ESC
    return "".join(ch for ch in text if ch >= " " or ch in "\n\r\t\x1b")


def _apply_cr(pending: str, chunk: str) -> str:
    """把一段文本按终端语义并进"当前未落定的行"。

    `\\r` = 光标回行首: 之后写的字符覆盖该行 —— spinner / 活动线靠这个原地重写。
    多段 `\\r` 只保留最后一段 (中间帧本来就该被冲掉)。
    """
    if "\r" in chunk:
        return chunk.rsplit("\r", 1)[1]
    return pending + chunk


# ── 行缓冲 ──────────────────────────────────────────────────────────────────

# ── 活块 (2026-10-30): 日志流里的"引用行" ─────────────────────────────
# 终端流是 append-only, `strip_control` 又剥掉了光标移动序列 → 已落定的日志行
# 本来无法原地重绘。但日志最终由 LogControl 从 LogBuffer **现算**渲染, 所以只要
# 存"引用"而不是存字符串, 块内进度就能实时刷新。
#
# 通道: stream_view 在 TUI 激活时输出哨兵行 (PUA 字符, 不会被 strip_control 吃掉,
# 也不会与人话文本撞车); LogBuffer.feed 认出哨兵 → 存 LiveRef; 渲染时问 provider
# 要当前文本。provider 缺失 (guard 收尾/窗口关掉) → 冻结在最后一次解析出的文本。
_LIVE_BEGIN = "\ue000XLB"
_LIVE_END = "\ue001"
_LIVE_ON = False
_LIVE_PROVIDER: Optional[Callable[[str, int], str]] = None
_LIVE_BUFFERS = weakref.WeakSet()      # 存活的 LogBuffer (注销 provider 时统一冻结)


class LiveRef:
    """日志里的一行"引用" — (sid, row), 渲染时问 provider 要文本。"""

    __slots__ = ("sid", "row", "last")

    def __init__(self, sid: str, row: int):
        self.sid = sid
        self.row = row
        self.last = ""

    def __repr__(self) -> str:                      # 调试友好
        return f"<LiveRef {self.sid}:{self.row}>"


def live_marker(sid: str, row: int) -> str:
    """构造一行哨兵 (stream_view 用)。"""
    return f"{_LIVE_BEGIN}{sid}:{row}{_LIVE_END}"


def _parse_marker(line: str):
    """哨兵行 → LiveRef; 普通行 → None (零拷贝快路径)。"""
    if not line or _LIVE_BEGIN not in line:
        return None
    s = line.strip()
    if not (s.startswith(_LIVE_BEGIN) and s.endswith(_LIVE_END)):
        return None
    body = s[len(_LIVE_BEGIN):-len(_LIVE_END)]
    sid, _, row = body.rpartition(":")
    if not sid or not row.isdigit():
        return None
    return LiveRef(sid, int(row))


def set_live_block_provider(fn: Optional[Callable[[str, int], str]]) -> None:
    """登记/注销活块文本来源 (stream_view 进/出时调)。

    `None` = 注销, 但**先把所有存活缓冲里的引用解析最后一遍**再断源 ——
    否则块会冻结在"最后一次渲染"甚至"起跑那一刻", 收尾状态丢掉。
    """
    global _LIVE_PROVIDER
    if fn is None:
        for buf in list(_LIVE_BUFFERS):
            try:
                buf.freeze_refs()
            except Exception:
                pass
        _LIVE_PROVIDER = None
        return
    _LIVE_PROVIDER = fn


def live_blocks_on() -> bool:
    """TUI 输出桥是否接管着 stdout — 否则 stream_view 直接打静态块。"""
    return _LIVE_ON


def _resolve_ref(ref: LiveRef) -> str:
    """LiveRef → 当前文本。**只读内存** (红线: 渲染路径不碰盘/不跑子进程)。"""
    fn = _LIVE_PROVIDER
    if fn is None:
        return ref.last
    try:
        text = fn(ref.sid, ref.row)
    except Exception:
        return ref.last
    if text is None:
        return ref.last
    text = str(text)
    ref.last = text
    return text


def _as_line(text: str):
    """落账一行: 哨兵 → LiveRef (并先解析一次, 保证 provider 注销后冻结在终值),
    其余原样。"""
    ref = _parse_marker(text)
    if ref is None:
        return text
    _resolve_ref(ref)
    return ref


class LogBuffer:
    """按行存储的输出缓冲。线程安全 (agent 侧偶有后台线程 print)。"""

    def __init__(self, max_lines: int = 3000):
        self._lines: "collections.deque" = collections.deque(maxlen=max_lines)
        _LIVE_BUFFERS.add(self)
        self._pending = ""
        self._lock = threading.RLock()
        self._cache: "collections.OrderedDict[str, list]" = collections.OrderedDict()
        self.on_change: Optional[Callable[[int], None]] = None
        self.max_lines = max_lines

    # ── 写入 ────────────────────────────────────────────────────────────────

    def feed(self, text: str) -> bool:
        """喂一段 stdout 文本。返回是否落定了新行 (影响滚动锚定)。"""
        if not text:
            return False
        text = strip_control(text).replace("\t", "    ")
        appended = 0
        with self._lock:
            parts = text.split("\n")
            if len(parts) == 1:
                self._pending = _apply_cr(self._pending, parts[0])
            else:
                self._pending = _apply_cr(self._pending, parts[0])
                self._lines.append(_as_line(self._pending))
                self._pending = ""
                appended += 1
                for mid in parts[1:-1]:
                    self._lines.append(_as_line(mid))
                    appended += 1
                self._pending = parts[-1]
        if appended:
            self._notify(appended)
        return bool(appended)

    def append_line(self, text: str) -> None:
        """直接落一行 (TUI 自己的系统提示, 如"已中断")。"""
        with self._lock:
            if self._pending:
                self._lines.append(self._pending)
                self._pending = ""
            self._lines.append(strip_control(text))
        self._notify(1)

    def set_pending(self, text: str) -> None:
        """替换未落定行 (状态行原地刷新用)。"""
        with self._lock:
            self._pending = strip_control(text)

    # ── 思考块 (thinking_trace / thinking_engine 调用, 2026-11-17 补缺) ─────
    # 两个文件调 LogBuffer.append_thinking_block / append_think_content, 但方法
    # 实现漏了 → AttributeError 被 except 吞 → 自然语言消息一发就静默死 (用户现场
    # "能打字但发不出消息")。补上: 纯内存往 deque 追加, 不阻塞渲染、不读盘。

    def append_thinking_block(self, sid: str, header: str,
                              content: list = None, expanded: bool = False) -> None:
        """开一个思考块: 落标题行 + 现有 content (若有)。

        thinking_trace/thinking_engine 的 start() 调它 (content=[] 空块, 后续
        append_think_content 逐行追加)。纯内存, 线程安全。
        """
        with self._lock:
            if self._pending:
                self._lines.append(self._pending)
                self._pending = ""
            _h = "▸ " if expanded else "▹ "
            self._lines.append(strip_control(f"{_h}{header}"))
            for ln in (content or []):
                self._lines.append(strip_control(f"  {ln}"))
        self._notify(1 + len(content or []))

    def append_think_content(self, sid: str, line: str) -> None:
        """往思考块追加一行 (thinking_engine 执行计划/步骤/结果逐行落)。"""
        self.append_line(f"  {line}")

    def _notify(self, appended: int) -> None:
        cb = self.on_change
        if cb is None:
            return
        try:
            cb(appended)
        except Exception:
            pass

    # ── 读取 ────────────────────────────────────────────────────────────────

    @property
    def pending(self) -> str:
        with self._lock:
            return self._pending

    def line_count(self) -> int:
        """已落定行数 + 未落定行 (有内容时算半行, 便于实时看到流式输出)。"""
        with self._lock:
            return len(self._lines) + (1 if self._pending else 0)

    def raw_line(self, i: int) -> str:
        with self._lock:
            n = len(self._lines)
            if i < 0:
                return ""
            if i < n:
                v = self._lines[i]
            elif i == n:
                v = self._pending
            else:
                return ""
        # 解析放在锁外 (provider 是别人的函数, 别在锁里调)
        if isinstance(v, LiveRef):
            return _resolve_ref(v)
        return v

    def get_line(self, i: int):
        """渲染用: 带 ANSI→(style,text) 片段的缓存。"""
        text = self.raw_line(i)
        cached = self._cache.get(text)
        if cached is not None:
            return cached
        frags = _parse_ansi(text)
        self._cache[text] = frags
        if len(self._cache) > 2048:
            for _ in range(512):
                try:
                    self._cache.popitem(last=False)
                except KeyError:
                    break
        return frags

    def text(self) -> str:
        with self._lock:
            lines = list(self._lines)
            pending = self._pending
        out = [_resolve_ref(x) if isinstance(x, LiveRef) else x for x in lines]
        if pending:
            out.append(pending)
        return "\n".join(out)

    def sids_for_range(self, start: int, count: int) -> Tuple[str, ...]:
        """渲染期快照: 可视区间每行的"所属子代理 sid" (普通行 = 空串)。

        **为什么是快照而不是点击时现查**: 本缓冲是 `deque(maxlen=max_lines)`,
        左端溢出会让行号整体漂移 —— 渲染到点击之间只要新落几行, 现查的行号就
        指到隔壁去了 (点到别的块 / 点到普通行)。渲染时把 sid 一起拍下来,
        点击只按"当时那一行"的 sid 处理, 与后续落行无关。

        只读内存 (红线: 渲染路径不碰盘 / 不跑子进程 / 不加线程)。
        """
        with self._lock:
            n = len(self._lines)
            out: List[str] = []
            for i in range(int(start), int(start) + max(0, int(count))):
                if 0 <= i < n:
                    v = self._lines[i]
                    out.append(v.sid if isinstance(v, LiveRef) else "")
                else:
                    out.append("")
            return tuple(out)

    def get_lines_text(self, l0: int, c0: int, l1: int, c1: int) -> str:
        """取 [l0,c0]..[l1,c1] 的**纯可见文本**, 只读内存。

        选区复制专用 (2026-11-08): 列坐标是**行内可见字符下标** (prompt_toolkit
        喂给 `mouse_handler` 的 `position.x` 真实口径, 颜色码不占位, CJK 宽字符
        占 **1** 下标而非 2 —— 见 `_col_map`); 单行: 取 [c0, c1] 下标; 多行:
        首行从 c0 到行尾, 末行从行首到 c1, 中间行全文, 行间以 `\n` 连接.

        2026-11-27 第二轮修正: 列语义从"屏幕列 (CJK=2 列)"改回"**可见字符下标
        (CJK=1 下标)**" —— 与 prompt_toolkit `yx_to_rowcol` 登记的 col 口径一致。
        旧"屏幕列"口径与 `position.x` 实际值不符, CJK 行整段错位, 且鼠标在
        ASCII/CJK 行间移动时截断位置"跳" (用户现场「非常不稳定」)。

        2026-11-26 按字节流重构: 把选区内各行先拼成一份用 `\n` 连接的
        扁平可见文本, 再对整个选区做**一次**字符/字节下标截断
        (`[start:end+1]`), 而不是逐行独立切片再拼接。这样与 OpenCode 等
        终端"所选即所得、按字节复制"的语义一致, 也避免了逐行截断在
        行尾/跨行边界处的位移; 对合法区间的输出与旧行为逐字节一致。

        **先折再切**: 旧实现拿列坐标去切带 `\x1b[…m` 的原始串 → 带颜色的行
        整段错位 (用户现场「杂质非常多」「不稳定」)。折成可见文本后坐标才对齐。
        """
        with self._lock:
            n = len(self._lines)
            lo = max(0, int(l0))
            hi = min(n - 1, int(l1))
            if lo > hi:
                return ""
            visible: List[str] = []
            for i in range(lo, hi + 1):
                v = self._lines[i]
                raw = _resolve_ref(v) if isinstance(v, LiveRef) else str(v)
                visible.append(_visible_text(raw))
            if not visible:
                return ""

            flat = "\n".join(visible)

            def _col_map(row: int) -> "list":
                """第 row 行「行内可见字符下标 → flat 内字符下标」映射。

                2026-11-27 列语义修正 (第二轮): prompt_toolkit 喂给 `mouse_handler`
                的 `position.x` 是**渲染后可见文本的字符下标** (ANSI 容器里
                `yx_to_rowcol` 登记的 col, 双宽字符只在左半侧登记、右半侧 KeyError
                回退, 所以 CJK 宽字符永远落回它自己, 不被截半), **不是屏幕列**。
                旧实现按"屏幕列 (CJK=2 列)"去映射 → CJK 行整段错位, 且鼠标在
                ASCII/CJK 行间移动时截断位置"跳" (用户现场「非常不稳定」)。

                本映射: 行内下标 j (0 起, 每个可见字符占 1 下标) → 该行在 flat
                里对应字符的全局下标。越界下标钳到行尾。
                """
                # 该行在 flat 里的起点偏移 (前面每行 = 字符数 + 1 个 `\n`)
                row_off = 0
                for i in range(row):
                    row_off += len(visible[i]) + 1
                ln = len(visible[row])
                # spans[j] = 行内下标 j 对应的 flat 全局下标 (行内下标 j 就是 flat 里的
                # 第 row_off + j 个字符, 1:1 线性, 宽字符不摊列 —— 因为 position.x
                # 本身就是字符下标, 不是屏幕列)
                spans = [row_off + j for j in range(ln)]
                if not spans:
                    spans = [row_off]
                return spans

            def _clamp_span(spans: "list", col: int) -> int:
                col = int(col)
                if col <= 0:
                    return spans[0]
                if col >= len(spans) - 1:
                    return spans[-1]
                return spans[col]

            # 逐字符截断 (2026-11-27, 第二轮修正): c0/c1 是**行内可见字符下标**
            # (prompt_toolkit `position.x` 真实口径, ANSI 转义不占位, CJK 宽字符
            # 占 1 下标), 经 `_col_map` 映射到各行的 flat 全局下标后, 对 flat 做
            # **一次** `[a : b+1]` 切片 —— CJK 宽字符永远不被截半 (鼠标点在它
            # 左/右半侧都落回同一字符下标)。
            # c1 为「终点下标」= 包含到第 c1 个字符 (与旧口径 `line[:c1+1]` 一致)。
            #
            # 行号换算: visible[0] = 全局 lo 行, visible[-1] = 全局 hi 行
            # 越界语义 (2026-11-27): 首行 c0 越界 → 该行贡献空; 末行 c1 越界 → 取到行尾
            spans_start = _col_map(0)
            spans_end = _col_map(len(visible) - 1)
            # 首行: c0 超过行字符数 (len(spans_start)-1) → 起点钳到行尾之后 (该行贡献空)
            if c0 >= len(spans_start):
                a = spans_start[-1] + 1  # 行尾之后
            else:
                a = spans_start[c0]
            # 末行: c1 超过行字符数 → 终点钳到行尾 (取整行)
            if c1 >= len(spans_end) - 1:
                b = spans_end[-1]
            else:
                b = spans_end[c1]
            if b < a:
                return ""
            return strip_control(flat[a:b + 1], keep_sgr=False)

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()
            self._pending = ""
            self._cache.clear()
        self._notify(0)

    def freeze_refs(self) -> int:
        """把所有引用行按**当前** provider 值解析一遍 (断开 provider 前的收尾快照)。

        返回更新的行数。只读内存, 不碰盘/子进程。
        """
        with self._lock:
            refs = [x for x in self._lines if isinstance(x, LiveRef)]
        n = 0
        for ref in refs:
            before = ref.last
            _resolve_ref(ref)
            if ref.last != before:
                n += 1
        if n:
            self._notify(0)
        return n


def _line_width(line) -> int:
    """一行 fragments 的显示宽度 (CJK 计 2)。"""
    try:
        from prompt_toolkit.utils import get_cwidth

        return sum(get_cwidth(t) for _s, t in line)
    except Exception:
        return sum(len(t) for _s, t in line)


def _pad_line_to(line, width: int):
    """把一行补空格补到窗口宽度 —— 让**每一个格子**都能被鼠标映射到。

    2026-11-08 用户现场「你往上面一移, 它就是上面一大片」的**真根因**:

    prompt_toolkit 的 `Window` 包装器把屏幕坐标换算成内容坐标时查
    `rowcol_to_yx`, 而这张表**只登记真的画了字符的格子**
    (`containers.py` 的 `copy_line`: `current_rowcol_to_yx[lineno, col+skipped]`)。
    日志里空行太多了 (每个区块前都有), 空行一格都没有 → 查表 KeyError →
    `x -= 1` 一路减到 -1 → 兜底 `Point(x=0, y=0)`。

    于是: **在空行上按下开始拖** → 锚点直接落到可视区第一行, 选区从窗口
    顶部算起 = "上面一大片"; 同理单击空行会复制到第 1 行的内容。
    补满空格后每个格子都有条目, 空行也能正确定位。
    """
    try:
        width = int(width)
        if width <= 0:
            return line
        cur = _line_width(line)
        if cur >= width:
            return line
        return list(line) + [("", " " * (width - cur))]
    except Exception:
        return line


def _visible_text(line: str) -> str:
    """ANSI 行 → **纯可见文本** (鼠标列坐标的坐标系就是这份文本)。

    2026-11-08 用户现场「杂质非常的多」: 复制出来的东西长这样 ——
        st:\x1b[0m 我打算花2000块去杭州旅游 …\n\x1b[2;35m📋 工作记忆…\x1b[0m
    全是原样带走的 SGR 转义字节。

    更糟的是**列坐标也被颜色码占用了**: prompt_toolkit 给的 `position.x` 是
    渲染后可见文本里的字符下标 (它在 `_copy_body` 里按"可见字符"逐格记 col,
    转义序列不占格), 而旧实现拿它去切**带转义序列的原始串** —— 于是
    `'\x1b[2;35m…'` 的列 0..4 取出来是 `'\x1b[2;3'`, 整行选区偏 9 格。
    带颜色的行全错、不带颜色的行正常 = 用户说的「非常不稳定」。

    所以: 一律先把行折成可见文本, 再按列切。
    """
    if not line or "\x1b" not in line:
        return line
    try:
        frags = _parse_ansi(line)
    except Exception:
        return strip_control(line, keep_sgr=False)
    return "".join(t for st, t in frags if "[ZeroWidthEscape]" not in st)


def _parse_ansi(text: str) -> list:
    """ANSI 字符串 → prompt_toolkit StyleAndTextTuples (坏输入绝不抛)。"""
    if not text:
        return []
    if "\x1b" not in text:
        return [("", text)]
    try:
        from prompt_toolkit.formatted_text import ANSI, to_formatted_text

        raw = list(to_formatted_text(ANSI(text)))
    except Exception:
        return [("", text)]
    # ANSI 解析器会按字符碎成一段段; 合并同风格相邻段 (渲染快很多)
    merged: list = []
    for item in raw:
        style, frag = item[0], item[1]
        if merged and merged[-1][0] == style:
            merged[-1] = (style, merged[-1][1] + frag)
        else:
            merged.append((style, frag))
    return merged or [("", text)]


# ── UIControl ───────────────────────────────────────────────────────────────

class LogControl(UIControl):
    """只渲染可视窗口的日志控件 (prompt_toolkit UIControl 协议)。
    `scroll_back` = 从底部上翻的行数 (0 = 跟随最新)。
    """

    def __init__(self, buffer: LogBuffer):
        self.buffer = buffer
        self.scroll_back = 0
        self.view_height = 10
        # 2026-10-30 鼠标点块 (P2 落地): 点击回调 + 渲染期行→sid 快照。
        # 快照随 create_content 刷新 (每帧一份), 点击只查快照 (见 sids_for_range)。
        self.on_line_click: Optional[Callable[[str], None]] = None
        self._click_sids: Tuple[str, ...] = ()
        # 2026-11-08 应用内选区复制 (对标 OpenCode console triggerCopy):
        # 左键按下 → 拖拽 → 抬起; 全程只读 LogBuffer 内存, 抬起时写剪贴板。
        # 纯单击 (DOWN→UP 无位移) 不写剪贴板, 交还点块进窗口语义。
        self._sel_anchor: Optional[Tuple[int, int]] = None  # (行索引, 列) 按下时
        self._sel_head: Optional[Tuple[int, int]] = None    # (行索引, 列) 拖拽中
        self._sel_active = False
        # 2026-11-08 稳定性修复: prompt_toolkit 开的是 `?1003h` —— **不按键的
        # 鼠标移动也会上报 MOUSE_MOVE**。没有这个开关时, 复制完之后鼠标随便
        # 一动就把选区续到别处 (用户现场: "往上一移就是上面一大片", "复制好了
        # 鼠标往下走一会又变成别的东西")。只有 DOWN 按下期间才允许改 head。
        self._sel_pressed = False
        # 2026-11-08 稳定性修复②: 拖选期间**冻结可视窗口起点**。
        # 日志是活流 (子代理工具流水一直在进), 旧实现每次 MOVE/UP 都用
        # 「当前 total」重算 start —— 每新来一行, 同一个屏幕行的全局行号就 +1,
        # 于是选区自己往下长 ("往上一移就是上面一大片")。按下的那一刻拍下
        # start, 整个拖拽期间渲染和坐标映射都吃这一份快照: 屏幕行 ↔ 全局行
        # 全程稳定, 新行先堆在窗口下方, 松手再跟上。
        self._sel_freeze_start: Optional[int] = None
        # 2026-11-28 第五轮·活块根治: 拖选定稿 (复制完) 那一刻, 把选区内**每行的
        # 可见文本**拍下 (逐行)。后续渲染时高亮层拿这份快照去**活块行里逐字匹配**
        # (见 `_get_line`), 不再按鼠标列号实时算截断 —— 因为活块行 (LiveRef) 每帧
        # 原地变字, "实时按列截断" 的高亮会跟着变字的行跳来跳去 (用户现场「字在
        # 动、黑框在动得更乱」)。钉死到「我复制那一刻看到的那段」才稳。
        # None = 无钉死选区 (未复制过 / 已清); 普通行恒匹配 (自身即快照), 活块行
        # 内容滚出快照就不亮 (不骑死在活块上)。
        self._sel_pin: Optional[Tuple[int, int, List[str]]] = None
        self.on_copy: Optional[Callable[[str], None]] = None  # 自定义剪贴板钩子
        # 2026-11-08 用户要求「复制提示不该出现在日志区」: 复制完只**回调**一次,
        # 由 UI 侧 (底栏短暂提示) 负责反馈 —— LogControl 绝不往 LogBuffer 写行。
        self.on_copied: Optional[Callable[[int], None]] = None
        # 2026-12-19 拖选边缘跟手 (sticky edge, 清 2026-11-08 遗留「拖选无自动滚屏」):
        # 拖选期间最后一次 MOVE 时鼠标停在日志窗**上边缘区 (y<=1) / 下边缘区
        # (y>=H-2)** 的方向标记 —— pt_app 的 `_drag_follow_loop` (~0.1s/tick) 调
        # `drag_edge_step()` 把冻结窗口沿该方向推, 选区随之伸出可视窗口; 撞到
        # 缓冲顶 / 底就停。"up" / "down" / None; 只有左键按着 (_sel_pressed)
        # 时才有意义, 松手 / 丢释放事件立刻清。
        self._sel_edge_follow: Optional[str] = None

    # ── 选区复制 (2026-11-08) ───────────────────────────────────────────────

    def _view_start(self) -> int:
        """可视窗口首行的全局行号 —— 渲染与鼠标坐标映射的**单一来源**。

        正在拖选 (`_sel_pressed`) 时返回按下那一刻的快照, 不再随新行漂移。
        """
        if self._sel_pressed and self._sel_freeze_start is not None:
            return max(0, int(self._sel_freeze_start))
        total = self.buffer.line_count()
        max_back = max(0, total - self.view_height)
        back = min(self.scroll_back, max_back)
        return max(0, total - self.view_height - back)

    def _put_clipboard(self, text: str) -> None:
        """写剪贴板 (on_copy 钩子优先, 否则 pbcopy); 失败吞掉, 不炸鼠标回调。"""
        try:
            if self.on_copy is not None:
                self.on_copy(text)
            else:
                import subprocess

                subprocess.run(
                    ["pbcopy"], input=text.encode("utf-8"), timeout=2, check=False,
                )
        except Exception:
            pass

    def _notify_copied(self, text: str) -> None:
        """复制完成 → 只通知 UI 层 (行数), **不往日志区写任何行**。

        2026-11-08 用户现场: 每复制一次就在日志里追加一条
        `✓ 已复制 N 行到剪贴板`, 把日志刷乱、还会被下一次拖选选中。
        反馈改由 `pt_app.flash()` 走底栏分隔线 (1.6s 自动消失)。
        """
        cb = self.on_copied
        if cb is None:
            return
        try:
            cb(text.count("\n") + 1)
        except Exception:
            pass

    def copy_all(self) -> str:
        """复制全部日志缓冲到剪贴板, 返回全量文本.

        只复制落定行 (不含未落定 pending 行), 不限可视窗口.
        剪贴板内容剥 ANSI (与拖选/单击复制同一通道).
        空缓冲时返回 "" 且不写剪贴板、不触发 on_copied.
        """
        text = self.buffer.text()
        if not text:
            return ""
        text = strip_control(text, keep_sgr=False)
        self._put_clipboard(text)
        self._notify_copied(text)
        return text

    def _copy_selection(self) -> str:
        """定稿选区并写剪贴板, 返回选中文本 (空选区返回 "")。

        反向拖选 (从下往上) 时**整对坐标互换** (行 + 列一起) —— 列语义是
        "起点那行截尾 / 终点那行截头", 只换行不换列会把截断位置安到别的行上
        (2026-11-08 修: 用户习惯往上拖, 旧实现会在首行按末行的列截)。

        2026-11-28 活块根治 (用户「字在动、黑框在动得更乱」): 复制完成那一刻
        **拍下逐行可见文本** (`_sel_pin`), 渲染层不再按鼠标列号实时算截断 ——
        活块行 (LiveRef) 每帧原地变字, 实时列截断的高亮会跟着跳; 钉死到
        「我复制那一刻看到的那段」, 后续渲染拿快照去活块行里逐字匹配
        (见 `_get_line`), 匹配不上 (内容滚出) 就不亮, 不骑死在活块上。
        调用方清选区时同步清 `_sel_pin` (见 `_clear_selection`)。
        """
        if self._sel_active and self._sel_anchor and self._sel_head:
            (dl, dc), (ul, uc) = self._sel_anchor, self._sel_head  # D=按下, U=抬起
            if dl > ul or (dl == ul and dc > uc):
                (dl, dc), (ul, uc) = (ul, uc), (dl, dc)
            text = self.buffer.get_lines_text(dl, dc, ul, uc)
            if text:
                self._put_clipboard(text)
                self._notify_copied(text)
            # 钉快照: 逐行可见文本 (与 get_lines_text 同口径)。单行选区也钉
            # (复制的是截断段, 活块行变字后照样匹配不中就灭, 语义一致)。
            self._sel_pin = self._pin_snapshot(dl, dc, ul, uc)
            return text
        self._clear_selection()
        return ""

    def _pin_snapshot(self, dl: int, dc: int, ul: int, uc: int) -> Tuple[int, int, List[str]]:
        """拍下「复制那一刻」选区内每行的可见文本 (首行截头/末行截尾)。

        渲染层高亮拿这份快照去活块行里逐字匹配: 行内容没变 → 亮快照那段;
        活块行原地刷新后这段滚出去了 → 匹配不上就不亮 (不骑死)。
        """
        rows: List[str] = []
        total = self.buffer.line_count()
        for i in range(dl, ul + 1):
            if i < 0 or i >= total:
                rows.append("")
                continue
            raw = self.buffer.raw_line(i)
            vis = _visible_text(raw)
            if i == dl and dc:
                vis = vis[dc:]
            if i == ul:
                # uc 是**含**的末位可见字符下标 (与 get_lines_text / 高亮层
                # keep_until 同口径): 截到 uc (含)。越界 (>= 行长) = 整行。
                if 0 <= uc < len(vis):
                    vis = vis[:uc + 1]
            rows.append(vis)
        return (dl, ul, rows)

    def _clear_selection(self) -> None:
        self._sel_anchor = self._sel_head = None
        self._sel_pin = None

    # UIControl 协议 ─────────────────────────────────────────────────────────
    def reset(self) -> None:
        return None

    def is_focusable(self) -> bool:
        return False

    def get_key_bindings(self):
        return None

    def mouse_handler(self, event):
        """异常安全外壳 —— 鼠标回调里的任何异常都不许冒到事件循环。

        为什么要这层: prompt_toolkit 的按键/mouse 回调是在 `read_from_input`
        (loop reader) 里跑的, 抛出的异常不会冒到 `run_async`, 而是进
        `loop.call_exception_handler` → `Application._handle_exception`
        → "Press ENTER to continue..." 崩溃屏 (2026-11-08 已因样式 bug 踩过一次)。
        鼠标这种高频、外部输入驱动的路径必须是"打死也不抛"。
        """
        try:
            return self._mouse_handler_impl(event)
        except Exception:
            return NotImplemented

    def _mouse_handler_impl(self, event):
        """鼠标点块 → 进该子代理的聚焦窗口; 拖拽 → 应用内选区复制。

        坐标系: prompt_toolkit 的 `Window` 包装器会把**屏幕坐标**换算成
        "控件内容内坐标"再交给 `UIControl.mouse_handler` (`containers.py`
        的 `yx_to_rowcol`) —— `position.x` = 列 (字符数), `position.y` = 行号。

        语义 (2026-11-08 对齐 OpenCode console triggerCopy):
        - `MOUSE_DOWN` (左键, 无 Shift/Alt) → 记录锚点, 置 `_sel_pressed` (拖选中)
        - `MOUSE_MOVE` **且左键仍按着** → 更新头部坐标; 裸移动 (?1003h 会一直发)
          → `NotImplemented`, 既不改选区也不重绘
        - `MOUSE_UP` **且确实处于按下态** → 有位移: 写剪贴板; 无位移: 走 `on_line_click`
        - 没按下就来的 UP / MOVE (stray) → 一律 `NotImplemented`, 不复制任何东西
        - 带 Shift/Alt → 一律 `NotImplemented`, 终端原生拖选接管
        - 其它控件行为 (滚轮 / 右键等) → `NotImplemented` 交还原 handler

        边缘跟手 (2026-12-19): MOVE 顺带记下鼠标所在上/下边缘区
        (`_sel_edge_follow`), 窗口实际由 pt_app 的 `_drag_follow_loop` 按
        ~0.1s/tick 调 `drag_edge_step()` 推进 —— 本 handler 只记账不滚屏。

        只读内存 + 一次回调调用 (回调内部只换显示源, 不查库不排队)。
        写剪贴板是鼠标抬起时的一次性动作, 不违反"渲染路径只读内存"红线。
        """
        try:
            from prompt_toolkit.mouse_events import (
                MouseEventType, MouseModifier, MouseButton,
            )
        except Exception:  # pragma: no cover — 无 prompt_toolkit 的桩环境
            return NotImplemented

        kind = getattr(event, "event_type", None)

        # Shift/Alt 修饰键 → 终端原生接管 (与 OpenCode/ratatui 语义一致)
        _mods = getattr(event, "modifiers", frozenset())
        if any(m in _mods for m in (MouseModifier.SHIFT, MouseModifier.ALT)):
            return NotImplemented

        def _global_line_idx(event) -> int:
            """控件内 y → LogBuffer 全局行索引 (与本次渲染同一份 `_view_start`)。

            `_view_start()` 在拖选期间被冻结 —— 否则日志一进新行, 同一个屏幕行
            的全局行号就变了, 选区自己往下长 (2026-11-08 用户现场)。
            """
            start = self._view_start()
            try:
                y = int(getattr(getattr(event, "position", None), "y", 0))
            except Exception:
                y = 0
            return start + max(0, y)

        def _col(event) -> int:
            try:
                return int(getattr(getattr(event, "position", None), "x", 0))
            except Exception:
                return 0

        if kind is MouseEventType.MOUSE_DOWN:
            _btn = getattr(event, "button", None)
            if _btn is not MouseButton.LEFT:
                return NotImplemented
            self._sel_freeze_start = self._view_start()   # 先冻结, 再算坐标
            idx = _global_line_idx(event)
            col = _col(event)
            self._sel_anchor = (idx, col)
            self._sel_head = None          # head 在 MOVE 或 UP 时才定稿
            self._sel_active = True
            self._sel_pressed = True       # 只有这之后 MOVE/UP 才参与选区
            self._sel_edge_follow = None   # 边缘跟手方向由之后的 MOVE 重新定
            return None

        if kind is MouseEventType.MOUSE_MOVE:
            # 只有"左键按着"才算拖选: ?1003h 会把裸移动也发过来,
            # 不设这道闸选区就跟着鼠标乱跑 (2026-11-08 用户现场)。
            if not self._sel_pressed or self._sel_anchor is None:
                return NotImplemented
            if getattr(event, "button", None) is not MouseButton.LEFT:
                # 按着却报"无按键" = 丢了释放事件: 有实质选区就地定稿, 别让它
                # 继续飘; 没实质选区就整体作废 (下次 DOWN 重新开始)。
                self._sel_pressed = False
                self._sel_freeze_start = None
                self._sel_edge_follow = None
                if self._sel_head and self._sel_head != self._sel_anchor:
                    # 先钉快照+复制, 再清坐标 (钉快照保留, 理由见 MOUSE_UP 拖选路径)。
                    self._copy_selection()
                    self._sel_active = False
                    self._sel_anchor = self._sel_head = None
                else:
                    self._sel_active = False
                    self._clear_selection()
                return None
            new_head = (_global_line_idx(event), _col(event))
            # 边缘跟手 (2026-12-19): 记下鼠标停在哪个边缘区 —— pt_app 的
            # `_drag_follow_loop` (~0.1s/tick) 据此调 `drag_edge_step()` 推冻结
            # 窗口, 选区跟着伸出可视窗口 (鼠标物理顶到屏幕边动不了也继续滚)。
            # 每次 MOVE 都重记 (哪怕 head 没变), 因为离开边缘区要立刻停跟。
            try:
                _ey = int(getattr(getattr(event, "position", None), "y", 0))
            except Exception:
                _ey = 0
            _H = max(1, self.view_height)
            if _ey <= 1:
                self._sel_edge_follow = "up"
            elif _H >= 4 and _ey >= _H - 2:
                self._sel_edge_follow = "down"
            else:
                self._sel_edge_follow = None
            if self._sel_head == new_head:
                return NotImplemented   # 没变化 → 不 invalidate, 不重绘
            self._sel_head = new_head
            return None

        if kind is MouseEventType.MOUSE_UP:
            # 没按下就来的 UP (复制完随手动鼠标、在别处按下拖进来等) 一律忽略:
            # 否则会把"锚点 → 当前鼠标位置"当成新选区又复制一块 (用户现场
            # "本来复制好了, 鼠标往下面走一会又变成另外一些东西")。
            if not self._sel_pressed:
                return NotImplemented
            # 顺序很关键: **先**按冻结窗口算坐标 (此时 `_sel_pressed` 还是 True,
            # `_view_start()` 才会返回按下时的快照), **再**清按下态。
            # 反过来会让 UP 的 y 落到滚动后的窗口里 → 选区末端指到别的行。
            idx = _global_line_idx(event)
            col = _col(event)
            self._sel_pressed = False
            self._sel_freeze_start = None   # 坐标已拍下, 立刻解冻跟随底部
            self._sel_edge_follow = None     # 松手即停跟手, 别把窗口推走
            dragged = False
            if self._sel_active and self._sel_anchor:
                self._sel_head = (idx, col)
                (l0, c0), (l1, c1) = self._sel_anchor, self._sel_head
                dragged = (l0 != l1) or (c0 != c1)
                if dragged:
                    # 先钉快照+复制 (此刻 _sel_active/anchor/head 还在, _copy_selection
                    # 能读到选区), 清选区时**只清坐标**, 钉快照 _sel_pin 保留 ——
                    # 渲染层拿它去活块行里逐字匹配: 行没变就亮快照那段, 活块原地
                    # 刷新把这段滚出就自动灭 (不骑死在会原地变字的活块上)。
                    # 注意: _clear_selection 会把 _sel_pin 也清掉 (它只用于"整体
                    # 作废选区"), 这里复制完要保留钉, 所以只清 anchor/head。
                    self._copy_selection()
                    self._sel_active = False
                    self._sel_anchor = self._sel_head = None
            if not dragged:
                # 纯单击: 块行 → 进聚焦窗口 (原有点块语义, 守卫已锁定, 勿改);
                # 普通行 → **不做任何事** (2026-11-30 用户"太敏感, 点一下就感觉
                # 复制, 不要这种")。旧实现这里会整行复制 + 钉 _sel_pin 黑框,
                # 导致鼠标在日志区随便点一下就复制一行、还留一块黑框。现在
                # 单击普通行既不写剪贴板、也不钉框, 复制只能通过**拖拽选区**。
                # 注意: 这里只清本轮的选区坐标 (anchor/head/active), **不动
                # _sel_pin** —— 问题3 (拖选复制后黑框残留) 用户要求本轮不解决,
                # 保留拖选已钉的快照, 不动它。
                self._sel_active = False
                y = -1
                try:
                    y = int(getattr(getattr(event, "position", None), "y", -1))
                except Exception:
                    y = -1
                did_focus = False
                if self.on_line_click is not None and self._click_sids:
                    if 0 <= y < len(self._click_sids):
                        sid = self._click_sids[y]
                        if sid:
                            try:
                                self.on_line_click(sid)
                            except Exception:
                                pass
                            did_focus = True
                # 普通行单击: 只清坐标, 不复制、不钉框 (点块进窗口路径同样清坐标)。
                # 与整段作废不同, 这里**不调 _clear_selection()** —— 那个会把
                # 拖选复制留下的 _sel_pin 一起清掉 (问题3 本轮不动, 保留钉)。
                self._sel_anchor = self._sel_head = None
                return None

        return NotImplemented

    def create_content(self, width: int, height: int):
        """异常安全外壳: 渲染炸一次 = 整屏 TUI 崩, 所以兜一层空内容。"""
        try:
            return self._create_content_impl(width, height)
        except Exception:
            from prompt_toolkit.data_structures import Point
            from prompt_toolkit.layout.controls import UIContent

            return UIContent(
                get_line=lambda i: [],
                line_count=0,
                cursor_position=Point(x=0, y=0),
                show_cursor=False,
            )

    def _create_content_impl(self, width: int, height: int):
        from prompt_toolkit.data_structures import Point
        from prompt_toolkit.layout.controls import UIContent

        self.view_height = max(1, height)
        total = self.buffer.line_count()
        # 拖选期间用按下那一刻的窗口起点 (与鼠标坐标映射同一份快照),
        # 新来的日志先堆在窗口下方 —— 否则选区会随输出自己漂。
        start = self._view_start()
        count = max(0, min(height, total - start))

        # 点击映射: 与本次渲染同一份区间/同一份行数, 保证 y 对齐。
        try:
            self._click_sids = self.buffer.sids_for_range(start, count)
        except Exception:
            self._click_sids = ()

        # 拖选高亮 (2026-11-08): 选中行追加 sel_hi 背景样式, 让用户"看见"选区
        # 2026-11-27 修正: 高亮也按列截断 (首行从 c0 起, 末行到 c1 止), 与 get_lines_text
        # 的"逐字符连续流"语义一致, 避免"看见整行高亮但复制是截断的"错位。
        _sel_range = None
        _sel_cols = None
        if self._sel_active and self._sel_anchor:
            _a = self._sel_anchor
            _h = self._sel_head or _a
            if _a[0] > _h[0] or (_a[0] == _h[0] and _a[1] > _h[1]):
                _a, _h = _h, _a
            _sel_range = (_a[0], _h[0])   # 全局行号 [起, 止]
            _sel_cols = (_a[1], _h[1])    # 屏幕列 [起, 止] (2026-11-27 新增)

        def _get_line(i: int):
            g = start + i
            # 补满宽度: 空行/行尾也要能被鼠标命中 (见 _pad_line_to 的事故说明)
            line = _pad_line_to(self.buffer.get_line(g), width)
            # ── 模式 A: 复制后钉快照 (2026-11-28 活块根治) ─────────────────
            # 选区坐标已清, 但 _copy_selection 拍下了「复制那一刻」逐行可见文本
            # (_sel_pin)。活块行 (LiveRef) 每帧原地变字, 按鼠标列号实时截断会
            # 跟着跳 —— 所以拿快照去活块行里**逐字匹配**: 这段还在行里就亮它,
            # 滚出了就不亮 (不骑死在活块上)。普通行自身就是快照, 永远匹配。
            _pin = self._sel_pin
            if _pin and not (self._sel_active and self._sel_anchor):
                _pin_dl, _pin_ul, _pin_rows = _pin
                if _pin_dl <= g <= _pin_ul and isinstance(line, list):
                    try:
                        snap = _pin_rows[g - _pin_dl]
                        if snap:
                            cur = _visible_text(self.buffer.raw_line(g))
                            found_at = cur.find(snap)
                            if found_at >= 0:
                                lo, hi = found_at, found_at + len(snap)
                                out = []
                                char_count = 0
                                for seg in line:
                                    style, text = seg[0], seg[1]
                                    if not text:
                                        out.append(seg)
                                        continue
                                    seg_chars = len(text)
                                    seg_start_char = char_count
                                    seg_end_char = char_count + seg_chars  # 不含
                                    eff_start, eff_end_excl = lo, hi
                                    hi_in_seg = min(seg_chars, eff_end_excl - seg_start_char)
                                    lo_in_seg = max(0, eff_start - seg_start_char)
                                    if hi_in_seg > lo_in_seg:
                                        keep_text = text[lo_in_seg:hi_in_seg]
                                        out.append((f"{style} class:sel_hi" if style
                                                    else "class:sel_hi", keep_text))
                                        if hi_in_seg < seg_chars:
                                            out.append((style, text[hi_in_seg:]))
                                    char_count = seg_end_char
                                if any("sel_hi" in (s[0] or "") for s in out
                                       if isinstance(s, tuple) and len(s) >= 2):
                                    return out
                        return line
                    except Exception:
                        return line
                return line
            # ── 模式 B: 拖选中 (窗口冻结, 逐字符列截断, 第四轮口径) ──────────
            if _sel_range and _sel_range[0] <= g <= _sel_range[1] and isinstance(line, list):
                # 样式必须写成 `class:sel_hi` —— 裸词 `sel_hi` 会被 prompt_toolkit
                # 当成颜色值解析, 真渲染时抛 ValueError("Wrong color format")
                # (2026-11-08 事故: 那异常在事件循环 reader 回调里抛出 → TUI 崩进
                #  "Press ENTER to continue..." 且鼠标上报没关 → SGR 序列回显成乱码)。
                try:
                    # 2026-11-27 第三轮修正: 高亮也按**字符下标**精确截断
                    # (首行从 c0 个可见字符后起, 末行到 c1 个可见字符止), 与
                    # get_lines_text 的"行内可见字符下标"口径完全一致 —— 这样
                    # "看见的黑色选区" = "拿到的复制文本", 且因为 position.x
                    # 本身是字符下标 (1:1), 鼠标微动不会"跳"。
                    #
                    # 2026-11-28 关键修正: 截断必须基于**真实内容字符数** (不含
                    # _pad_line_to 补的行尾空格)。补空格段是为了让空行/行尾能被
                    # 鼠标命中 (见 _pad_line_to 事故说明), 但**不该被高亮** ——
                    # 旧实现把补空格也算进 char_count, 末行 keep_until 落在补空格
                    # 区 → 高亮延伸到行尾空格 (用户现场「黑色贯穿全宽」)。
                    # 修法: 取原始行 (未补空格) 的可见字符数 real_len, 截断窗口
                    # [skip, keep_until] 都钳到 real_len; 补空格段原样保留不高亮。
                    # 鼠标拖到补空格区 (c > real_len) = 拖到真实行尾, 高亮止于 real_len。
                    is_first = (g == _sel_range[0])
                    is_last = (g == _sel_range[1])
                    # 原始行 (未补空格) 的可见字符数 (ANSI 折掉, 每字符 1 下标, 与
                    # get_lines_text 的 len(visible[row]) 口径一致)。
                    # 注意: buffer.get_line() 返回的是 (style,text) 片段 list, 不能
                    # 直接 str() (会算出字符串化的 list, len 巨大) —— 必须用
                    # raw_line() 取解析后的原始字符串, 再折成可见文本。
                    real_len = len(_visible_text(self.buffer.raw_line(g)))
                    skip = _sel_cols[0] if (is_first and _sel_cols) else 0   # 首行跳过的可见字符数
                    keep_until = _sel_cols[1] if (is_last and _sel_cols) else None  # 末行保留到第几个 (含), None=全保留
                    # 钳到真实内容长: 拖到补空格区 = 拖到真实行尾
                    if is_first:
                        skip = min(skip, real_len)
                    if is_last and keep_until is not None:
                        keep_until = min(keep_until, real_len - 1) if real_len > 0 else 0

                    out = []
                    char_count = 0   # 当前行已输出的可见字符数
                    for seg in line:
                        style, text = seg[0], seg[1]
                        if not text:
                            out.append(seg)
                            continue
                        # 补空格段 (行尾, char_count 已 >= real_len) 原样保留, 不高亮
                        if char_count >= real_len:
                            out.append(seg)
                            char_count += len(text)
                            continue
                        seg_chars = len(text)
                        seg_start_char = char_count
                        seg_end_char = char_count + seg_chars  # 不含
                        # 这段在"保留窗口 [skip, keep_until] (首行/末行各自)"内的局部范围
                        eff_start = skip if is_first else 0
                        if is_last and keep_until is not None:
                            eff_end_excl = keep_until + 1
                        else:
                            # 中间行/非末行: 保留到真实行尾 (real_len), 补空格不高亮
                            eff_end_excl = real_len
                        # 钳到本段范围内
                        hi_in_seg = min(seg_chars, eff_end_excl - seg_start_char)
                        lo_in_seg = max(0, eff_start - seg_start_char)
                        if hi_in_seg > lo_in_seg:
                            keep_text = text[lo_in_seg:hi_in_seg]
                            out.append((f"{style} class:sel_hi" if style
                                        else "class:sel_hi", keep_text))
                            # 保留窗口外的剩余部分 (本段后半/后续补空格) 原样带回,
                            # 否则行尾字符丢失
                            if hi_in_seg < seg_chars:
                                out.append((style, text[hi_in_seg:]))
                        char_count = seg_end_char
                    # 若保留窗口在本行无可见字符 (skip >= keep_until+1, 或越界), 不高亮
                    if not any("sel_hi" in (s[0] or "") for s in out if isinstance(s, tuple) and len(s) >= 2):
                        return line
                    return out
                except Exception:
                    return line   # 高亮失败绝不能让渲染抛 (渲染异常 = 整屏 TUI 崩)
            return line

        return UIContent(
            get_line=_get_line,
            line_count=count,
            cursor_position=Point(x=0, y=max(0, count - 1)),
            show_cursor=False,
        )

    # 滚动 ──────────────────────────────────────────────────────────────────
    def scroll(self, delta: int) -> None:
        total = self.buffer.line_count()
        max_back = max(0, total - self.view_height)
        self.scroll_back = max(0, min(max_back, self.scroll_back + delta))

    def follow(self) -> None:
        self.scroll_back = 0

    # ── 拖选边缘跟手 (2026-12-19 sticky edge) ─────────────────────────────

    def drag_edge_step(self) -> bool:
        """拖选期间把冻结窗口沿鼠标所停的边缘推一步, 返回是否滚了。

        语义 (清 2026-11-08 遗留「拖选无自动滚屏」, 对标 OpenCode 拖选跟手):
        - 只在 `_sel_pressed` (左键按着) 且 `_sel_edge_follow` ∈ {"up","down"}
          (最后一次 MOVE 时鼠标停在日志窗上/下边缘区, 各 2 行) 时动手;
        - 每 tick 推 `max(1, view_height // 10)` 行: "up" = 冻结起点减小
          (露出更早的日志), "down" = 起点增大、**不越过 `total - view_height`**
          (露出最新的日志 / 跟住还在进的新行);
        - 撞到缓冲顶 / 底返回 False (调用方不 invalidate, 窗口停住)。

        MOVE 事件本身**不**滚屏 —— 唯一滚屏权威是 pt_app 的
        `_drag_follow_loop` (~0.1s/tick 调本方法), 单一节奏, 避免
        「MOVE 也推 + 计时器也推」双速。选区坐标是全局行号, 窗口挪了
        选区跟着伸出可视区, 复制 (`_copy_selection`) 口径不变。
        只读/写内存 (冻结起点 + 行数), 不碰盘、不跑子进程。
        """
        if not self._sel_pressed or self._sel_edge_follow is None:
            return False
        try:
            start = int(self._sel_freeze_start or 0)
        except Exception:
            return False
        step = max(1, self.view_height // 10)
        if self._sel_edge_follow == "up":
            new = max(0, start - step)
        else:
            total = self.buffer.line_count()
            new = min(start + step, max(0, total - self.view_height))
        if new == start:
            return False
        self._sel_freeze_start = new
        return True


class LinesControl(UIControl):
    """按可用宽度/高度渲染的只读文本控件 (分隔线 / 多行状态栏 / btw 侧栏)。

    `render(width, height)` 返回 `List[List[(style, text)]]` — 一行一个列表。
    宽度与**分配高度**由布局在 create_content 时传入 (整高面板要靠 height 画
    满边框, 只给宽度画不出整高框)。兼容 1 参 `render(width)` 旧调用 (状态栏 /
    分隔线), 不识别 height 的 lambda 自动降级。
    宽度由布局在 create_content 时传入, 右对齐的提示 / 贴边的分隔线才准
    (FormattedTextControl 拿不到宽度, 只能靠猜终端列数)。
    """

    def __init__(self, render):
        self.render = render
        # 一次探测 render 形参个数 (2 参 = 整高面板要 height; 1 参 = 旧调用降级)。
        # 放在构造期做, 热路径 (每次重绘) 不重复探测/不靠 except 分流。
        import inspect
        try:
            inspect.signature(render).bind(1, 1)
            self._takes_h = True
        except (TypeError, ValueError):
            self._takes_h = False

    # UIControl 协议 ─────────────────────────────────────────────────────────
    def reset(self) -> None:
        return None

    def is_focusable(self) -> bool:
        return False

    def get_key_bindings(self):
        return None

    def create_content(self, width: int, height: int):
        from prompt_toolkit.layout.controls import UIContent

        try:
            if self._takes_h:
                lines = self.render(width, height) or []
            else:
                lines = self.render(width) or []
        except Exception:
            lines = []
        # 报告完整可用高度：让 Window 在 VSplit 里撑满（对齐 _left_split）。
        # 超出内容的行渲染空白，invariant: get_line(i) 越界绝不抛。
        count = max(0, height)
        return UIContent(
            get_line=lambda i: lines[i] if i < len(lines) else [],
            line_count=count,
            show_cursor=False,
        )


# ── stdout 替身 ─────────────────────────────────────────────────────────────

class TuiStream(io.TextIOBase):
    """sys.stdout / sys.stderr 替身: 写入进 LogBuffer, 不落终端。

    `isatty()` 返回 True 是刻意的 —— Rich 据此输出彩色 ANSI (我们按 SGR 解析),
    `fileno()` 返回真实 fd, 让 Rich 的 `Console.size` 仍能拿到终端宽高。

    `tui_bridge = True` 是给**纯 stdlib 模块**的标记 (鸭子类型, 避免 core → cli
    反向依赖): `core.ui.spinner` 见到它就跳过原始 `\\r` 帧写屏 —— 全屏 TUI 里
    由底栏状态行显示"思考中", 不再往日志末尾/输入行糊一行浮动的 spinner。
    """

    tui_bridge = True

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, buffer: LogBuffer, on_change: Optional[Callable[[int], None]] = None,
                 real: Optional[Any] = None):
        super().__init__()
        self._buffer = buffer
        self._on_change = on_change
        self._real = real

    # io 协议 ────────────────────────────────────────────────────────────────
    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        if self._real is not None:
            try:
                return self._real.fileno()
            except Exception:
                pass
        try:
            return sys.__stdout__.fileno() or 1
        except Exception:
            return 1

    def write(self, s) -> int:  # type: ignore[override]
        if not s:
            return 0
        if isinstance(s, bytes):
            s = s.decode("utf-8", "replace")
        changed = self._buffer.feed(str(s))
        # 未落定行 (spinner / 活动线的 \r 重写) 也要重绘, 否则动画看不见
        if self._on_change is not None:
            try:
                self._on_change(changed)
            except Exception:
                pass
        return len(s)

    def flush(self) -> None:
        return None

    @property
    def buffer(self):  # rich 偶尔探测 .buffer (binary 模式)
        return self


# ── 全局开关 / 会话登记 ─────────────────────────────────────────────────────

_session = None          # 当前 TUISession (由 REPL 登记)
_installed = False
_orig_stdout = None
_orig_stderr = None
_orig_input = None
_bridge_out = None
_bridge_err = None
_lock = threading.RLock()


class TuiInputUnavailable(RuntimeError):
    """全屏 TUI 下无法从主线程同步读一行 (会死锁)。"""


def _rebind_logging_handlers(out_stream, err_stream) -> None:
    """把 logging 的 StreamHandler 换到 TUI 桥。

    `logging.StreamHandler()` 在**构造时**就抓住了当时的 sys.stderr:
    logger 在 TUI 启动前初始化 (enhanced_cli.main), 不重绑的话 WARNING 级日志
    会直接写到真实终端, 把 alt screen 写花。
    """
    import logging

    def _all_handlers():
        seen = set()
        roots = [logging.getLogger()]
        for obj in list(logging.Logger.manager.loggerDict.values()):
            if isinstance(obj, logging.Logger):
                roots.append(obj)
        for lg in roots:
            for h in lg.handlers:
                if id(h) in seen:
                    continue
                seen.add(id(h))
                yield h

    for h in _all_handlers():
        if not isinstance(h, logging.StreamHandler) or isinstance(h, logging.FileHandler):
            continue
        try:
            if h.stream is _orig_stderr:
                h.setStream(err_stream)
            elif h.stream is _orig_stdout:
                h.setStream(out_stream)
        except Exception:
            pass


def activate(session) -> None:
    """登记会话 + 接管 stdout/stderr/builtins.input。"""
    global _session, _installed, _orig_stdout, _orig_stderr, _orig_input
    global _bridge_out, _bridge_err
    with _lock:
        _session = session
        if _installed:
            return
        _orig_stdout = sys.stdout
        _orig_stderr = sys.stderr
        _orig_input = builtins.input
        bridge_out = TuiStream(session.log_buffer, _notify_change, real=_orig_stdout)
        bridge_err = TuiStream(session.log_buffer, _notify_change, real=_orig_stderr)
        _bridge_out, _bridge_err = bridge_out, bridge_err
        sys.stdout = bridge_out
        sys.stderr = bridge_err
        builtins.input = _tui_input
        _installed = True
        global _LIVE_ON
        _LIVE_ON = True
        _rebind_logging_handlers(bridge_out, bridge_err)


def _restore_logging_handlers() -> None:
    import logging

    for obj in [logging.getLogger()] + [
        v for v in list(logging.Logger.manager.loggerDict.values())
        if isinstance(v, logging.Logger)
    ]:
        for h in obj.handlers:
            if not isinstance(h, logging.StreamHandler) or isinstance(h, logging.FileHandler):
                continue
            try:
                if h.stream is _bridge_err:
                    h.setStream(_orig_stderr)
                elif h.stream is _bridge_out:
                    h.setStream(_orig_stdout)
            except Exception:
                pass


def deactivate() -> None:
    global _session, _installed, _orig_stdout, _orig_stderr, _orig_input
    global _bridge_out, _bridge_err, _LIVE_ON
    with _lock:
        _session = None
        _LIVE_ON = False
        if not _installed:
            return
        try:
            _restore_logging_handlers()
            if _orig_stdout is not None:
                sys.stdout = _orig_stdout
            if _orig_stderr is not None:
                sys.stderr = _orig_stderr
            if _orig_input is not None:
                builtins.input = _orig_input
        finally:
            _installed = False
            _bridge_out = _bridge_err = None


def is_active() -> bool:
    with _lock:
        return _session is not None
def active_session():
    with _lock:
        return _session


def _tui_log_buffer():
    """返回当前 TUI 会话的 LogBuffer，无活跃会话时返回 None。

    供 cli/thinking_trace.py、cli/thinking_engine.py 等模块在 TUI 路径下
    惰性获取日志缓冲区，用于写入 ThinkRef 等可折叠思考块。
    """
    session = active_session()
    if session is None:
        return None
    return getattr(session, "log_buffer", None)


async def maybe_offload(fn):
    """在 TUI 事件循环线程里执行"同步命令逻辑" → 丢到 worker 线程。

    为什么必须有这一步 (2026-10-29 用户现场: `/switch` 弹窗报"不受支持"):
        命令处理器内部是**同步**写法的 (curses 选择器 / `input()`)。主 REPL 的
        TUI 循环在事件循环线程里 `await _dispatch(...)`, 于是这些弹窗也在事件循环
        线程里跑 —— 要么阻塞(界面冻死), 要么走"交互弹窗不受支持"的降级分支。
        丢进 worker 线程后, `curses_ui._tui_pick` → `pick_blocking()`,
        `input()` → `blocking_input()`, UI 由事件循环线程正常画。

    **只对同步函数生效**。若 `fn` 是 async 函数（返回协程），直接在事件循环线程 await，
    不做线程卸载 —— 否则协程在 worker 线程里产生却无人 await，导致异步逻辑不执行。
    """
    import asyncio
    import inspect

    sess = active_session()
    if sess is not None and sess.on_loop_thread():
        # 如果是 async 函数/协程函数，直接在事件循环线程 await
        if inspect.iscoroutinefunction(fn):
            return await fn()
        # 同步函数：丢到 worker 线程执行
        # 注: fn() 在 worker 线程里执行; 若 fn 是 lambda 包了 async 方法 (如
        # enhanced_cli 的 handler_map), lambda() 会创建一个 coroutine 返回。
        # to_thread 把 coroutine 拿回事件循环线程 —— 必须检查并 await,
        # 否则 coroutine 被 GC → RuntimeWarning: never awaited。
        result = await asyncio.to_thread(fn)
        if inspect.iscoroutine(result):
            return await result
        return result
    # 非 TUI 或非事件循环线程：直接调用
    result = fn()
    if inspect.iscoroutine(result):
        return await result
    return result


def _notify_change(_n: int) -> None:
    sess = active_session()
    if sess is not None:
        sess.request_redraw()


# ── input() 兜底 ────────────────────────────────────────────────────────────

def _tui_input(prompt: str = "") -> str:
    """TUI 运行期间的 `builtins.input` 替身。

    * 后台线程 (executor, 如 model_picker 的 sync 选择器) → 通过会话阻塞取一行。
    * 事件循环线程 → 直接抛 TuiInputUnavailable: 阻塞等输入会把整个 TUI 冻住,
      宁可给一条明确错误 (调用方会打印出来), 也不要"终端卡死"。
    """
    sess = active_session()
    if sess is None:
        if _orig_input is not None:
            return _orig_input(prompt)
        raise EOFError
    if sess.on_loop_thread():
        raise TuiInputUnavailable(
            "全屏 TUI 模式下不能在主线程同步 input(): 请改用参数形式 (如 /model <名字>)"
        )
    return sess.blocking_input(prompt)
