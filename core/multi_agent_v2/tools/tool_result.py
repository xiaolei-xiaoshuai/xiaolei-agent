"""
统一 Handler 返回格式 — ok()/err() 协议 + 统一输出截断

借鉴 gemini-cli 的 ToolResult{llmContent, error?} 设计。
所有 handler 返回统一格式，_format_tool_result() 只需一条路径解析。
"""

import hashlib
import logging
import os
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# ── ⑤a 测试 summary 尾部保留 (2026-11-10, 小雷考题 02a18345 "输出被截断, 没看到 1 passed") ──
# 测试类命令的 pytest summary 总在输出**尾部**: "X passed in 0.01s" / "FAILED ... test_xxx" /
# "short test summary info"。旧截断按字符切头 60% + 尾 40%, 预算内尾部不够放 summary 时
# LLM 收不到 "1 passed" 原文, 只能去读 ~/.xiaolei/truncated/ 反推。
# 修法: 测试类命令的截断, 把 summary 关键行整段保留在结果里 (不裁), 普通输出维持原 60/40 逻辑。
_TEST_SUMMARY_LINE_RE = re.compile(
    r"(\d+\s+(?:passed|failed|errors?|warning[si]?)\b|"
    r"(?:short\s+test\s+summary|PASSES|FAILURES|ERRORS|=====\s*test session starts)"
    r"|"
    r"(?:PASSED|FAILED)\s+[^\n]+)",
    re.I,
)
_TEST_CMD_SIGNAL_RE = re.compile(
    r"pytest|py\.test|unittest|verify\.sh|check_?\w*\.sh|批改\.sh|run_?tests?\.sh"
    r"|npm\s+(?:run\s+)?test|go\s+test|cargo\s+test|make\s+test",
    re.I,
)


def _is_test_command(text: str) -> bool:
    """命令/输出是否带测试信号 — 只有这类才走 summary 保留分支, 不浪费普通输出。"""
    try:
        return bool(_TEST_CMD_SIGNAL_RE.search((text or "")[:500]))
    except Exception:
        return False


# ════════════════════════════════════════════════════════════════
# 统一输出截断（注册表层，对标 opencode boundOutput）
# ════════════════════════════════════════════════════════════════

TOOL_OUTPUT_LIMITS: Dict[str, int] = {
    "read": 3000,
    "read_file": 100000,  # ponytail: 从 3000 拉到 100K，避免 agent 反复调用只为了读完一个文件
    "scan_dir": 60000,  # 2026-11-04: 批量探查 (目录树 + glob 摘录), 给足篇幅避免摘要被砍成残片
    "write": 3000,
    "write_file": 3000,
    "edit": 3000,
    "edit_file": 3000,
    "grep": 15000,  # 2026-11-26: 从 3000 拉到 15000, 避免搜不全就换 shell
    "glob": 15000,  # 对齐 search_files
    "search_files": 15000,
    # 2026-12-20: search_code 已退役, 旧名走 TOOL_ALIASES→search_files, 计费/截断按规范名
    "sourcegraph_search": 15000,  # 2026-11-26: 从 3000 拉到 15000, 100 行 ~12555 字符
    "web_search": 4000,
    "websearch": 4000,
    "fetch_url": 80000,  # ponytail: 从 4K 拉到 80K，与函数注释 max_length=80000 一致
    "webfetch": 4000,
    "bash": 5000,
    "shell": 5000,
    "execute_shell": 5000,
    "execute_python": 5000,
    "git": 2000,
    "task": 2000,
    "read_agent_history": 12000,  # 子代理流水块自带 ~12000 封顶, 别在注册表层再砍到默认 3000
    "todo": 2000,
    "plan": 2000,
    "write_todos": 2000,
}
DEFAULT_OUTPUT_LIMIT = 3000


# ════════════════════════════════════════════════════════════════
# 动态输出限额 (2026-11-26, v2_result 日志 355 次 execute_shell 换写法重跑的根因修复)
# ════════════════════════════════════════════════════════════════
# 旧实现: execute_shell/execute_python 一刀切 5000 (注册层) → 2500 (format 层),
# 中段被剪后 LLM 收不到要找的代码段, 只能换 grep/sed 写法重跑 → 工具成功却无进展。
# 现按命令特征给三档额度 (仅限"命令执行类"工具):
#   - 自收敛 (| tail / | head / wc -l / ls / echo 等): 输出天然短, 小额度即可;
#   - 普通命令: 中等额度 (比旧 2500 高, 覆盖常规输出);
#   - 长上下文 (sed -n 定点区间 / grep 带行数上下文 / cat 读文件 / 跑脚本 / 测试/构建):
#     给足 50000, 一次看全, 杜绝"没看到 → 换写法重跑 → 又被剪"的循环。
# 静态 TOOL_OUTPUT_LIMITS 保留原值 (兼容测试断言), 动态档只在传入 command 时接管。
_EXEC_TOOL_NAMES = frozenset({"execute_shell", "execute_python", "bash", "shell", "sh"})
_EXEC_LIMIT_LOW = 6000  # 自收敛命令: 输出本来就短, 防止意外大输出占预算
_EXEC_LIMIT_MEDIUM = 12000  # 普通命令: 比旧 2500 高, 常规输出不再被剪
_EXEC_LIMIT_HIGH = 50000  # 长上下文命令: 与 read_file 同级, 一次看全

# 输出天然短的自收敛命令信号 (管道后收敛 / 纯展示命令)
_EXEC_LOW_SIGNAL_RE = re.compile(
    r"\|\s*(tail|head|fold|cut|grep\s+-c|wc\s+-l|sort|uniq|column)\b"
    r"|^(ls|echo|pwd|type|which|whoami|date|hostname|ps|wc)\b",
    re.I,
)
# 需要长上下文的命令信号 (定点读代码 / 上下文 grep / 读文件 / 跑脚本 / 测试 / 构建 / diff)
_EXEC_HIGH_SIGNAL_RE = re.compile(
    r"sed\s+-n\s+['\"]?\d+\s*,\s*\d+['\"]?p"  # sed 定点行区间 (读代码段)
    r"|grep\s+(-\w+\s+)*-?\w*[ABC]\w*\s*\d"  # grep -A/-B/-C 带行数上下文 (容忍 -n 等短选项前置)
    r"|cat\s+\S+\.(py|js|ts|go|rs|sh|txt|md|json|ya?ml)\b"  # cat 读文件内容
    r"|python[0-9.]*\s+\S+\.py\b"  # 跑 python 脚本 (非 -c)
    r"|(pytest|py\.test|npm\s+(run\s+)?(test|build)|go\s+test|node\s+\S+\.js)\b"
    r"|curl\s+.*\s(-data|-d|-X)\b"  # POST/调试类 curl (要看响应全文)
    r"|git\s+(diff|log|show)\b",
    re.I,
)


def extract_command(args: Any) -> str:
    """从工具参数里提取命令文本 (execute_shell 用 command, execute_python 用 code)。"""
    if isinstance(args, dict):
        for key in ("command", "code", "cmd"):
            v = args.get(key)
            if isinstance(v, str):
                return v.strip()
    return ""


def dynamic_output_limit(tool_name: str, command: str = "") -> int:
    """按命令特征动态决定输出额度 (仅执行类工具; 其余工具回到静态 TOOL_OUTPUT_LIMITS)。

    2026-11-26 (v2_result 根因): 一律受限时, "grep -A 20 xxx" 的中段上下文被 2500 剪掉,
    LLM 以为没找到 → 换词/换区间重跑 → 反复勘察却不动手。现在:
      "只要看 tail 结果" → 低档 (输出天然短, 不拦);
      "要读大段代码/跑测试" → 高档 (给足 50000, 一次看全);
      普通命令 → 中档。
    """
    if tool_name not in _EXEC_TOOL_NAMES:
        return TOOL_OUTPUT_LIMITS.get(tool_name, DEFAULT_OUTPUT_LIMIT)
    cmd = (command or "").strip()
    if not cmd:
        # 无命令信息 → 回落静态值, 与旧版/回归测试完全兼容
        # (execute_shell=execute_python=5000)。动态档只在带 command 时生效。
        return TOOL_OUTPUT_LIMITS.get(tool_name, DEFAULT_OUTPUT_LIMIT)
    if _EXEC_LOW_SIGNAL_RE.search(cmd):
        return _EXEC_LIMIT_LOW
    if _EXEC_HIGH_SIGNAL_RE.search(cmd):
        return _EXEC_LIMIT_HIGH
    return _EXEC_LIMIT_MEDIUM


def bound_result(tool_name: str, raw: Any, command: str = "") -> Any:
    """注册表层统一截断工具输出

    Args:
        tool_name: 工具名
        raw: handler 原始返回（dict, str, 或 None）
        command: 执行类工具的命令文本（execute_shell / execute_python），
            用于动态输出限额 —— 需要长上下文的命令给足额度，一次看全，
            避免"中段被剪 → 换写法重跑"的循环。

    Returns:
        截断后的结果（保持原格式结构）
    """
    limit = (
        dynamic_output_limit(tool_name, command)
        if tool_name in _EXEC_TOOL_NAMES
        else TOOL_OUTPUT_LIMITS.get(tool_name, DEFAULT_OUTPUT_LIMIT)
    )

    if isinstance(raw, dict):
        if "ok" in raw:
            data = raw.get("data", "")
            if isinstance(data, str) and len(data) > limit:
                raw["data"] = _truncate(data, limit, tool_name)
            return raw
        result = raw.get("result", {})
        if isinstance(result, dict):
            content = result.get("content", [])
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict):
                    text = first.get("text", "")
                    if isinstance(text, str) and len(text) > limit:
                        first["text"] = _truncate(text, limit, tool_name)
        return raw

    if isinstance(raw, str) and len(raw) > limit:
        return _truncate(raw, limit, tool_name)

    return raw


def spill_dir() -> str:
    """完整输出的存档目录 (走 data_path → 尊重 XIAOLEI_STATE_DIR, 测试落临时目录)。"""
    try:
        from core.paths import data_path

        d = str(data_path("truncated"))
    except Exception:
        d = os.path.join(os.path.expanduser("~/.xiaolei"), "truncated")
    os.makedirs(d, exist_ok=True)
    return d


def spill_full_text(tool_name: str, text: str) -> Optional[str]:
    """把被截断的**完整**输出按内容哈希落盘, 返回绝对路径 (幂等)。

    - 内容寻址: 同一份内容重复落盘得到同一路径 (旧实现按 `<tool>_<pid>.txt` 命名,
      下一次调用直接覆盖上一次的存档, 等于没有存档);
    - 失败返回 None — 截断照常进行, 只是没有"读全文"的入口。
    """
    try:
        digest = hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:16]
        path = os.path.join(spill_dir(), f"{tool_name or 'tool'}_{digest}.txt")
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8", errors="replace") as f:
                f.write(text)
        return path
    except Exception as e:
        logger.debug(f"完整输出落盘失败 ({tool_name}): {e}")
        return None


def _truncate(text: str, max_chars: int, tool_name: str = "") -> str:
    """截断文本，超出部分写入**内容寻址**存档，并给出可直接读取的绝对路径。

    2026-10-20 (抗"忘了就重跑"): 旧实现把全文写到 `~/.xiaolei/truncated/<tool>_<pid>.txt`，
    提示却只说"完整内容存于工作目录" —— 路径不给、还会被下一次调用覆盖。LLM 拿不到全文，
    只能换写法重跑同一条命令 → 又被截断 (oil-pipe 25 次 execute_shell 的真因之一)。
    现在: 内容哈希命名 + 提示里带 `<绝对路径>` + 明确"用 read_file 读存档，别重跑命令"。
    """
    if len(text) <= max_chars:
        return text

    truncated_count = len(text) - max_chars
    spill_path = spill_full_text(tool_name or "tool", text)

    # ⑤a 测试类命令: 把 summary 关键行 (passed/failed/short summary/PASSED/FAILED 行)
    # 整段保留在结果里, 别让 "1 passed" 被裁掉 — LLM 不用去 truncated/ 反推。
    _summary_block = ""
    if _is_test_command(text) or _is_test_command(tool_name or ""):
        _matched = [m.group(0) for m in _TEST_SUMMARY_LINE_RE.finditer(text)]
        if _matched:
            # 去重保序, 限制总长 ≤ max_chars/2 避免 summary 本身又把预算吃光
            _seen = set()
            _uniq = []
            for _line in _matched:
                if _line not in _seen:
                    _seen.add(_line)
                    _uniq.append(_line)
            _cap = max(0, max_chars // 2)
            _summary_block = "测试 summary:\n" + "\n".join(l for l in _uniq[:20])
            if len(_summary_block) > _cap:
                _summary_block = _summary_block[:_cap]

    head_len = int(max_chars * 0.5)
    tail_len = max(
        0, max_chars - head_len - 30 - (len(_summary_block) if _summary_block else 0)
    )
    head = text[:head_len]
    tail = text[-tail_len:] if tail_len > 0 else ""

    if spill_path:
        hint = (
            f"截断 {truncated_count} 字符；完整输出已存档: <{spill_path}>；"
            f"需要细节请用 read_file 按段读该文件（offset/limit），"
            f"不要换写法重跑同一条命令"
        )
    else:
        hint = f"截断 {truncated_count} 字符"

    parts = [head]
    if _summary_block:
        parts.append(_summary_block)
    parts.append(f"... [{hint}] ...")
    if tail:
        parts.append(tail)
    result = "\n\n".join(p for p in parts if p)
    logger.info(
        f"输出截断: {tool_name} {len(text)}→{len(result)}字符, 存档: {spill_path}"
    )
    return result


def ok(
    data: str,
    title: str = "",
    metadata: Optional[Dict[str, Any]] = None,
    extra_contexts: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """成功结果 — OpenCode 风格: title(展示) + data(LLM上下文) + metadata(结构化信息)

    ponytail + deepseek: extra_contexts 列表项会作为 user 消息注入下一轮 LLM 输入（addl. observe）。
    工具作者可借此告诉 agent 该如何理解本次结果（如写入摘要、读取分片提示）。
    """
    result: Dict[str, Any] = {"ok": True, "data": data}
    if title:
        result["title"] = title
    if metadata:
        result["metadata"] = metadata
    if extra_contexts:
        result["_extra_contexts"] = extra_contexts
    return result


def err(error: str, retryable: Optional[bool] = None) -> Dict[str, Any]:
    """失败结果

    `retryable=False` = 声明"同样的参数再跑一遍结果不会变"（确定性失败）：
    校验不过 / section 骨架没填 / 需要 force / 内容重复 / 缺参数都属此类。
    `tool_executor` 见到该标记**不再自动重试**（2026-10-30: 过去 write_file
    任何错误都重试 4 次，一次 agent 尝试 = 4 次计次，把"连续 N 次"放大 4 倍，
    还白等 1s+2s+4s 的指数退避）。

    **不传 = 保持既有重试语义**（老调用方零回归）；真正的 IO 异常不要传 False。
    """
    result: Dict[str, Any] = {"ok": False, "error": error}
    if retryable is not None:
        result["retryable"] = bool(retryable)
    return result


def is_ok(result: Any) -> bool:
    """检查是否成功（兼容新旧格式）"""
    if isinstance(result, dict):
        # 新格式：显式 ok 字段 (优先, 保持旧格式 handler 不回归)
        if "ok" in result:
            return result["ok"]
        # 2026-10-08 修复 (Bug A): 子代理 handler 返回 {"success": bool, ...} 无 ok 键,
        # 旧逻辑 fallthrough 到旧格式 content 推断 → 误判为成功, 失败被伪装成成功。
        # 全仓核实: success=False 必伴随 error/reason, 无"success=False 但不算失败"怪例。
        if "success" in result:
            return bool(result["success"])
        # 旧格式：从 content text 推断
        result_data = result.get("result", {})
        if isinstance(result_data, dict):
            content = result_data.get("content", [])
            if isinstance(content, list) and content:
                text = (
                    content[0].get("text", "") if isinstance(content[0], dict) else ""
                )
                # 错误关键词模式
                error_prefixes = (
                    "缺少",
                    "未知",
                    "失败",
                    "被安全策略阻止",
                    "超时",
                    "❌",
                    "错误",
                    "阻止",
                )
                if any(text.startswith(p) or p in text[:30] for p in error_prefixes):
                    return False
        return True
    return True


def from_handler(raw: Any) -> str:
    """从任何 handler 输出提取可读文本（兼容新旧格式）

    支持的格式:
    - 新格式: {"ok": True, "data": "..."} 或 {"ok": False, "error": "..."}
    - 旧格式: {"result": {"content": [{"text": "..."}]}}
    - 纯字符串: "..."
    - None: ""
    """
    if raw is None:
        return ""

    if isinstance(raw, str):
        return raw

    if isinstance(raw, dict):
        # 新格式优先
        if "ok" in raw:
            if raw["ok"]:
                text = raw.get("data", "")
                # 修复: 编辑类工具返回 {ok, data, diff}，diff(新增+/删除-)单独字段，
                # 原实现只取 data("编辑成功:x处") 就返回，diff 被丢弃，
                # LLM 和终端都看不到改动。现在把 diff 一并拼进文本。
                if "diff" in raw:
                    diff = str(raw.get("diff", "")).strip()
                    if diff:
                        text = (
                            f"{text}\n\n--- 变更内容 (新增前 + / 删除前 -) ---\n{diff}"
                        )
                return text
            else:
                return f"错误: {raw.get('error', '未知错误')}"

        # 旧格式 fallback: {"result": {"content": [{"text": "..."}]}}
        result = raw.get("result", raw)
        if isinstance(result, dict):
            content = result.get("content", [])
            if isinstance(content, list) and content:
                first = content[0]
                if isinstance(first, dict):
                    return first.get("text", str(raw))
            # 尝试 text/output/result 字段
            for key in ("text", "output", "result"):
                if key in result:
                    val = result[key]
                    if isinstance(val, str):
                        return val
                    return str(val)

    return str(raw)


def extract_error(raw: Any) -> str:
    """从 handler 输出提取错误信息"""
    if isinstance(raw, dict):
        if "ok" in raw and not raw["ok"]:
            return raw.get("error", "未知错误")
        result = raw.get("result", {})
        if isinstance(result, dict):
            return result.get("error", "")
        error = raw.get("error", "")
        if error:
            return str(error)
    if isinstance(raw, str) and "错误" in raw[:20]:
        return raw
    return ""
