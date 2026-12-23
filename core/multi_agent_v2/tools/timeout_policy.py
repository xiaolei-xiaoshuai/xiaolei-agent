"""工具超时策略 —— 单一来源（2026-11-15）。

背景（用户现场）：「默认 120 秒，让他自己写多少秒，他会执行超时，然后就会判定任务错误」。
根因不在某个数字，而在**语义错了**：把「超时」当成「预期耗时」。
模型在动手之前随手填 30/60/120，命令正经在干活（npm 拉包、pip 装依赖、构建、跑测试），
到点被砍 → 结果只有一句「❌ 执行超时（进程已被杀死）」→ 模型据此判定任务失败。

对齐 Hermes（本机 `~/.hermes/hermes-agent`）：
  · `tools/terminal_tool.py:1631` schema 原话:
    "Finishing early returns at once, **so set it generously**" —— 超时是上限，不是预期耗时;
  · `tools/environments/base.py:569-576` / `764-776`: 到点杀进程时**保留已产出的部分输出**
    （补一行 `[Command timed out after Ns]`，退出码 124，另打 `hermes_timed_out` 标记，
    与命令自己的 `exit 124` 区分）;
  · `agent/tool_executor.py:848-855`: 子代理/长任务类工具**豁免**通用截止 ——
    外层兜底绳比工具自己的墙宽一档，否则外层先到点，handler 攒的部分输出拿不到。

本模块只放「数字与语义」，不放执行逻辑：
  · `tool_timeout_cap()`       模型可见/生效的单次上限（env `XIAOLEI_TOOL_TIMEOUT_MAX`，默认 600，<=0 不封顶）
  · `clamp_command_timeout()`  指令类工具（execute_shell / execute_python）的生效超时
  · `executor_guard_timeout()` 外层兜底绳：自握超时的工具 + 一档余量
"""

import os

# 模型可见/生效的单次上限（秒）。<=0 = 不封顶（回滚老行为）。
_CAP_ENV = "XIAOLEI_TOOL_TIMEOUT_MAX"
_CAP_DEFAULT = 600

# 指令类工具漏填 timeout 时的默认预算（秒）。
# 语义是「上限」：早完成立刻返回，所以给大没有代价；给小的代价是砍掉还在干活的命令。
_COMMAND_DEFAULT = 120

# handler 自己握着超时墙的工具：外层 guard 必须比它们宽一档。
# wait_shell (2026-12-20 P0): 有界等待「自动转后台」的 shell（handler 内钳 ≤120s），
# 外层若同值会先一步砍掉等待尾段 → 进 SELF_BOUNDED 拿 +15s 一档余量。
SELF_BOUNDED_TOOLS = frozenset({"execute_shell", "execute_python", "wait_shell"})

# 一档余量（秒）：handler 到点后还要杀进程树、把管道里残留字节读出来再组结果。
EXECUTOR_GUARD_MARGIN = 15


def tool_timeout_cap() -> int:
    """模型可见/生效的单次上限（秒）。<=0 = 不封顶。"""
    try:
        return max(0, int(os.environ.get(_CAP_ENV, str(_CAP_DEFAULT))))
    except (TypeError, ValueError):
        return _CAP_DEFAULT


def command_timeout_default() -> int:
    """指令类工具漏填 timeout 时的默认预算（秒，已按上限钳制）。"""
    return clamp_command_timeout(None)


def clamp_command_timeout(raw, default: int = _COMMAND_DEFAULT) -> int:
    """指令类工具的生效超时：非法/缺失 → default；再按全局上限钳制。

    - 缺失/非法/<=0 → default（不报错：超时对快命令无影响，浪费一轮补参数更贵）；
    - 全局上限 `tool_timeout_cap()` > 0 时取 min；<=0 不封顶。
    """
    try:
        timeout = float(raw) if raw is not None else float(default)
    except (TypeError, ValueError):
        timeout = float(default)
    if timeout <= 0:
        timeout = float(default)
    cap = tool_timeout_cap()
    if cap > 0:
        timeout = min(timeout, float(cap))
    return max(1, int(timeout))


def executor_guard_timeout(tool_name: str, timeout: float) -> float:
    """外层兜底绳（秒）。

    `execute_shell` / `execute_python` 的 handler 自己按 `timeout` 到点并返回部分输出，
    外层必须比它晚一档才拿得到那份结果；其余工具保持原样（外层就是唯一一堵墙）。
    """
    try:
        budget = float(timeout)
    except (TypeError, ValueError):
        return float(timeout)
    if tool_name in SELF_BOUNDED_TOOLS:
        return budget + float(EXECUTOR_GUARD_MARGIN)
    return budget


# ── 「这轮结果是预算到点吗」 —— 单一判据（2026-11-15 P2）──────────────────
# 不靠某一个消费者各自猜：工具 handler 落 `metadata.timed_out=True`（标准位），
# 老路径/被裁剪过的文本仍带「预算到点」字样，两条都认。编排层结局分级、
# react_core 记账、子代理交接块都调这一个函数。
_TIMEOUT_TEXT_MARKS = ("预算到点", "⏱️ 执行超时（", "执行超时（")


def _text_marks_timeout(text: str) -> bool:
    return any(m in text for m in _TIMEOUT_TEXT_MARKS)


def is_timeout_result(result, tool: str = "") -> bool:
    """工具结果是否「预算到点」（超时）。永不抛。

    识别顺序（命中任一即 True）：
      1. `result["metadata"]["timed_out"]` 为真 —— 工具层标准位（最可信）;
      2. `result["result"]["metadata"]["timed_out"]` 为真 —— 有的 handler 嵌一层;
      3. 结果**开头**含「预算到点 / ⏱️ 执行超时（」—— 老路径/纯文本兜底。
         只在 `tool` 是 `SELF_BOUNDED_TOOLS`（或调用方没给 tool 名）时启用，
         且只看前 300 字符：`write_file` 的返回里带「写入内容摘要」（
         `extra_contexts=[content[:500] + content[-300:]]`），文件正文里正好写了
         「预算到点」就会被误判成这个工具超时（2026-11-15 真实跑暴露）。
    """
    try:
        if isinstance(result, dict):
            _meta = result.get("metadata")
            if isinstance(_meta, dict) and _meta.get("timed_out"):
                return True
            _inner = result.get("result")
            if isinstance(_inner, dict):
                _imeta = _inner.get("metadata")
                if isinstance(_imeta, dict) and _imeta.get("timed_out"):
                    return True
        else:
            _inner = None
        if tool and tool not in SELF_BOUNDED_TOOLS:
            return False
        if isinstance(result, dict) and isinstance(_inner, dict):
            _text = str(_inner.get("content", ""))
        elif isinstance(result, dict):
            _text = str(result)
        else:
            _text = str(result)
        return _text_marks_timeout(_text[:300])
    except Exception:
        return False


def timeout_mark(timeout_seconds=0, command: str = "") -> dict:
    """工具结果里的超时事实位（统一形状，供记账/结局分级消费）。"""
    out = {"timed_out": True, "exit": 124}
    try:
        if timeout_seconds:
            out["timeout_s"] = int(float(timeout_seconds))
    except (TypeError, ValueError):
        pass
    if command:
        out["command"] = str(command)[:200]
    return out
