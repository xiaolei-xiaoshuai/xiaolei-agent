"""事实回执（Fact Receipt）— 让"跑过没有 / 跑成什么样"变成结构化事实。

## 为什么要这个东西

现有完成门（verify_claim / completion_contract / react_core 的交付物观察）判定
时读的都是**文本**：正则从工具输出里抠 `退出码 N`，或者干脆只看"命令串里有没有
出现这个文件名"。这带来两个直接后果：

1. 沙盒失败路径的文案是 `[沙盒] ❌ 执行失败: ...`，**根本没有退出码**；
2. `react_core._check_deliverable_verified` 只判 `basename in cmd`，
   跑挂了也算"验证过"（现场：`python pipeline.py` 崩了仍打印"已生成并验证"）。

于是"跑挂了"和"跑绿了"在门眼里长得一模一样，模型说一句"已生成"就收尾。

## 本模块做什么

只做一件事：**把工具结果里的执行事实抽成一张固定格式的回执，挂在结果上**。

- `build_receipt()`：从 (工具名, 参数, handler 原始结果, 成功标记) 抽回执。
  优先读 handler 的 `metadata`（结构化，准确）；老 handler 没给也不改它，
  退化成从文本里抠退出码（零回归）。
- `attach_receipt()`：挂在归一化结果的 `_fact` 上，同时挂进 handler 原始结果，
  于是它随 `ctx.tool_results` 一起走、随会话落库、随 -c 续接。
- `receipt_of()` / `exit_code_of()` / `did_pass()`：给门用的单一取值入口。
  门只调这三个函数，不再各自写正则。

回执长这样（`dict`，避免 dataclass 序列化/兼容成本）::

    {"kind": "exec", "tool": "execute_shell",
     "target": "python3 sort.py", "ok": True, "exit": 0,
     "signal": null, "truncated": False, "mode": "sandbox",
     "chars": 128, "session_id": "abc", "agent_id": ""}

## 红线

- **纯内存 / 纯函数**：不写磁盘、不碰 `~/.xiaolei`、不开线程。
- **异常一律吞掉**：记账失败绝不能影响工具主流程（返回 None，调用方继续）。
- **零回归**：handler 不改也能拿到回执（文本兜底）；`XIAOLEI_FACT_RECEIPT=0`
  可整体关闭，行为回到改动前。
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Optional

# handler 原始结果里的结构化元数据键（新 handler 主动给）
FACT_KEY = "_fact"

# 文本兜底：`(退出码 0)` / `[本地] 返回码 1` / `Exit code: 2`
_EXIT_CODE_RE = re.compile(
    r"(?:退出码|返回码|Exit\s*code)\s*[:：]?\s*(-?\d+)", re.I
)

# 工具 → 事实类别。只区分"执行"和"写盘"，其余归 other（门不关心细节）
_KIND_BY_TOOL = {
    "execute_shell": "exec",
    "execute_python": "exec",
    "write_file": "write",
    "edit_file": "write",
}

# 输出摘要保留长度（回执是索引，不是全文）
_HEAD_CHARS = 300


def enabled() -> bool:
    """总开关。默认开；`XIAOLEI_FACT_RECEIPT=0` 回滚到改动前行为。"""
    return os.environ.get("XIAOLEI_FACT_RECEIPT", "1") != "0"


def _text_of(handler_result: Any) -> str:
    """从 handler 返回值里取可读文本（兼容 ok()/err() 与旧 content 两种格式）。"""
    if isinstance(handler_result, str):
        return handler_result
    if not isinstance(handler_result, dict):
        return ""
    # 新格式 ok()/err()
    data = handler_result.get("data")
    if isinstance(data, str):
        return data
    err = handler_result.get("error")
    if isinstance(err, str):
        return err
    # 旧格式 {"result": {"content": [...]}} 或 **裸** content 字典 {"content": [...]}
    inner = handler_result.get("result")
    if not isinstance(inner, dict):
        inner = handler_result
    content = inner.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict):
            return str(first.get("text") or "")
        return str(first or "")
    return ""


def _metadata_of(handler_result: Any) -> Dict[str, Any]:
    """handler 顶层的 metadata（新 handler 主动给的结构化字段）。"""
    if not isinstance(handler_result, dict):
        return {}
    for path in (("metadata",), ("result", "metadata")):
        cur: Any = handler_result
        for key in path:
            if not isinstance(cur, dict):
                cur = None
                break
            cur = cur.get(key)
        if isinstance(cur, dict):
            return cur
    return {}


def _coerce_exit(value: Any) -> Optional[int]:
    if isinstance(value, bool):  # bool 是 int 子类，别把 True 当退出码 1
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _target_of(tool_name: str, arguments: Dict[str, Any]) -> str:
    if not isinstance(arguments, dict):
        return ""
    if _KIND_BY_TOOL.get(tool_name) == "exec":
        raw = arguments.get("command") or arguments.get("code") or ""
        return str(raw).strip()[:200]
    if _KIND_BY_TOOL.get(tool_name) == "write":
        return str(arguments.get("path") or arguments.get("filepath") or "")[:300]
    return ""


def build_receipt(
    tool_name: str,
    arguments: Any,
    handler_result: Any,
    ok: bool,
    session_id: str = "",
    agent_id: str = "",
) -> Optional[Dict[str, Any]]:
    """把一次工具调用压成回执。返回 None = 该工具不产生事实（读/搜索等）。

    优先级：handler 的 `metadata.exit` > 文本里的 `退出码/返回码/Exit code`。
    两处都没有 → `exit=None`（"不知道"，不是"失败"）。**未知不许当成失败**，
    否则会把 grep 无匹配、只读探查这类正常命令误判成红。
    """
    if not enabled():
        return None
    kind = _KIND_BY_TOOL.get(tool_name)
    if kind is None:
        return None

    try:
        md = _metadata_of(handler_result)
        text = _text_of(handler_result)

        exit_code = _coerce_exit(md.get("exit"))
        if exit_code is None:
            m = _EXIT_CODE_RE.search(text or "")
            if m:
                exit_code = _coerce_exit(m.group(1))

        return {
            "kind": kind,
            "tool": tool_name,
            "target": _target_of(tool_name, arguments),
            "ok": bool(ok),
            "exit": exit_code,
            "signal": md.get("signal") or None,
            "truncated": bool(md.get("truncated", False)),
            "mode": md.get("mode") or None,
            "chars": len(text or ""),
            "session_id": str(session_id or ""),
            "agent_id": str(agent_id or ""),
        }
    except Exception:
        # 红线：记账失败绝不阻断工具主流程
        return None


def attach_receipt(
    result: Dict[str, Any],
    tool_name: str,
    arguments: Any,
    ctx: Any = None,
) -> Optional[Dict[str, Any]]:
    """在 `execute_tool_call` 的归一化结果上挂回执（原地修改，返回回执）。

    `result` 形如 `{"success": bool, "result": <handler raw>, "tool_call": {...}}`。
    回执同时写到两处：

    - `result["_fact"]`：给当前调用方（事件/日志/调试）直接读；
    - `result["result"]["_fact"]`：**关键**——`react_core` 只把
      `result.get("result")` 存进 `ctx.tool_results`，门读的是那一份。
    """
    try:
        if not isinstance(result, dict):
            return None
        session_id = ""
        agent_id = ""
        if ctx is not None:
            session_id = str(
                getattr(ctx, "_session_id", "") or getattr(ctx, "session_id", "") or ""
            )
            agent_id = str(getattr(ctx, "agent_id", "") or "")
        if not session_id and isinstance(arguments, dict):
            session_id = str(arguments.get("_session_id") or "")

        handler_result = result.get("result")
        receipt = build_receipt(
            tool_name,
            arguments,
            handler_result,
            bool(result.get("success")),
            session_id=session_id,
            agent_id=agent_id,
        )
        if receipt is None:
            return None
        result[FACT_KEY] = receipt
        if isinstance(handler_result, dict):
            handler_result[FACT_KEY] = receipt
        return receipt
    except Exception:
        return None


def receipt_of(tool_result: Any) -> Optional[Dict[str, Any]]:
    """从一条 `ctx.tool_results` 记录里取回执（兼容两种挂载位置）。"""
    if not isinstance(tool_result, dict):
        return None
    inner = tool_result.get("result")
    if isinstance(inner, dict):
        fact = inner.get(FACT_KEY)
        if isinstance(fact, dict):
            return fact
    fact = tool_result.get(FACT_KEY)
    return fact if isinstance(fact, dict) else None


def exit_code_of(tool_result: Any) -> Optional[int]:
    """退出码：先读回执，再退化到文本正则（为了让**旧快照/旧调用方**也能用）。"""
    fact = receipt_of(tool_result)
    if fact is not None:
        code = _coerce_exit(fact.get("exit"))
        if code is not None:
            return code
    if isinstance(tool_result, dict):
        inner = tool_result.get("result")
        m = _EXIT_CODE_RE.search(_text_of(inner if inner is not None else tool_result))
        if m:
            return _coerce_exit(m.group(1))
    return None


def did_pass(tool_result: Any) -> Optional[bool]:
    """这次执行到底算不算"跑绿了"。None = 无法判定（既没回执也没失败标记）。

    判定顺序：结构化退出码 > 工具层/回执的成功标记。
    注意"退出码 0 但工具层 success=False"仍算红（安全侧收紧）。
    """
    if not isinstance(tool_result, dict):
        return None
    code = exit_code_of(tool_result)
    fact = receipt_of(tool_result) or {}
    failed = (tool_result.get("success") is False
              or fact.get("ok") is False)
    if code is not None:
        return code == 0 and not failed
    if failed:
        return False
    return None
