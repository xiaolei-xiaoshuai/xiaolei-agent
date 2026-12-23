#!/usr/bin/env python3
"""computer-mcp — 小雷版 Agent 的本地桌面控制 MCP server（对标 OMB cua-driver）。

stdio 上的 JSON-RPC 2.0，逐行收发（与 core/multi_agent_v2/tools/mcp_client.py 同口径）。
用 pyautogui + Quartz 暴露桌面操作工具：点击/打字/按键/滚动/拖拽/窗口列表/截图等。

安全（照 OMB）：
  - 人机互斥在主进程 tool_executor 的权限层做（human_lock 锁定时 computer_* 被拒），
    本 server 不自行裁决，只执行；截图帧去重由主进程推帧侧负责。
  - 不读环境变量里的凭据、不写日志到 stdout（stdout 是协议通道，日志走 stderr）。

平台：macOS（pyautogui + Quartz）。2026-11-26 落地。
"""
from __future__ import annotations

import base64
import io
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
log = logging.getLogger("computer-mcp")

import pyautogui
pyautogui.FAILSAFE = True          # 鼠标甩到角落中止（防失控）
pyautogui.PAUSE = 0.08

PROTOCOL_VERSION = "2024-11-05"


# ── 工具定义（MCP inputSchema） ──────────────────────────────────────────────
def _schema(props: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    s: Dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        s["required"] = required
    return s


# 坐标是 Quartz 全局坐标：主屏原点(0,0)，副屏/虚拟屏可为负（如 x=-1280）。
# 不再限制 minimum=0 —— 否则副屏点不到。
NUM_X = {"type": "integer", "description": "横坐标（Quartz 全局点，副屏可为负）"}
NUM_Y = {"type": "integer", "description": "纵坐标（Quartz 全局点）"}

TOOLS: List[Dict[str, Any]] = [
    {"name": "computer_get_screen_size",
     "description": "获取主屏逻辑分辨率（宽高）。注意：坐标是 Quartz 全局坐标，可跨屏；副屏/虚拟屏通常在负坐标区（如 x=-2560..0），用 computer_list_displays 查全部屏。",
     "inputSchema": _schema({})},
    {"name": "computer_screenshot",
     "description": "截取整个屏幕，返回 PNG 图片（会实时推送到网页「实时画面」）。",
     "inputSchema": _schema({})},
    {"name": "computer_click",
     "description": "在指定坐标点击鼠标。button 可为 left/right/middle，clicks=2 为双击。",
     "inputSchema": _schema({"x": NUM_X, "y": NUM_Y,
         "button": {"type": "string", "enum": ["left", "right", "middle"], "description": "默认 left"},
         "clicks": {"type": "integer", "minimum": 1, "maximum": 3, "description": "点击次数，默认 1"}}, ["x", "y"])},
    {"name": "computer_double_click",
     "description": "在指定坐标双击。",
     "inputSchema": _schema({"x": NUM_X, "y": NUM_Y}, ["x", "y"])},
    {"name": "computer_right_click",
     "description": "在指定坐标右键。",
     "inputSchema": _schema({"x": NUM_X, "y": NUM_Y}, ["x", "y"])},
    {"name": "computer_move_cursor",
     "description": "移动鼠标到指定坐标（不点击）。",
     "inputSchema": _schema({"x": NUM_X, "y": NUM_Y}, ["x", "y"])},
    {"name": "computer_drag",
     "description": "从起点拖拽到终点。",
     "inputSchema": _schema({"from_x": NUM_X, "from_y": NUM_Y, "to_x": NUM_X, "to_y": NUM_Y,
         "duration": {"type": "number", "minimum": 0, "maximum": 30, "description": "拖拽秒数，默认 0.5"}},
         ["from_x", "from_y", "to_x", "to_y"])},
    {"name": "computer_scroll",
     "description": "在指定坐标滚动。amount 正数向上、负数向下，单位是「格」。",
     "inputSchema": _schema({"x": NUM_X, "y": NUM_Y,
         "amount": {"type": "integer", "minimum": -100, "maximum": 100}}, ["x", "y", "amount"])},
    {"name": "computer_type_text",
     "description": "逐字键入文本（当前焦点处）。跨屏操作副屏/虚拟屏前须先 computer_launch_app 激活目标应用——Quartz 点击能把鼠标移到副屏，但 macOS 不会自动把键盘焦点给它。",
     "inputSchema": _schema({"text": {"type": "string", "maxLength": 100000},
         "interval": {"type": "number", "minimum": 0, "maximum": 1, "description": "每字间隔秒，默认 0"}}, ["text"])},
    {"name": "computer_press_key",
     "description": "按单个键，如 enter / escape / tab / a / up。",
     "inputSchema": _schema({"key": {"type": "string", "minLength": 1, "maxLength": 32}}, ["key"])},
    {"name": "computer_hotkey",
     "description": "按组合键，如 [\"command\",\"c\"]、[\"control\",\"shift\",\"t\"]。",
     "inputSchema": _schema({"keys": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5}}, ["keys"])},
    {"name": "computer_list_displays",
     "description": "列出所有显示器（主屏+副屏+BetterDisplay虚拟屏）的 id、分辨率、全局坐标范围、是否主屏。用全局坐标操作副屏前先调它确认坐标区间（副屏通常是负 x）。",
     "inputSchema": _schema({})},
    {"name": "computer_list_windows",
     "description": "列出当前屏幕上的窗口（标题 + 归属应用 + 位置大小）。",
     "inputSchema": _schema({})},
    {"name": "computer_list_apps",
     "description": "列出正在运行的应用名称。",
     "inputSchema": _schema({})},
    {"name": "computer_launch_app",
     "description": "打开/激活一个应用（按应用名，如 Safari、Finder、TextEdit）。会等待并验证屏幕上确实出现可见窗口，返回窗口数；0 窗口会明确报错——此时不要对它做 type_text/click。",
     "inputSchema": _schema({"name": {"type": "string", "minLength": 1, "maxLength": 200}}, ["name"])},
    # ── 静默窗口工具（2026-12-02）：选定窗口、不抢前台 ──────────────────────
    {"name": "computer_window_list",
     "description": "列出窗口及可访问性标记。accessible=true 的窗口可用 computer_a11y_* 静默语义操作；false 的只能截图+坐标操作且通常需前台。选窗口做静默操作前先调它。",
     "inputSchema": _schema({"app": {"type": "string", "description": "按应用名过滤（可选，如 Notes/Code）"}})},
    {"name": "computer_window_screenshot",
     "description": "静默截取指定窗口（window_id 来自 computer_window_list），不激活、不抢焦点、不动鼠标。可指定保存路径。",
     "inputSchema": _schema({"window_id": {"type": "string", "minLength": 1, "description": "窗口 ID，如 w-3383"},
         "save_path": {"type": "string", "description": "可选保存路径；不传则返回图片数据"}}, ["window_id"])},
    {"name": "computer_a11y_snapshot",
     "description": "对窗口取无障碍树（带 @ref）。静默语义路径，不抢焦点。app 不传则用网页端 Screen Watch 绑定的操作目标窗口。返回 session 与 refs；ref 仅在同 session 内有效，须随后用 computer_a11y_act 操作。窗口不暴露 a11y 时明确报错，此时改用 computer_window_screenshot + 坐标工具。",
     "inputSchema": _schema({"app": {"type": "string", "description": "应用名（如 Code/Notes）；不传则用操作目标窗口"},
         "session": {"type": "string", "description": "会话名，关联后续 act；默认 xlb"},
         "interactive_only": {"type": "boolean", "description": "只返回可交互元素，默认 true"}})},
    {"name": "computer_a11y_act",
     "description": "对 computer_a11y_snapshot 拿到的 ref 做静默语义操作（click/type/press），走 macOS AX API，不抢焦点。ref 必须是同 session 的 snapshot 返回的 qualified ref（@snapshot_id:eN）。",
     "inputSchema": _schema({"session": {"type": "string", "description": "与 snapshot 相同的 session"},
         "ref": {"type": "string", "minLength": 1, "description": "qualified ref，如 @s1rt9z966l1u7j:e10"},
         "action": {"type": "string", "enum": ["click", "type", "press"], "description": "操作类型"},
         "text": {"type": "string", "description": "type 的文本 / press 的键名（如 escape）"}}, ["session", "ref", "action"])},
]


# ── 工具实现 ─────────────────────────────────────────────────────────────────
def _text(s: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": s}]}


def _image(png_bytes: bytes) -> Dict[str, Any]:
    return {"content": [{"type": "image", "data": base64.b64encode(png_bytes).decode(), "mimeType": "image/png"}]}


def _screenshot() -> Dict[str, Any]:
    buf = io.BytesIO()
    pyautogui.screenshot().save(buf, format="PNG")
    return _image(buf.getvalue())


# ── Quartz 全局坐标事件（2026-12-02：支持副屏 / BetterDisplay 虚拟屏）──────
# pyautogui 的坐标锁在主屏坐标系：moveTo(-100,400) 实测无效（停在原处）。
# Quartz CGEventPost(kCGHIDEventTap) 用全局坐标，能真正跨到副屏 (-1280,650) ✅。
# 所以点击/拖拽/滚动/移动全部走 Quartz；打字/按键仍走 pyautogui（打给当前焦点窗口，这是对的）。
_BUTTON_LEFT = 0
_BUTTON_RIGHT = 1
_BUTTON_MIDDLE = 2


def _qmouse(x: int, y: int, kind: int, button: str = "left") -> None:
    """用 Quartz 全局坐标发一个鼠标事件。kind = kCGEventLeftMouseDown/Up 等；移动用 kCGEventMouseMoved。"""
    import Quartz
    b = {"left": _BUTTON_LEFT, "right": _BUTTON_RIGHT, "middle": _BUTTON_MIDDLE}.get(button, _BUTTON_LEFT)
    e = Quartz.CGEventCreateMouseEvent(None, kind, Quartz.CGPointMake(float(x), float(y)), b)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)


def _qclick(x: int, y: int, clicks: int = 1, button: str = "left") -> None:
    import Quartz, time
    down = {_BUTTON_LEFT: Quartz.kCGEventLeftMouseDown,
            _BUTTON_RIGHT: Quartz.kCGEventRightMouseDown,
            _BUTTON_MIDDLE: Quartz.kCGEventOtherMouseDown}[
                {"left": _BUTTON_LEFT, "right": _BUTTON_RIGHT, "middle": _BUTTON_MIDDLE}.get(button, _BUTTON_LEFT)]
    up = {_BUTTON_LEFT: Quartz.kCGEventLeftMouseUp,
          _BUTTON_RIGHT: Quartz.kCGEventRightMouseUp,
          _BUTTON_MIDDLE: Quartz.kCGEventOtherMouseUp}[
                {"left": _BUTTON_LEFT, "right": _BUTTON_RIGHT, "middle": _BUTTON_MIDDLE}.get(button, _BUTTON_LEFT)]
    # 先移到目标（Quartz 全局坐标，跨屏）
    _qmouse(x, y, Quartz.kCGEventMouseMoved, button)
    for _ in range(max(1, clicks)):
        _qmouse(x, y, down, button)
        time.sleep(0.04)
        _qmouse(x, y, up, button)
        time.sleep(0.04)


def _qdrag(x1: int, y1: int, x2: int, y2: int, duration: float = 0.5) -> None:
    import Quartz, time
    _qmouse(x1, y1, Quartz.kCGEventMouseMoved)
    _qmouse(x1, y1, Quartz.kCGEventLeftMouseDown)
    steps = max(2, int(duration * 20))
    for i in range(1, steps + 1):
        px = x1 + (x2 - x1) * i / steps
        py = y1 + (y2 - y1) * i / steps
        _qmouse(int(px), int(py), Quartz.kCGEventLeftMouseDragged)
        time.sleep(duration / steps)
    _qmouse(x2, y2, Quartz.kCGEventLeftMouseUp)


def _qscroll(x: int, y: int, amount: int) -> None:
    import Quartz
    _qmouse(x, y, Quartz.kCGEventMouseMoved)
    e = Quartz.CGEventCreateScrollWheelEvent(
        None, Quartz.kCGScrollEventUnitLine, 1, int(amount))
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, e)


def _list_windows() -> List[Dict[str, Any]]:
    try:
        import Quartz
        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID,
        ) or []
        out = []
        for w in wins:
            b = w.get("kCGWindowBounds") or {}
            out.append({
                "title": w.get("kCGWindowName") or "",
                "app": w.get("kCGWindowOwnerName") or "",
                "x": int(b.get("X", 0)), "y": int(b.get("Y", 0)),
                "width": int(b.get("Width", 0)), "height": int(b.get("Height", 0)),
                "layer": int(w.get("kCGWindowLayer", 0)),
            })
        return [w for w in out if w["width"] > 0 and w["height"] > 0]
    except Exception as e:
        return [{"error": str(e)}]


def _list_apps() -> List[str]:
    try:
        from AppKit import NSWorkspace
        return sorted({a.bundleIdentifier() or a.localizedName() for a in NSWorkspace.sharedWorkspace().runningApplications()})
    except Exception:
        out = subprocess.run(["osascript", "-e",
            'tell application "System Events" to get name of every process whose background only is false'],
            capture_output=True, text=True, timeout=10)
        return [s.strip() for s in out.stdout.split(",") if s.strip()]


def _app_window_count(app_name: str) -> int:
    """统计某应用在屏幕上真实可见的窗口数（2026-12-02）。

    open -a 只启动进程、不保证窗口出现（微信/TextEdit 实测都出现过
    「进程活着但 0 窗口」）。launch_app 必须验证窗口，否则 agent 会
    误报「已打开」并把后续 type_text 打到错误的焦点窗口上。
    用 CGWindow 的 OnScreenOnly 口径 —— 跟用户肉眼看到的一致。
    """
    try:
        wins = _list_windows()
        if wins and "error" in wins[0]:
            return -1  # 无法判定（Quartz 失败），调用方按"未知"处理
        name = (app_name or "").strip().lower()
        return sum(1 for w in wins if name in (w.get("app") or "").lower()
                   and w.get("layer", 0) == 0)  # layer 0 = 正常应用窗口
    except Exception:
        return -1


def _activate_app(app_name: str) -> bool:
    """把应用带到前台（open -a 通常已够；失败时用 AppleScript 兜底）。"""
    try:
        subprocess.run(["open", "-a", app_name], check=False, timeout=15)
        out = subprocess.run(
            ["osascript", "-e", f'tell application "{app_name}" to activate'],
            capture_output=True, text=True, timeout=10,
        )
        return out.returncode == 0
    except Exception:
        return False


# ── 静默窗口工具辅助（2026-12-02，走 agent-desktop CLI） ─────────────────────
_AGENT_DESKTOP = shutil.which("agent-desktop") or "agent-desktop"


def _ad(args: List[str], timeout: int = 20) -> Dict[str, Any]:
    """调 agent-desktop CLI，返回解析后的 JSON。失败返回 {"ok":False,...}。

    默认 strict headless：不加 --headed，不动物理指针、不抢前台焦点。
    """
    try:
        out = subprocess.run([_AGENT_DESKTOP, *args], capture_output=True, text=True, timeout=timeout)
        raw = (out.stdout or "").strip()
        if not raw:
            return {"ok": False, "error": (out.stderr or "agent-desktop 无输出").strip()[:300]}
        return json.loads(raw)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"agent-desktop 超时 {timeout}s: {' '.join(args[:4])}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _target_window() -> Dict[str, Any]:
    """读跨进程共享的操作目标窗口（后端 REST 写入 ~/.xiaolei/target_window.json）。

    computer-mcp 是独立 stdio 进程，不共享后端内存，故走文件。
    路径规则与 core/paths.py::state_dir() 一致（XIAOLEI_STATE_DIR 可覆盖）。
    """
    empty = {"window_id": "", "app": "", "title": "", "source": "", "set_at": None}
    try:
        base = os.environ.get("XIAOLEI_STATE_DIR") or os.path.expanduser("~/.xiaolei")
        p = Path(base) / "target_window.json"
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return {**empty, **{k: data[k] for k in empty if isinstance(data, dict) and k in data}}
    except Exception:
        return empty


def _ad_windows(app: Optional[str] = None) -> List[Dict[str, Any]]:
    # 注意：agent-desktop 1.2.0 的 --app 过滤实测对中文名/英文名都返回空
    # （全局 list-windows 却有数据）。所以改为拉全量后在本地按 app_name 过滤。
    r = _ad(["list-windows"])
    wins = r.get("data", []) if r.get("ok") else []
    if not app:
        return wins
    a = (app or "").strip().lower()
    # 常见中英文别名：本机中文系统下 app_name 是中文，但 agent 可能给英文名
    aliases = {
        "notes": ("notes", "备忘录"), "activity monitor": ("activity monitor", "活动监视器"),
        "textedit": ("textedit", "文本编辑"), "finder": ("finder", "访达"),
        "code": ("code",), "safari": ("safari",), "chrome": ("chrome", "google chrome"),
        "wechat": ("wechat", "微信"),
    }
    names = aliases.get(a, (a,))
    return [w for w in wins
            if any(n in (w.get("app_name") or "").lower() for n in names)]


def call_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    try:
        if name == "computer_get_screen_size":
            size = pyautogui.size()
            return _text(f"主屏尺寸: {size.width} x {size.height}（逻辑像素）。"
                         f"坐标是 Quartz 全局坐标，可跨屏；用 computer_list_displays 查全部屏。")
        if name == "computer_list_displays":
            try:
                import AppKit
                screens = AppKit.NSScreen.screens()
                main = AppKit.NSScreen.mainScreen()
                rows = []
                for s in screens:
                    f = s.frame()
                    d = s.deviceDescription()
                    rows.append({
                        "id": int(d.get("NSScreenNumber", -1)),
                        "width": int(f.size.width), "height": int(f.size.height),
                        "origin_x": int(f.origin.x), "origin_y": int(f.origin.y),
                        "x_range": [int(f.origin.x), int(f.origin.x + f.size.width)],
                        "y_range": [int(f.origin.y), int(f.origin.y + f.size.height)],
                        "main": bool(s == main),
                    })
                return _text(json.dumps(rows, ensure_ascii=False, indent=2))
            except Exception as e:
                return _text(f"列出显示器失败: {e}")
        if name == "computer_screenshot":
            return _screenshot()
        if name == "computer_click":
            _qclick(args["x"], args["y"], clicks=int(args.get("clicks", 1)), button=args.get("button", "left"))
            return _text(f"已点击 ({args['x']}, {args['y']})（Quartz 全局坐标，支持副屏）")
        if name == "computer_double_click":
            _qclick(args["x"], args["y"], clicks=2, button="left")
            return _text(f"已双击 ({args['x']}, {args['y']})")
        if name == "computer_right_click":
            _qclick(args["x"], args["y"], clicks=1, button="right")
            return _text(f"已右键 ({args['x']}, {args['y']})")
        if name == "computer_move_cursor":
            import Quartz as _Q
            _qmouse(args["x"], args["y"], _Q.kCGEventMouseMoved)
            return _text(f"鼠标已移动到 ({args['x']}, {args['y']})（Quartz 全局坐标）")
        if name == "computer_drag":
            _qdrag(args["from_x"], args["from_y"], args["to_x"], args["to_y"],
                   duration=float(args.get("duration", 0.5)))
            return _text(f"已从 ({args['from_x']},{args['from_y']}) 拖到 ({args['to_x']},{args['to_y']})")
        if name == "computer_scroll":
            _qscroll(args["x"], args["y"], int(args["amount"]))
            return _text(f"已滚动 {args['amount']} 格")
        if name == "computer_type_text":
            # 默认 0.02s 间隔：interval=0 实测会丢字符/乱序（"FOCUS TEST"→"FOcustesT"）。
            pyautogui.write(args["text"], interval=float(args.get("interval", 0.02)))
            return _text(f"已输入 {len(args['text'])} 个字符（当前焦点窗口；"
                         f"跨屏操作副屏前需先 computer_launch_app 激活目标应用，否则焦点可能留在主屏）")
        if name == "computer_press_key":
            pyautogui.press(args["key"])
            return _text(f"已按键 {args['key']}")
        if name == "computer_hotkey":
            pyautogui.hotkey(*args["keys"])
            return _text(f"已按组合键 {'+'.join(args['keys'])}")
        if name == "computer_list_windows":
            return _text(json.dumps(_list_windows(), ensure_ascii=False, indent=2))
        if name == "computer_list_apps":
            return _text(json.dumps(_list_apps(), ensure_ascii=False, indent=2))
        if name == "computer_launch_app":
            app = args["name"]
            subprocess.run(["open", "-a", app], check=False, timeout=15)
            # 2026-12-02: 不再只报"已打开"——open -a 只启进程，不保证窗口。
            # 轮询真实可见窗口；0 窗口则 activate + Cmd+N 兜底；仍无 → 明确失败。
            import time as _time
            n = 0
            for _ in range(12):  # 最多 ~6s
                n = _app_window_count(app)
                if n > 0:
                    break
                _time.sleep(0.5)
            if n == 0:
                _activate_app(app)
                _time.sleep(1.0)
                n = _app_window_count(app)
                if n == 0:
                    # 一些应用激活后也不出主窗口（如后台驻留），试 Cmd+N
                    try:
                        pyautogui.hotkey("command", "n")
                        _time.sleep(1.0)
                        n = _app_window_count(app)
                    except Exception:
                        pass
            if n < 0:
                return {"content": [{"type": "text",
                        "text": f"已向 {app} 发出启动指令，但无法验证窗口（窗口列表不可用）；请截图确认。"}],
                        "isError": False}
            if n == 0:
                return {"content": [{"type": "text",
                        "text": f"应用 {app} 进程已启动，但屏幕上没有可见窗口（0 窗口）；可能是后台驻留/未登录，"
                                f"此刻无法对它做点击输入。请先截图确认。"}], "isError": True}
            return _text(f"已打开应用 {app}，可见窗口 {n} 个")

        # ── 静默窗口工具（2026-12-02） ───────────────────────────────────────
        if name == "computer_window_list":
            # agent-desktop 的窗口清单带 accessible 标记，比 CGWindow 更全
            wins = _ad_windows(args.get("app") or None)
            if not wins:
                # 降级：agent-desktop 不可用时用 CGWindow 本地清单
                wins = _list_windows()
                if wins and "error" not in wins[0]:
                    wins = [{"id": "", "app_name": w.get("app"), "title": w.get("title"),
                             "accessible": None, "is_focused": False,
                             "bounds": {"x": w.get("x"), "y": w.get("y"),
                                        "width": w.get("width"), "height": w.get("height")}}
                            for w in wins]
            rows = []
            for w in wins:
                rows.append({
                    "id": w.get("id", ""),
                    "app": w.get("app_name", ""),
                    "title": w.get("title", ""),
                    "accessible": w.get("accessible"),
                    "focused": w.get("is_focused", False),
                    "visible": w.get("visible", True),
                })
            return _text(json.dumps(rows, ensure_ascii=False, indent=2))

        if name == "computer_window_screenshot":
            wid = args["window_id"]
            cmd = ["screenshot", "--window-id", wid]
            save = args.get("save_path")
            if save:
                cmd.append(save)
            r = _ad(cmd, timeout=25)
            if not r.get("ok"):
                return {"content": [{"type": "text",
                        "text": f"静默截图失败: {r.get('error') or r.get('error',{}).get('message','')}"}],
                        "isError": True}
            data = r.get("data", {})
            b64 = data.get("data") or data.get("base64")
            if b64:
                return _image(base64.b64decode(b64))
            path = data.get("path")
            return _text(f"已静默截图窗口 {wid} → {path}" if path
                         else f"已静默截图窗口 {wid}")

        if name == "computer_a11y_snapshot":
            app = args.get("app") or ""
            session = args.get("session") or "xlb"
            target = None
            # 2026-12-02: 不传 app → 用网页端 Screen Watch 绑定的操作目标窗口
            if not app:
                t = _target_window()
                if not t.get("window_id"):
                    return {"content": [{"type": "text",
                            "text": "未指定 app，且网页端未绑定操作目标窗口。请先在实时画面选窗口设为操作目标，或传 app 参数。"}],
                            "isError": True}
                app = t.get("app") or "目标窗口"
                target = {"id": t["window_id"], "app_name": app, "title": t.get("title", "")}
            if target is None:
                wins = _ad_windows(app)
                if not wins:
                    return {"content": [{"type": "text",
                            "text": f"应用 {app} 没有窗口；请先 computer_launch_app。"}], "isError": True}
                # 不用 accessible 标记做硬门槛：实测该标记惰性变化（同一窗口时 true 时 false）。
                # 直接让 snapshot 自己裁决。agent-desktop --app 过滤失效，用 window-id 定位。
                target = next((w for w in wins if w.get("accessible")), wins[0])
            cmd = ["snapshot", "--window-id", target["id"], "--session", session]
            if args.get("interactive_only", True):
                cmd.append("--interactive-only")
            cmd.append("--compact")
            r = _ad(cmd)
            if not r.get("ok"):
                err = r.get("error") or {}
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                return {"content": [{"type": "text",
                        "text": f"a11y snapshot 失败（窗口 {target['id']}）: {msg}。"
                                f"若提示不暴露无障碍树，说明 macOS 不开放此窗口的语义操作——"
                                f"改用 computer_window_screenshot 观察 + 坐标工具（需窗口在前台）。"}],
                        "isError": True}
            data = r.get("data", {})
            out = {"app": app, "session": session, "snapshot_id": data.get("snapshot_id"),
                   "ref_count": data.get("ref_count"), "tree": data.get("tree")}
            return _text(json.dumps(out, ensure_ascii=False))

        if name == "computer_a11y_act":
            session = args.get("session") or "xlb"
            ref = args["ref"]
            action = args["action"]
            cmd = [action, ref, "--session", session]
            if action == "type":
                cmd.append(args.get("text", ""))
            elif action == "press":
                cmd = ["press", args.get("text", "escape"), "--session", session]
            r = _ad(cmd)
            if not r.get("ok"):
                err = r.get("error") or {}
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                return {"content": [{"type": "text",
                        "text": f"a11y {action} 失败: {msg}"}], "isError": True}
            disp = (r.get("data") or {}).get("disposition", {})
            steps = (r.get("data") or {}).get("steps", [])
            mech = ",".join(str(s.get("mechanism")) for s in steps) or "unknown"
            return _text(f"a11y {action} 完成（session={session}, ref={ref}, 机制={mech}, "
                         f"delivery={disp.get('delivery')}）")

        return {"content": [{"type": "text", "text": f"未知工具: {name}"}], "isError": True}
    except Exception as e:
        log.warning("tool %s failed: %s", name, e)
        return {"content": [{"type": "text", "text": f"工具执行失败: {e}"}], "isError": True}


# ── stdio JSON-RPC 循环 ──────────────────────────────────────────────────────
def reply(id_: Any, result: Any) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": id_, "result": result}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(req: Dict[str, Any]) -> None:
    id_ = req.get("id")
    method = req.get("method", "")
    if id_ is None:  # notification（如 notifications/initialized），不回复
        return
    if method == "initialize":
        reply(id_, {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "computer-mcp", "version": "1.0.0"}})
    elif method == "tools/list":
        reply(id_, {"tools": TOOLS})
    elif method == "tools/call":
        p = req.get("params") or {}
        reply(id_, call_tool(str(p.get("name", "")), p.get("arguments") or {}))
    elif method == "ping":
        reply(id_, {})
    else:
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": id_,
            "error": {"code": -32601, "message": f"Method not found: {method}"}}) + "\n")
        sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            handle(json.loads(line))
        except Exception as e:
            log.warning("bad request: %s", e)


if __name__ == "__main__":
    main()
