"""Fleet Live — 执行期智能体视图覆盖层 (← 开 / ESC·q 关 / 1-2-3 切区, alt-screen 浮层)。

背景 (2026-10-13, 用户反馈"执行过程中没法用, TUI 设计不好"):
  fleet_view 三区视图此前只在 pt-app "等待输入且输入行为空" 时可按键打开,
  执行期终端没有任何按键通道 (spinner 的 "esc to interrupt" 只是打印文案, 没人读键) —
  而用户最想看的"子代理此刻在干嘛"恰好发生在执行期。本模块补上执行期通道:

  - 按键通道: daemon OS 线程 select 轮询读 fd 0, 字节级解码 (KeyDecoder,
    镜像 cli/curses_ui.py 的 60ms 单 ESC 歧义消解 + Kitty CSI-u + xterm 536 语义),
    解出的**键名**经 loop.call_soon_threadsafe 转发 — 线程本身**绝不碰 bus**
    (events.py 红线: 非线程安全, 约定 asyncio 单线程消费)。
  - 刷新: 事件驱动, 不轮询 — bus.subscribe 回调 (发布即重绘) + 每个转发键强制重绘。
  - alt-screen + fd 级静音: 开覆盖层先 ?1049h, 再 fd1→pipe 静音 — spinner (缓存
    sys.stdout 引用 8 帧/秒) / Rich 流水 / 子进程继承 全部落静音 pipe, 不撕覆盖层;
    catcher 线程持续排空进 buffer (1MB 上限)。关闭时还原 fd1 → ?1049l 切回主屏 →
    一次性回放全部缓存字节 — 主屏流水"像覆盖层从没开过", 零丢失。
    不 patch 任何 Python 层 stdout 写出方 (spinner/Rich 缓存引用使 Python 层替换无效,
    只有 fd 级 dup2 能全捕获)。开层期间静音缓存的流水尾 3 行渲染进覆盖层
    "主屏流水"面板 (OpenCode status 条式 "活动即数据", _stream_tail), 帧由 bus 事件
    + 0.5s 自排程链共同驱动; 面板只展示, 关层回放仍输出全部缓存字节, 两者不冲突。
  - termios: cbreak + **保留 ISIG** → Ctrl+C 打断语义与执行期今天完全一致。
  - 门控: posix / XIAOLEI_FLEET_LIVE!=0 / stdin+stdout 均 TTY / bus 可导入 —
    任一失败返回 no-op 上下文 (管道/CI/批处理/Windows 零感知)。

契约: fleet_live_guard() → async CM, 包裹一轮 handle_smart_request (接线 cli/repl.py 自然语言分支)。
纯函数面 (KeyDecoder/_dispatch_key/lines_to_ansi/_reader_loop) 全部可无终端单测。
"""
from __future__ import annotations

import atexit
import asyncio
import os
import re
import select
import shutil
import sys
import threading
import time
import traceback
from typing import List, Optional, Tuple

from cli import fleet_state
from cli import fleet_view
from core.multi_agent_v2.agents.subagent import events as _sub_events

# 首次激活打一行 (对齐 repl.py pt 诊断行惯例; 批处理 spinner 文案不改 — 那里无键通道)
_NOTICE_DONE = False
_NOTICE = (
    "[xiaolei] 执行中: ← 打开智能体视图 · 1/2/3 切区 · ↑↓ 选卡 · ENTER 查看 · o 全展/全收 · "
    "PgUp/PgDn 滚动 · 滚轮翻页 · 点卡片可选 (XIAOLEI_FLEET_LIVE=0 禁用)"
)

# 最外层已激活的 guard (重入哨兵): 嵌套/递归调用 (澄清弹窗重跑, 或多层入口双包)
# 时内层 __aenter__ 直接 passive 返回 — 防二次 cbreak / 二次键读线程 / 二次 bus 订阅
_ACTIVE_GUARD: Optional["FleetLiveGuard"] = None

# 调试探针 (2026-10-13 用户实跑"提示行出现但 TUI 没成功"): XIAOLEI_FLEET_LIVE_DEBUG=1
# 时把 按键/静音/回放/异常 全流水追加到 ~/.xiaolei/fleet_live_debug.log — 本机定位
# "按键到底到没到" 的第一手证据。关着零开销零写入。
_DEBUG = os.environ.get("XIAOLEI_FLEET_LIVE_DEBUG") == "1"


def _dbg(msg: str) -> None:
    if not _DEBUG:
        return
    try:
        p = os.path.join(os.path.expanduser("~"), ".xiaolei", "fleet_live_debug.log")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass

_ESC = 0x1B

# 单 ESC 消解窗口 — 镜像 curses_ui._decode_menu_key 的 stdscr.timeout(60)
# (慢速 PTY: 方向键字节可能跨 read 到达, 60ms 内续字节到达即按序列解)
ESC_DISAMBIGUATE_S = 0.060
# select 轮询间隔 (daemon 线程, 250ms 足够 — 刷新由事件驱动, 键延迟可忽略)
POLL_S = 0.25

# ── 样式表: fleet_view 的 class:fleet_* 类名 → ANSI 256 色 (对齐 pt_app.py 调色板) ──
_ANSI_STYLES = {
    "": "",
    "class:fleet_title": "\x1b[1m\x1b[38;5;180m",   # 橙色粗体
    "class:fleet_run": "\x1b[38;5;45m",             # 青绿
    "class:fleet_ok": "\x1b[38;5;118m",              # 绿
    "class:fleet_err": "\x1b[38;5;216m",             # 红
    "class:fleet_sel": "\x1b[1m\x1b[48;5;236m\x1b[38;5;231m",  # 深蓝底白字
    "class:fleet_dim": "\x1b[38;5;245m",             # 灰
    "class:fleet_muted": "\x1b[2m\x1b[38;5;240m",    # 暗灰 (方块内 RAW/OUTPUT 标签)
}

# ── 键表 ──
_CSI_FINAL = {ord("A"): "up", ord("k"): "up",
              ord("B"): "down", ord("j"): "down",
              ord("C"): "right", ord("D"): "left"}
# Kitty CSI-u 码点 (8656-8659 = 方向; 9/13/10 常用; 27=ESC; 余者不映射=忽略)
_CSI_U_CP = {8656: "left", 8657: "up", 8658: "right", 8659: "down",
             9: "tab", 13: "enter", 10: "enter", 27: "esc"}
# xterm modifyOtherKeys `\x1b[536;N~` 方向键码
_MOD_OTHER_KEYS = {224: "up", 225: "down", 226: "right", 227: "left"}
# 页面键 `\x1b[5~`/`\x1b[6~` (PageUp/PageDown) — 覆盖层内容滚动用
_PAGE_TILDE = {5: "pgup", 6: "pgdn"}
_MAX_PARAMS = 32  # 序列参数字节上限 — 超限作废 (防恶意/损坏序列无限累积)

# ── SGR 鼠标 (2026-10-18 P1: 设计稿§2"可点卡片切换选中项"的终端侧落地) ──
# 编码: `\x1b[<b;x;yM` (按下) / `...m` (释放, 忽略) — 1000h 按钮追踪 + 1006h SGR。
# b: 0=左键 1=中键 2=右键 64=滚轮上 65=滚轮下 (bit6=wheel, bit5=drag/motion)。
# 键名: 滚轮 → "mup"/"mdn" (归并到 pgup/pgdn 滚动); 左键按下 → "mclk:x:y"
# (x,y 终端 1-based 列/行, 由 _mouse_click 对 `_last_hits` 命中度映射并跳)。
_MOUSE_WHEEL = {0: "mup", 1: "mdn"}


def _mouse_key(params: str) -> Optional[str]:
    """SGR 鼠标参数 `b;x;y` (params 已去头 '<') → 键名; 非按钮事件返回 None。"""
    if not params or not params.startswith("<"):
        return None
    try:
        parts = params[1:].split(";")
        if len(parts) < 3:
            return None
        b = int(parts[0])           # x/y 只进 mclk 键名, 解析失败随 ValueError 丢弃
        int(parts[1]); int(parts[2])
    except ValueError:
        return None
    if b & 32:                      # drag/motion — 1000h 不应产生, 防御性忽略
        return None
    btn = b & 3
    if b & 64:                      # 滚轮 (bit6)
        return _MOUSE_WHEEL.get(btn)
    if btn in (0, 1, 2):            # 左/中/右按下
        return f"mclk:{parts[1]}:{parts[2]}"
    return None

_AREAS = ("main", "sub", "orch")
# 设计稿§2 视图态 (覆盖层布局): 分屏(主|子并排) / 子代理详情(选中卡全屏) / 主对话(右栏收起)。
# ←/→/tab 在三种视图间循环; area 由 view 派生 (split/detail→sub, main→main) 以复用光标/展开语义。
_VIEWS = ("split", "detail", "main")


def _csi_u_key(params: str) -> Optional[str]:
    """CSI-u 参数 → 键名 (无映射返回 None=忽略)。

    形态: `8656;1u` / `8656:1:1u` / 释放 `8656;1:3u` (event=3 忽略, 与 curses_ui 一致)。
    """
    if not params:
        return None
    parts = params.split(";")
    try:
        cp = int(parts[0].split(":", 1)[0])
    except ValueError:
        return None
    if len(parts) > 1:
        ev_fields = parts[1].split(":")
        if len(ev_fields) > 1 and ev_fields[1] == "3":  # 键释放
            return None
    return _CSI_U_CP.get(cp)


def _csi_tilde_key(params: str) -> Optional[str]:
    """CSI `~` 尾 (modifyOtherKeys) 参数 → 键名: `536;N` 方向 / `27;mod;cp` 通用 /
    `5~`/`6~` PageUp/PageDown。"""
    nums: List[int] = []
    for part in params.split(";"):
        try:
            nums.append(int(part.split(":", 1)[0]))
        except ValueError:
            nums.append(0)
    if len(nums) >= 2 and nums[0] == 536:
        return _MOD_OTHER_KEYS.get(nums[1])
    if len(nums) >= 3 and nums[0] == 27:
        return _CSI_U_CP.get(nums[2])
    if len(nums) == 1:
        return _PAGE_TILDE.get(nums[0])
    return None


class KeyDecoder:
    """字节流 → 键名 解码器 (读者线程侧, 逐字节喂 int)。

    状态: plain → ESC_WAIT (收到 0x1b) → SEQ (收到 `[`/`O`, 累积参数, 终字节解码)。
    单 ESC 判歧义由读者线程完成: pending_esc() 时等 ESC_DISAMBIGUATE_S, 无续字节则
    timeout() → "esc" (镜像 curses_ui stdscr.timeout(60) 语义)。
    未解释字节一律吞掉 (返回 None) — 防执行期敲入的杂字节污染下游 PT 输入行。
    """

    __slots__ = ("_state", "_params")

    def __init__(self) -> None:
        self._state = "plain"  # plain | esc_wait | seq
        self._params = ""

    def feed(self, byte: int) -> Optional[str]:
        """喂一个字节; 返回解出的键名或 None (等待续字节/吞掉)。"""
        if self._state == "plain":
            if byte == _ESC:
                self._state = "esc_wait"
                return None
            if byte in (0x0A, 0x0D):
                return "enter"
            if byte == 0x09:
                return "tab"
            if byte in (0x31, 0x32, 0x33):  # '1'/'2'/'3'
                return chr(byte)
            if byte == 0x15:
                return "pgup"   # Ctrl+U — 内容上翻 (半屏)
            if byte == 0x04:
                return "pgdn"   # Ctrl+D — 内容下翻
            if byte == ord("j"):
                return "down"
            if byte == ord("k"):
                return "up"
            if byte == ord("q"):
                return "q"
            if byte == ord("o"):
                return "o"  # M2: 全展开 / 全收 快捷键
            return None
        if self._state == "esc_wait":
            if byte in (ord("["), ord("O")):
                self._state = "seq"
                self._params = ""
                return None
            self._state = "plain"  # ESC + 非序列引导字节 — 吞掉
            return None
        # seq: 累积参数 (0x20-0x3F), 终字节 (0x40-0x7E) 收束
        if 0x20 <= byte <= 0x3F:
            if len(self._params) < _MAX_PARAMS:
                self._params += chr(byte)
            else:
                # 参数超限 → 整条序列作废 (防损坏/恶意序列, 后续字节按 PLAIN 重新解释)
                self._state = "plain"
                self._params = ""
            return None
        if 0x40 <= byte <= 0x7E:
            key = self._finish_seq(byte)
            self._state = "plain"
            self._params = ""
            return key
        self._state = "plain"  # 序列中出现非法字节 — 整条作废
        self._params = ""
        return None

    def pending_esc(self) -> bool:
        """刚收到裸 ESC, 还在等 60ms 续字节 — 读者线程据此消歧。"""
        return self._state == "esc_wait"

    def timeout(self) -> Optional[str]:
        """60ms 窗口结束仍无续字节 → 判定单 ESC。"""
        if self._state == "esc_wait":
            self._state = "plain"
            return "esc"
        return None

    def _finish_seq(self, final_byte: int) -> Optional[str]:
        if final_byte in _CSI_FINAL:
            return _CSI_FINAL[final_byte]
        if final_byte == ord("u"):
            return _csi_u_key(self._params)
        if final_byte == ord("~"):
            return _csi_tilde_key(self._params)
        if final_byte == ord("M"):          # SGR 鼠标按下 (释放 'm' 忽略, 防双发)
            return _mouse_key(self._params)
        return None


def _card_sids(guard) -> List[str]:
    """子区卡片 sid 序列 (光标取模 / enter 展开用); 数据面异常 → 空 (不动状态)。"""
    try:
        return [str(c.get("sid", "")) for c in fleet_view.sub_cards(guard.bus)]
    except Exception:
        return []


def _all_tool_keys(guard) -> set:
    """主区全展开时喂给 render 的已配对工具行 key 集合 — 复用 fleet_view._tool_keys
    对 drain 出的主区工具事件求 key (与渲染层展开判定同源)。数据面异常 → 空集合。"""
    try:
        from core.multi_agent_v2.agents.subagent.events import MAIN_AGENT_SID
        ev = [e for e in guard.bus.drain_recent(200, MAIN_AGENT_SID)
              if e.kind in ("tool_start", "tool_end")]
        return fleet_view._tool_keys(ev)
    except Exception:
        return set()


def _sid_tool_keys(guard, sid: str) -> set:
    """指定子代理的全展开工具行 key 集合 — 与 _all_tool_keys 同源, 但按 sid 过滤。

    供设计稿§2 detail/split 视图: 选中子代理日志展开时喂给 render_sub_detail。
    数据面异常 → 空集合 (红线: 展开态失败不炸覆盖层)。"""
    try:
        ev = [e for e in guard.bus.drain_recent(120, sid)
              if e.kind in ("tool_start", "tool_end")]
        return fleet_view._tool_keys(ev)
    except Exception:
        return set()


def _default_area(bus) -> str:
    """打开时默认区: 有子代理卡 → sub; 否则有编排卡 → orch; 否则 → main。
    保证执行期按 ← 打开即有内容 (纯 ReAct 无子代理时不再落进空的子区)。"""
    try:
        if fleet_view.sub_cards(bus):
            return "sub"
        if fleet_view.orch_cards(bus):
            return "orch"
    except Exception:
        pass
    return "main"


def _default_view(bus) -> str:
    """打开时默认视图: 有子代理卡 → split (主|子并排, 设计稿§2 交互起点);
    否则有编排卡 → main (全屏; area=orch 时 _redraw 会渲染 DAG); 否则 → main。

    2026-10-17: 有编排卡且无子代理卡时落 main (全屏) — 配合 _redraw 的
    area=orch 全屏分支, 编排 DAG 在默认态即可见 (修复"看不到 GS 编排")。"""
    try:
        if fleet_view.sub_cards(bus):
            return "split"
    except Exception:
        pass
    return "main"


def _term_cols() -> int:
    """覆盖层分屏列宽 — 终端列数 (非 TTY/异常回退 100, 与 _frame_budget 同一安全网思路)。"""
    import shutil
    try:
        return int(shutil.get_terminal_size((100, 24)).columns)
    except Exception:
        return 100


def _sync_area_from_view(guard) -> None:
    """view → area 派生: split/detail 都落在子代理语义 (area=sub, 复用光标/展开), main 落 main。"""
    guard.area = "main" if guard.view == "main" else "sub"


# _dispatch_key 默认区元数据 (派发见 _AREAS / _VIEWS 上方注释)
# 滚动半屏步长 (PgUp/PgDn/滚轮一次翻的行数 — 按 24 行终端取中值)
_SCROLL_STEP = 12

# 命中表候选类型:_scan_hits 输出 per-frame-row 候选列表, _mouse_click 消费。
# ("title", area) 区标题行 → 切区; ("detail_head",) 详情头 → 返回 split;
# ("card", idx) 子卡头/状态行 → 选卡; ("node", idx) ORCH 节点行 → 跳到该真卡。
_TITLE_MAP = (("■ 主代理", "main"), ("■ 子代理区", "sub"), ("■ 编排协作区", "orch"))
_HEAD_ICON_RE = re.compile(r"[▶●✓✗○⏸]")
_SID_RE = re.compile(r"\(([0-9a-f]{6})\)")


def _content_hits(bus, rows) -> List[List[tuple]]:
    """内容行 → 命中表 (2026-10-18 P1 鼠标): 行文本扫描出可点击候选。

    候选元组 (kind, payload, x0, x1): x0=None 表示整行可点 (卡片/节点)。
      ("card", idx) 子卡头/状态行 → 选卡; ("node", idx) ORCH 节点行 → 跳真卡;
      ("detail_head", 0, 0, 20) 详情头 → 返回 split;
      ("title", area, x0, x1) 区标题 → 切区 (split 头行左右两个标题各带 x 范围)。
    子卡头行的下一行 (状态行) 同挂该卡 — 卡片块面上下两行都可点。
    红线: 数据面异常 → 空候选表 (同长), 绝不破渲染。
    """
    hits: List[List[tuple]] = [[] for _ in range(len(rows))]
    try:
        import unicodedata as _u

        def _dcol(s: str) -> int:
            """前缀显示宽度 (CJK=2) — split 头行标题 x 范围用。"""
            return sum(2 if _u.east_asian_width(ch) in ("F", "W") else 1
                       for ch in s)

        sid6, tid6 = {}, {}
        for i, c in enumerate(fleet_view.sub_cards(bus)):
            sid6[str(c.get("sid", ""))[:6]] = i
            tid = str((c.get("orch") or {}).get("task_id") or "")
            if tid:
                tid6.setdefault(tid, i)
        for i, row in enumerate(rows):
            text = "".join(t for _, t in row)
            card_idx = None
            # 子卡头行 "(sid6)": 行还含状态图标 (▶/●/✓/…) 防误匹配杂文本
            m = _SID_RE.search(text)
            if m and _HEAD_ICON_RE.search(text):
                card_idx = sid6.get(m.group(1))
                if card_idx is not None:
                    hits[i].append(("card", card_idx, None, None))
                    if i + 1 < len(hits):   # 块面状态行同挂可点
                        hits[i + 1].append(("card", card_idx, None, None))
            # orch 节点行 "图标 tid [agent]": tid 在真卡映射里才挂 node
            if card_idx is None:
                nm = re.search(r"\s([○●✓✗⏸])\s(\S+)\s\[", text)
                if nm:
                    node_idx = tid6.get(nm.group(2))
                    if node_idx is not None:
                        hits[i].append(("node", node_idx, None, None))
            # 区标题 (split 头行左右标题同一行 — 各带 x 范围, _mouse_click 走列判定)
            for sub, area in _TITLE_MAP:
                start = 0
                while True:
                    k = text.find(sub, start)
                    if k < 0:
                        break
                    x0 = _dcol(text[:k])
                    hits[i].append(("title", area, x0, x0 + 22))
                    start = k + len(sub)
            if text.startswith("◄ 子代理详情"):
                hits[i].append(("detail_head", 0, 0, 20))
    except Exception:
        return [[] for _ in range(len(rows))]
    return hits


def _mouse_click(guard, xy: str) -> bool:
    """SGR 鼠标左键按下 `mclk:x:y` → 命中表选卡/切区 (设计稿§2"可点卡片切换选中项")。

    x/y 为终端 1-based 列/行; 帧从 `\x1b[H` 首行起算 → 行直接索引 frame_rows[y-1]。
    命中表 `_last_hits` 由最近一次 `_redraw` 渲染时同步建好; 无命中 (padding/空行)
    幂等返回 False。abs 红线同 _dispatch_key: 数据面异常一律安全降级 False。
    """
    try:
        xs, ys = xy.split(":")
        x, y = int(xs), int(ys)
    except ValueError:
        return False
    if y < 1:
        return False
    hits = getattr(guard, "_last_hits", None) or []
    if y > len(hits):
        return False
    cand = hits[y - 1]
    if not cand:
        return False
    left_w = getattr(guard, "_split_left_w", None)
    # 两级命中: ① 带 x 范围的候选 (split 头行左右两个标题) 按列命中;
    # ② 无 x 范围的行级候选 (卡片/节点/单一标题) 整行命中 — 卡片行不会与
    #    主区内容同行冲突, x 忽略。
    for kind, payload, x0, x1 in cand:
        if x0 is not None and 0 <= x0 <= x < x1:
            kind_p = (kind, payload)
            break
    else:
        kind_p = next(((k, p) for k, p, x0, _ in cand if x0 is None), None)
        if kind_p is None and cand and left_w is not None:
            # split 标题行 x 落在候选范围外 (点在标题文字与范围间缝) — 左/右栏兜底
            kind_p = ((cand[0][0], cand[0][1]) if x <= (left_w + 2)
                      else (cand[-1][0], cand[-1][1]))
        if kind_p is None:
            return False
    kind, payload = kind_p
    cur_area = getattr(guard, "area", "main")
    if kind == "title":
        target = payload
        if cur_area == target:
            return False        # 点自己所在区的标题 — 幂等
        guard.area = target
        sids = _card_sids(guard)
        guard.view = ("main" if target in ("main", "orch")
                      else ("split" if sids else "main"))
        guard.expanded = ""
        guard.expand_all = False
        guard.scroll = 0
        return True
    if kind == "detail_head":
        guard.area = "sub"
        sids = _card_sids(guard)
        guard.view = "split" if sids else "main"
        guard.expanded = ""
        guard.expand_all = False
        guard.scroll = 0
        return True
    if kind in ("card", "node"):
        return _select_card(guard, payload)
    return False


def _select_card(guard, idx: int) -> bool:
    """鼠标点卡 → 光标选卡 (orch 视图时先跳回 sub/split 基线)。"""
    sids = _card_sids(guard)
    if not sids or not 0 <= idx < len(sids):
        return False
    if getattr(guard, "area", "main") not in ("sub",):
        guard.area = "sub"
        guard.view = "split" if sids else "main"
        guard.expanded = ""
        guard.expand_all = False
        guard.scroll = 0
    if guard.view == "main":
        guard.view = "split"
    if guard.cursor == idx:
        return False   # 点已选中的卡 — 幂等, 不触发无谓重绘
    guard.cursor = idx
    return True


def _dispatch_key(guard, key: str) -> bool:
    """覆盖层按键 → 状态转移 (2026-10-18 P2: area/cursor/expanded 转移统一收编
    `cli/fleet_state` 公共件 — pt_app 空闲面板与覆盖层共用同一状态机, 告别手工
    镜像复制; 覆盖层特有的 view/scroll/expand_all 三视图语义留在本侧)。"""
    if not guard.open:
        if key == "left":
            guard.open = True
            guard.area = _default_area(guard.bus)
            guard.view = _default_view(guard.bus)
            guard.cursor = 0
            fleet_state.reset_details(guard)
            return True
        return False
    if key in ("esc", "q"):
        guard.open = False
        fleet_state.reset_details(guard)
        return True
    if key in ("pgup", "pgdn", "mup", "mdn"):
        # 内容滚动: pgup/mup = 看更早的行 (scroll 增), pgdn/mdn = 回向最新 (scroll 减)。
        # 视口快照时才 clamp (下限 0 / 上限 _redraw 按内容长度裁); 本步无实际位移
        # (贴底再下翻) 返回 False — 不触发无谓重绘。
        cur = max(0, int(getattr(guard, "scroll", 0) or 0))
        delta = _SCROLL_STEP if key in ("pgup", "mup") else -_SCROLL_STEP
        guard.scroll = max(0, cur + delta)
        return guard.scroll != cur
    if key.startswith("mclk:"):
        return _mouse_click(guard, key[5:])
    if key in ("1", "2", "3"):
        # jump_area 统一设区清展开; view 由 area 派生 — orch/main→全屏, sub→split
        # (2026-10-17 修复保留: 按 3 时 view=main 不再被 split 吞掉编排 DAG)。
        if not fleet_state.jump_area(guard, _AREAS[int(key) - 1]):
            return False
        guard.view = "main" if guard.area in ("main", "orch") else "split"
        return True
    if key in ("left", "right", "tab"):
        # 设计稿§2: ←→/tab 循环视图 (分屏→子代理详情→主对话→分屏)。无子代理时只落 main。
        # 2026-10-17: 若当前停在 orch 全屏 (area=orch), 先回基线 sub 再循环,
        # 否则 _sync_area_from_view 会把 area 打回 sub、编排全屏丢失。
        sids = _card_sids(guard)
        if getattr(guard, "area", "main") == "orch":
            # orch 全屏 → 先回基线 sub/split (不进入 view 循环, 全屏不丢)
            guard.area = "sub"
            guard.view = "split"
            _sync_area_from_view(guard)
            fleet_state.reset_details(guard)
            return True
        if not sids:
            guard.view = "main"
            _sync_area_from_view(guard)
            fleet_state.reset_details(guard)
            return True
        idx = _VIEWS.index(guard.view) if getattr(guard, "view", "main") in _VIEWS else 0
        step = -1 if key == "left" else 1
        guard.view = _VIEWS[(idx + step) % len(_VIEWS)]
        _sync_area_from_view(guard)
        fleet_state.reset_details(guard)
        return True
    if key in ("up", "down", "j", "k"):
        if guard.area != "sub":
            return False  # 主区/编排区无光标 (双入口同语义)
        sids = _card_sids(guard)
        delta = 1 if key in ("down", "j") else -1
        return fleet_state.move_cursor(guard, delta, len(sids))
    if key == "enter":
        # 非 sub 先切 sub; sub 切换光标卡展开 (fleet_state.expand_toggle 双入口同语义)
        return fleet_state.expand_toggle(guard, _card_sids(guard))
    if key == "o":  # 全展开 / 全收 (翻转 expand_all; 全展开时清单卡避免双轨)
        guard.expand_all = not getattr(guard, "expand_all", False)
        if guard.expand_all:
            guard.expanded = ""
        return True
    if key == "v":  # 对话视图 ↔ 卡片视图 (2026-10-29; 对话是产品默认)
        return fleet_state.toggle_mode(guard)
    return False


def lines_to_ansi(lines: List[List[Tuple[str, str]]], max_rows: Optional[int] = None) -> str:
    """fleet_view 样式段行 → 单帧 ANSI 串 (一次 write 到 stdout)。

    每行尾 `\x1b[0m\x1b[K` (复位 + 清到 EOL — 帧变短时不留上一帧残字);
    max_rows 截断 (执行侧每帧按终端行数重算, resize 自愈); 未知样式段忽略 (绝不把
    `class:` 字面量打到屏幕)。
    """
    rows = lines if max_rows is None else lines[:max_rows]
    out: List[str] = []
    for segs in rows:
        out.append("".join(_ANSI_STYLES.get(str(style), "") + text
                           for style, text in segs) + "\x1b[0m\x1b[K\n")
    return "".join(out)


def _frame_budget() -> int:
    """每帧行数上限 = 终端行数 - 2 (含提示行, 不写满末行防滚动; 最小 4)。"""
    try:
        # TerminalSize 只有 .lines/.columns (无 .rows 别名) — 用错属性会 AttributeError
        # 落进 except 静默降 4, 所有终端帧被截成 4 行 (主屏流水面板永远出不了帧)
        return max(4, shutil.get_terminal_size((80, 24)).lines - 2)
    except Exception:
        return 4


# ── 主屏流水尾面板 (静音期捕获的 agent 输出, OpenCode status 条式 "活动即数据") ──
_STREAM_ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")
_STREAM_TAIL_ROWS = 3        # 面板最多展示尾部 3 行
_STREAM_LINE_MAX = 72        # 单行截断列数
_STREAM_SCAN_BYTES = 4096    # 每帧只重扫尾部 4KB (不随 1MB buffer 线性增长)
# spinner 刷帧行识别 (braille 转轮字符开头) — 2026-10-18 P0: spinner 8 帧/秒写 fd1,
# 全落静音 pipe 后会把真正有用的流水 (子代理输出/权限请求) 挤出 3 行窗口, 且让
# "尾行指纹" 每帧必变 → 帧缓存永远 miss (修完 len(buf) 键位后又撞上内容变化)。
# 过滤后尾行只反映真实流水, 指纹稳定, 帧缓存才能在 spinner 刷帧期命中。
_SPINNER_RE = re.compile(r"^[\u2800-\u28ff]")


def _filter_spinner_lines(data: bytes) -> bytes:
    """回放豁免 (2026-10-18 P2): 关层回放前过滤 spinner 刷帧行。

    执行期 spinner 8 帧/秒写 fd1 → 全落静音 pipe → 关层一次回放时刷帧垃圾
    (⠙ Thinking… 1.1s · esc to interrupt) 会糊满主屏。按行过滤: 与 _stream_tail
    同一 _SPINNER_RE 口径 — 剥 ANSI → \r 归并 (同行覆盖式只留最后一段) → 命中
    spinner 起始字符且无实质内容的行整行丢弃; 真实行**逐字节原样保留** (含 ANSI)。
    尾部残段 (无结尾 \\n, spinner 回 \r 中) 同规则判定丢弃, 防残像。
    纯函数; 任何异常原样返回入参 (红线: 过滤失败不吞真实流水)。
    """
    if not data:
        return data
    try:
        out: List[bytes] = []
        lines = data.split(b"\n")
        tail = lines[-1]
        for i, line in enumerate(lines[:-1]):
            seg = _STREAM_ANSI_RE.sub(b"", line).split(b"\r")[-1].rstrip()
            if seg and _SPINNER_RE.match(seg.decode("utf-8", "replace")):
                continue  # spinner 刷帧行整行豁免
            out.append(line)
            out.append(b"\n")
        if tail:
            seg = _STREAM_ANSI_RE.sub(b"", tail).split(b"\r")[-1].rstrip()
            if not (seg and _SPINNER_RE.match(seg.decode("utf-8", "replace"))):
                out.append(tail)
        return b"".join(out)
    except Exception:
        return data


def _stream_tail(raw: bytes, max_rows: int = _STREAM_TAIL_ROWS) -> List[str]:
    """agent 流水静音缓存 → 覆盖层"主屏流水"面板的最后 max_rows 行。

    字节级轻解析: 剥 ANSI (含 ?1049 转义) → `\\r` = 同行覆盖 (spinner 帧式,
    只留每段最后一段) → 取尾部 max_rows 个非空行, 单行截断 72 列。
    spinner 刷帧行 (braille 转轮开头) 过滤 — 不占面板窗口, 不扰"尾行指纹"。
    入参取 `bytes(buf)` GIL 保护下的原子快照 (catcher 线程并排, 无需加锁,
    最坏滞后一帧); 切片头部被截断的半个转义剥到首个换行防残字。
    """
    if not raw:
        return []
    tail = raw[-_STREAM_SCAN_BYTES:]
    if tail[:1] == b"\x1b" and not _STREAM_ANSI_RE.match(tail):
        # 4KB 窗口切片把头部切进半个转义 (孤立 ESC, 不成完整 CSI) — 剥到首个换行
        # 防残字进面板; 头部是完整转义则原样保留 (后面 sub 会剥掉)
        nl = tail.find(b"\n", 0, 32)
        if nl != -1:
            tail = tail[nl + 1:]
    text = _STREAM_ANSI_RE.sub(b"", tail).decode("utf-8", "replace")
    rows: List[str] = []
    for part in text.split("\n"):
        seg = part.split("\r")[-1].rstrip()
        if seg and not _SPINNER_RE.match(seg):   # spinner 刷帧行不进面板/不扰指纹
            rows.append(seg[:_STREAM_LINE_MAX])
    return rows[-max_rows:]


def _reader_loop(guard, stop_event, on_key, select_mod=None, read=None) -> None:
    """按键侦听线程体 (daemon; select/read 可注入供测试无终端驱动)。

    on_key(keyname) 必须线程安全 (guard 侧桥接 call_soon_threadsafe)。本线程**只转发键名,
    永不读 bus** (events.py 非线程安全红线)。EOF/OSError/RuntimeError (loop 关闭) 静默返回。
    """
    select_mod = select_mod if select_mod is not None else select
    read = read if read is not None else os.read
    fd = 0
    decoder = KeyDecoder()
    while not stop_event.is_set():
        try:
            r, _, _ = select_mod.select([fd], [], [], POLL_S)
        except Exception:
            _dbg("reader exit: select 异常\n" + traceback.format_exc(limit=2))
            return
        if stop_event.is_set() or not r:
            continue
        try:
            data = read(fd, 64)
        except (OSError, RuntimeError):
            _dbg("reader exit: read OSError/RuntimeError\n"
                 + traceback.format_exc(limit=2))
            return
        if not data:  # EOF (stdin 关闭)
            _dbg("reader exit: fd0 EOF")
            return
        for b in data:
            key = decoder.feed(b)
            if key:
                on_key(key)
        if decoder.pending_esc():
            # 引导字节可能跨 read 到达 (SSH/tmux 慢速 PTY) — 60ms 消解窗口
            try:
                r2, _, _ = select_mod.select([fd], [], [], ESC_DISAMBIGUATE_S)
            except Exception:
                r2 = []
            if r2:
                try:
                    for b in read(fd, 16):
                        key = decoder.feed(b)
                        if key:
                            on_key(key)
                except (OSError, RuntimeError):
                    pass
            key = decoder.timeout()
            if key:
                on_key(key)


class _NoopGuard:
    """门控未命中 no-op — 完整 async CM 协议但零动作, 主流程零感知。"""

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FleetLiveGuard:
    """执行期覆盖层 — 进: cbreak(ISIG 保留) + 键读线程 + bus 订阅重绘;
    开层后 fd1 静音到 pipe (spinner/Rich 流水不毁覆盖层), 关层还原 + 回放 (零丢失);
    出: 停线程 → 退订 → TCIFLUSH → 还原 alt-screen → 还原 termios (逐步吞异常, 幂等)。"""

    def __init__(self) -> None:
        # 状态机字段 (_dispatch_key 直接读写, 仅事件循环线程触碰)
        self.open = False
        self.area = "main"
        self.view = "main"      # 设计稿§2 视图: main / split / detail (覆盖层布局态)
        self.cursor = 0
        self.expanded = ""
        self.expand_all = False
        # 2026-10-29: 渲染模式 — chat=对话时间线 (产品默认) / cards=旧仪表盘, v 键切。
        self.mode = "chat"
        self.bus = None
        # 2026-10-18 P1 内容滚动: scroll = 距最新行的偏移 (0=贴底看最新)。
        # PgUp/Ctrl+U/滚轮上 增, PgDn/Ctrl+D/滚轮下 减; 视图态变更在 _dispatch_key 重置。
        self.scroll = 0
        # 2026-10-18 P1 鼠标支持: 命中表 (frame_row → 可点击候选) 由 _redraw 同步建,
        # _mouse_click 消费; 关层清空。
        self._last_hits: List[tuple] = []
        self._split_left_w: Optional[int] = None
        # 运行期句柄
        self._active = False
        self._in_alt = False
        self._loop = None
        self._reader: Optional[threading.Thread] = None
        self._stop_event: Optional[threading.Event] = None
        self._saved_termios = None
        self._atexit_registered = False
        # 静音面 (开层后 agent 输出 fd1+fd2→pipe 缓存, 关层回放 — 见 _enter_silence)
        self._silence_fd: Optional[int] = None      # 保留的真终端 fd1 (覆盖层帧写这里)
        self._silence_fd2: Optional[int] = None     # 保留的真终端 fd2 (fd 级静音 8122症状#1: logging 默认写 fd2)
        self._silence_pipe_rd: Optional[int] = None
        self._silence_catcher: Optional[threading.Thread] = None
        self._silence_stop: Optional[threading.Event] = None
        self._silence_buf = bytearray()            # 开层期间的 agent 输出 (关层回放)
        # 2026-10-17 帧缓存 (修"运行中卡壳"): _redraw 在无新 bus 事件且 _silence_buf
        # 未增长时跳过重算, 避免 _pane_tick 0.5s 空转时重复 drain_recent/_tool_lines/
        # _fit_segs 逐字符 CJK 宽度计算。键 = (area, view, cursor, expanded, expand_all,
        # buf_len, key_version), 状态任一变化 → 键变 → 重算。key_version 在切区/展开/选卡
        # 等用户操作时 +1 强制失效 (bus 事件本身走 buf_len 不变但视图态已变)。
        self._frame_cache_key: Optional[tuple] = None
        self._key_version: int = 0
        # 幂等锁 (修"点鼠标/resize 撕屏"): _enter_alt/_exit_alt 期间置位, 重入跳过
        self._alt_lock: Optional[threading.Event] = None
        # SIGWINCH (2026-10-18 P0): 终端缩放立即失效帧缓存重绘, 不再等 0.5s tick
        self._winch_installed = False

    # ── async CM ──────────────────────────────────────────────────────

    async def __aenter__(self):
        global _ACTIVE_GUARD
        if self._active or _ACTIVE_GUARD is not None:
            _dbg("aenter passive: 最外层 guard 已激活 (重入, 零动作)")
            return self
        import termios
        import tty
        self._loop = asyncio.get_running_loop()
        try:
            self._saved_termios = termios.tcgetattr(0)
        except Exception as e:
            _dbg(f"aenter early-return: tcgetattr 失败 {type(e).__name__}: {e}")
            return self
        try:
            tty.setcbreak(0)  # cbreak 保留 ISIG → Ctrl+C 打断语义不变
        except Exception:
            _dbg("aenter early-return: setcbreak 失败, 已还原 termios")
            self._restore_termios()
            return self
        try:
            from core.multi_agent_v2.agents.subagent.events import get_event_bus
            self.bus = get_event_bus()
            self.bus.subscribe(self._on_bus_event)
            self._stop_event = threading.Event()
            self._reader = threading.Thread(
                target=_reader_loop, args=(self, self._stop_event, self._on_key_threadsafe),
                name="fleet-live-keys", daemon=True)
            self._reader.start()
        except Exception as e:
            # 订阅/起线程失败 (资源耗尽等) — __aenter__ 失败则 __aexit__ 不会调,
            # 必须在此退订 + 还原 termios, 防 cbreak 泄漏
            _dbg(f"aenter early-return: 订阅/线程失败 {type(e).__name__}: {e}")
            if self.bus is not None:
                try:
                    self.bus.unsubscribe(self._on_bus_event)
                except Exception:
                    pass
            self._reader = None
            self._restore_termios()
            return self
        self._active = True
        _ACTIVE_GUARD = self
        self._install_winch()
        if not self._atexit_registered:
            atexit.register(self._finalize)
            self._atexit_registered = True
        global _NOTICE_DONE
        if not _NOTICE_DONE:
            _NOTICE_DONE = True
            print(_NOTICE, flush=True)
        _dbg(f"activate ok: cbreak+reader({self._reader.is_alive()})+sub, "
             f"bus={type(self.bus).__name__}")
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._finalize()
        return False

    # ── SIGWINCH (终端缩放即时重绘) ──────────────────────────────────

    def _install_winch(self) -> None:
        if self._winch_installed or self._loop is None:
            return
        try:
            import signal
            self._loop.add_signal_handler(signal.SIGWINCH, self._on_resize)
            self._winch_installed = True
            _dbg("winch installed")
        except Exception as e:  # 非 posix 主线程外 / Windows / 非 async 上下文
            _dbg(f"winch install failed ({type(e).__name__}: {e}) — 缩放等 0.5s tick")

    def _uninstall_winch(self) -> None:
        if not self._winch_installed:
            return
        self._winch_installed = False
        try:
            import signal
            if self._loop is not None and not self._loop.is_closed():
                self._loop.remove_signal_handler(signal.SIGWINCH)
        except Exception:
            pass

    def _on_resize(self) -> None:
        self._key_version += 1
        if self.open:
            self._redraw()

    # ── 线程桥接 (读者线程 → 事件循环) ────────────────────────────────

    def _on_key_threadsafe(self, key: str) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._on_key, key)
        except RuntimeError:
            pass  # loop 已关闭 (收尾竞争) — 键丢弃

    def _on_key(self, key: str) -> None:
        was_open = self.open
        _dispatch_key(self, key)
        # 2026-10-17: 任何键都令帧缓存失效 (切区/选卡/展开 等视图态变化)
        self._key_version += 1
        if self.open:
            if not was_open:
                self._enter_alt()
            self._redraw()
        elif was_open:
            self._exit_alt()
        _dbg(f"key={key!r} open {was_open}->{self.open} area={self.area}")

    # ── 事件驱动重绘 (bus 发布回调, 事件循环线程) ─────────────────────

    def _on_bus_event(self, event) -> None:
        if self.open:
            # 2026-10-17: 新 bus 事件 → 帧缓存失效 (内容变了, 需重算)
            self._key_version += 1
            self._redraw()

    def _redraw(self) -> None:
        try:
            # 设计稿§2 三视图: detail=选中子代理全屏日志, split=主|子并排, main=主对话全屏。
            # 2026-10-17 修复: area 由 view 派生 (split/detail→sub, main→main), 但
            # **area=orch 时全屏渲染 render_orch** (DAG 拓扑/依赖/终态计数), 不参与 split
            # 布局 — 此前 _dispatch_key 按 3 时把 view 拉回 split, 导致 _redraw 只画
            # 主+子两栏、编排 DAG 永不展示 (用户主诉"看不到 GS 编排")。
            view = getattr(self, "view", "main")
            sids = _card_sids(self)
            # 2026-10-18 P0 帧缓存键改"尾行指纹": 旧键含 len(_silence_buf), 而 spinner
            # 8 帧/秒写 fd1 → 全落静音 pipe → buf 每帧必涨 → 缓存永远 miss (修了个寂寞)。
            # 改键 = 尾行指纹 (spinner 刷帧行已被 _stream_tail 过滤, 稳定): 流水无新线
            # 不重算, 流水确实长出新行才失效。
            tail_rows = _stream_tail(bytes(getattr(self, "_silence_buf", b"") or b"")) \
                if getattr(self, "_silence_buf", None) else []
            scroll = max(0, int(getattr(self, "scroll", 0) or 0))
            mode = str(getattr(self, "mode", "chat") or "chat")
            cache_key = (self.area, view, self.cursor, self.expanded,
                         self.expand_all, tuple(tail_rows), scroll,
                         self._key_version, mode)
            if cache_key == self._frame_cache_key:
                _dbg("redraw cache hit: skip recompute")
                return
            self._frame_cache_key = cache_key
            if mode == "chat":
                # 2026-10-29: 对话视图接管三区 (用户拍板"整个面板统一成对话") —
                # 分段对话时间线取代卡片/DAG 仪表盘; v 键回退到下面的卡片分支。
                content = fleet_view.render_conversation(
                    self.bus, area=self.area, cursor=self.cursor)
                self._split_left_w = None
            elif self.area == "orch":
                # 编排协作区全屏 — DAG 按 batch 分组, 节点状态/依赖/当前动作 (render_orch 已实现)
                content = fleet_view.render_orch(self.bus, log_limit=12)
                self._split_left_w = None
            elif view == "detail" and sids:
                sid = sids[min(self.cursor, len(sids) - 1)]
                content = fleet_view.render_sub_detail(
                    self.bus, sid,
                    expanded=_sid_tool_keys(self, sid) if self.expand_all else None,
                    expand_all=self.expand_all)
                self._split_left_w = None
            elif view == "split" and sids:
                _w = _term_cols()
                content = fleet_view.split_view(
                    self.bus, width=_w, cursor=self.cursor,
                    expanded_sid=self.expanded,
                    expanded_keys=_all_tool_keys(self) if self.expand_all else None,
                    expand_all=self.expand_all)
                # 左栏宽 (鼠标点 split 头行左右标题用; 与 split_view 同公式)
                _w = max(40, int(_w))
                self._split_left_w = max(8, int((_w - 3) * 0.62))
            else:
                content = fleet_view.render(
                    self.area, self.bus, cursor=self.cursor,
                    expanded_sid=self.expanded, expand_all=self.expand_all,
                    main_expanded=_all_tool_keys(self) if self.expand_all else None)
                self._split_left_w = None
            total = len(fleet_view.sub_cards(self.bus))
            # 2026-10-18 P2 视图 pill: hint 行首挂当前视图 ([分屏]/[子代理详情]/…)
            hint_text = fleet_view.hint(self.area, total, self.cursor, view=view,
                                        mode=mode)
            fixed: List[List[Tuple[str, str]]] = [[("", hint_text)]]
            # M3 状态栏 — 覆盖层底部, 数字全部来自 bus.stats() 事件累加 (纯快照读):
            # 主区一行 (主代理段); 子/编排区两行 (主代理段 + 全体子代理段)
            fixed.append([("class:fleet_dim",
                           _sub_events.status_line(self.bus, _sub_events.MAIN_AGENT_SID))])
            if self.area in ("sub", "orch"):
                fixed.append([("class:fleet_dim", fleet_view.sub_status_line(self.bus))])
            if self._silence_fd is not None and tail_rows:
                fixed.append([("class:fleet_dim",
                               f"── 主屏流水 (静音期捕获, 关层自动补回 · 尾 {len(tail_rows)} 行) ──")])
                fixed.extend([("class:fleet_dim", l)] for l in tail_rows)
            # 2026-10-18 P1 尾部窗口滚动: 视口默认贴底看最新行 (旧 lines[:max_rows] 截
            # 下标 0 起算 = 长内容最新行永远看不见), PgUp/Ctrl+U/滚轮上翻历史。
            free = max(2, _frame_budget() - len(fixed))
            s_max = max(0, len(content) - free)
            scroll = min(scroll, s_max)
            self.scroll = scroll
            start = max(0, len(content) - free - scroll)
            end = len(content) - scroll
            visible = content[start:end]
            if scroll > 0:
                fixed[0] = [("", f"▲ 上翻 {scroll} 行 · PgDn/C-d 回底 — {hint_text}")]
            # 模块级纯函数 (测试以 SimpleNamespace 构造 guard, 类绑定方法不可达)
            self._last_hits = _content_hits(self.bus, visible)
            frame_rows = visible + fixed
            frame = lines_to_ansi(frame_rows, max_rows=_frame_budget())
            # \x1b[H 回首页原位重绘; 尾 \x1b[0m\x1b[J 清光标以下残留 (帧变短: 收起展开/切区)
            self._write_term("\x1b[H" + frame + "\x1b[0m\x1b[J")
        except Exception:
            # 旁路红线: 重绘失败绝不影响主流程 — 但落探针, 帧丢失点可见
            _dbg("redraw failed:\n" + traceback.format_exc(limit=2))

    def _write_term(self, s: str) -> None:
        """覆盖层帧/控制字节 → 真终端。

        静音期 fd1 已被 dup2 到静音 pipe (agent 输出全落 pipe, 不撕画面),
        帧必须经保留的终端 fd `_silence_fd` 写 — 否则帧被吞进回放 buffer 画面全空。
        """
        b = s.encode("utf-8", "replace")
        try:
            if self._silence_fd is not None:
                off = 0
                while off < len(b):
                    off += os.write(self._silence_fd, b[off:off + 65536])
            else:
                sys.stdout.write(s)
                sys.stdout.flush()
        except Exception:
            _dbg(f"write_term failed ({len(b)}B, silence_fd={self._silence_fd}):\n"
                 + traceback.format_exc(limit=2))

    def _enter_alt(self) -> None:
        # 2026-10-17 幂等锁: 鼠标点终端/resize 在 enter 途中重入 _enter_alt 时
        # 二次写 ?1049h + 二次 dup2 fd1 → 画面撕成半张 (用户"点左键就出问题")。
        # 已置 _in_alt → 直接返回, 不重复切屏/静音。
        if self._in_alt:
            _dbg("enter_alt: already in alt, skip (idempotent)")
            return
        self._in_alt = True
        try:
            # ① 先切 alt-screen (此刻 fd1 还是终端, 转义序列到屏) + 开鼠标追踪
            # (SGR 按钮 1000h + 编码 1006h — 只在覆盖层内启用, 关层即还原)
            sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h")
            sys.stdout.flush()
        except Exception:
            _dbg("enter_alt: ?1049h 写出失败 (fd1 已非终端?):\n"
                 + traceback.format_exc(limit=2))
        # ② 再 fd 级静音 — 此后 spinner/流水写的全落 pipe, 画面由 _write_term 独占
        self._enter_silence()
        # ③ 主屏流水面板自驱刷新: bus 空闲期 (子代理挂起) 也保持帧跟随流水尾部
        self._schedule_pane_refresh()

    def _schedule_pane_refresh(self) -> None:
        """开层期间每 0.5s 自排程一次重绘 (面板尾部在 bus 无事件时也保持跟随)。

        链在关层时自然终止 (_pane_tick 见 open=False 不再续排); 重开层由
        _enter_alt 重新起链 — 旧链已死, 不会双链。loop 关闭/异常全部吞掉。
        """
        if not self.open:
            _dbg("pane refresh skip: 层已关")
            return
        if self._loop is None or self._loop.is_closed():
            _dbg("pane refresh skip: loop 不可用")
            return
        try:
            self._loop.call_later(0.5, self._pane_tick)
        except RuntimeError:
            _dbg("pane refresh: call_later 被拒 (RuntimeError)")

    def _pane_tick(self) -> None:
        if not self.open:
            _dbg("pane_tick 终: 层已关, 链终止")
            return  # 关层 — 本定时器链到此终止
        self._redraw()
        _dbg(f"pane_tick ok: buf={len(self._silence_buf)}B silence_fd={self._silence_fd}")
        self._schedule_pane_refresh()

    def _exit_alt(self) -> None:
        if not self._in_alt:
            return
        self._in_alt = False   # 先清态: 重入 _exit_alt 不再二次还原 fd1/写 ?1049l (幂等)
        self._frame_cache_key = None  # 关层时清帧缓存, 下次开层重新起算
        self._last_hits = []   # 鼠标命中表同失效 (层外点击不误消费层内行号)
        self._uninstall_winch()
        replayed = self._exit_silence()
        replayed = _filter_spinner_lines(replayed)  # 2026-10-18 P2 回放豁免 spinner
        try:
            # fd1 已还原终端: 先关鼠标追踪 (?1000l/?1006l — 层内才启用, 层外恢复
            # 正常文本选中), 再 ?1049l 切回主屏缓冲区, 回放缓存的 agent 输出
            # (主屏画面 = 覆盖层从没开过的效果 — 零丢失)
            sys.stdout.write("\x1b[?1000l\x1b[?1006l\x1b[?1049l\x1b[?25h")
            sys.stdout.flush()
            if replayed:
                off = 0
                while off < len(replayed):
                    off += os.write(1, replayed[off:off + 65536])
        except Exception:
            _dbg("exit_alt: 转义/回放写出失败")

    # ── fd 级静音 + 回放 (开层期间 agent 输出不进终端, 关层一次性回放, 零丢失) ──

    def _enter_silence(self) -> None:
        """fd1+fd2 → pipe (静音): 所有 fd 1/2 写出方 (spinner 缓存的 sys.stdout 引用 /
        直接 print / 子进程继承 / logging StreamHandler 默认写 fd2) 全落 pipe,
        catcher 线程持续排空进 _silence_buf (1MB 上限, 超限丢最旧)。
        失败全回滚降级旧行为 (帧可能被撕但可用), 不碰主流程。
        """
        if self._silence_fd is not None:
            return
        rd = wr = saved = saved2 = None
        try:
            rd, wr = os.pipe()
            saved = os.dup(1)
            saved2 = os.dup(2)
            os.dup2(wr, 1)   # fd1 → pipe 写端; sys.stdout / spinner 缓存引用同步静音
            os.dup2(wr, 2)   # fd2 → 同一 pipe; logging StreamHandler / traceback 同步静音
        except Exception as e:
            _dbg(f"silence redirect failed: {type(e).__name__}: {e}")
            # 回滚: 若 fd1 已被 dup2 转走, 先还原再关 handle
            if saved is not None:
                try:
                    os.dup2(saved, 1)
                except OSError:
                    pass
            if saved2 is not None:
                try:
                    os.dup2(saved2, 2)
                except OSError:
                    pass
            for h in (rd, wr, saved, saved2):
                if h is not None:
                    try:
                        os.close(h)
                    except OSError:
                        pass
            return
        os.close(wr)  # 已经 dup2 转给 fd1+fd2
        self._silence_pipe_rd = rd
        self._silence_fd = saved
        self._silence_fd2 = saved2
        self._silence_buf = bytearray()
        self._silence_stop = threading.Event()
        try:
            self._silence_catcher = threading.Thread(
                target=self._silence_catch, name="fleet-live-silence", daemon=True)
            self._silence_catcher.start()
        except Exception as e:
            _dbg(f"silence catcher start failed: {e} — 降级不静音")
            try:
                os.dup2(saved, 1)
            except OSError:
                pass
            try:
                os.dup2(saved2, 2)
            except OSError:
                pass
            for h in (rd, saved, saved2):
                try:
                    os.close(h)
                except OSError:
                    pass
            self._silence_pipe_rd = None
            self._silence_fd = None
            self._silence_fd2 = None
            self._silence_catcher = None
            return
        _dbg(f"silence on: terminal_fd1={saved} terminal_fd2={saved2}")

    def _silence_catch(self) -> None:
        """catcher: select 排空静音 pipe → _silence_buf, 直到 stop (永不卡死 64KB pipe)。"""
        cap = 1 << 20  # 1MB
        rd = self._silence_pipe_rd
        stop = self._silence_stop
        buf = self._silence_buf
        while not stop.is_set():
            try:
                r, _, _ = select.select([rd], [], [], 0.2)
            except Exception:
                break
            if not r:
                continue
            try:
                chunk = os.read(rd, 65536)
            except OSError:
                break
            if not chunk:
                break  # pipe 写端全关
            buf.extend(chunk)
            if len(buf) > cap:
                del buf[:len(buf) - cap]
        _dbg(f"silence catcher exit: buf={len(buf)}B")

    def _exit_silence(self) -> bytes:
        """还原 fd1+fd2 + 停 catcher; 返回缓存的 agent 输出 (调用方在退出 alt-screen 后
        写回终端)。幂等。"""
        saved = self._silence_fd
        self._silence_fd = None
        saved2 = self._silence_fd2
        self._silence_fd2 = None
        if saved is None and self._silence_pipe_rd is None:
            return b""
        if saved is not None:
            try:
                os.dup2(saved, 1)  # fd1 → 回终端 (sys.stdout / spinner 引用同步恢复)
            except OSError as e:
                _dbg(f"silence restore dup2(1) failed: {e}")
            try:
                os.close(saved)
            except OSError:
                pass
        if saved2 is not None:
            try:
                os.dup2(saved2, 2)  # fd2 → 回终端 (logging / traceback 同步恢复)
            except OSError as e:
                _dbg(f"silence restore dup2(2) failed: {e}")
            try:
                os.close(saved2)
            except OSError:
                pass
        catcher, stop = self._silence_catcher, self._silence_stop
        self._silence_catcher = None
        if stop is not None:
            stop.set()
        if catcher is not None and catcher.is_alive():
            catcher.join(1.0)
        # catcher 可能提前退出 — 把 pipe 残留排完
        rd = self._silence_pipe_rd
        self._silence_pipe_rd = None
        if rd is not None:
            try:
                while True:
                    r, _, _ = select.select([rd], [], [], 0)
                    if not r:
                        break
                    d = os.read(rd, 65536)
                    if not d:
                        break
                    self._silence_buf.extend(d)
            except OSError:
                pass
            try:
                os.close(rd)
            except OSError:
                pass
        replayed = bytes(self._silence_buf)
        self._silence_buf = bytearray()
        _dbg(f"silence off: replay {len(replayed)}B")
        return replayed

    # ── 收尾 (幂等; atexit 兜底, SIGTERM/异常路径也还原) ──────────────

    def _finalize(self) -> None:
        if not self._active:
            return
        self._active = False
        # atexit 兜底: 即使 _in_alt 为 False (异常路径), 也要还原 fd1/fd2 防黑屏
        if self._silence_fd is not None:
            self._exit_silence()
        global _ACTIVE_GUARD
        if _ACTIVE_GUARD is self:
            _ACTIVE_GUARD = None
        try:
            if self._stop_event is not None:
                self._stop_event.set()
        except Exception:
            pass
        if self._reader is not None and self._reader.is_alive():
            self._reader.join(1.0)
        self._reader = None
        if self.bus is not None:
            try:
                self.bus.unsubscribe(self._on_bus_event)
            except Exception:
                pass
        try:
            from cli.curses_ui import flush_stdin
            flush_stdin()  # TCIFLUSH 排空杂字节, 下游 PT 输入行干净
        except Exception:
            pass
        self._exit_alt()
        self._restore_termios()
        _dbg("finalize done: termios 还原")

    def _restore_termios(self) -> None:
        if self._saved_termios is None:
            return
        saved, self._saved_termios = self._saved_termios, None
        try:
            import termios
            termios.tcsetattr(0, termios.TCSADOWN, saved)
        except Exception:
            pass


def fleet_live_guard():
    """工厂 → async CM。门控: posix + XIAOLEI_FLEET_LIVE!=0 + stdin/stdout TTY +
    bus/termios 可导入 — 任一失败 no-op (零副作用零异常, 管道/CI/批处理自动失效)。
    XIAOLEI_FLEET_LIVE_DEBUG=1 时每次门控判定 (过/不过 + 原因) 落调试日志。"""
    if os.name != "posix":
        _dbg("gate no-op: 非 posix")
        return _NoopGuard()
    if os.environ.get("XIAOLEI_FLEET_LIVE") == "0":
        _dbg("gate no-op: XIAOLEI_FLEET_LIVE=0")
        return _NoopGuard()
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            _dbg(f"gate no-op: 非 TTY (stdin={sys.stdin.isatty()} stdout={sys.stdout.isatty()})")
            return _NoopGuard()
        import termios  # noqa: F401
        from core.multi_agent_v2.agents.subagent.events import get_event_bus
        get_event_bus()
    except Exception as e:
        _dbg(f"gate no-op: import/bus 失败 {type(e).__name__}: {e}")
        return _NoopGuard()
    _dbg("gate ok: 返回 FleetLiveGuard")
    return FleetLiveGuard()
