"""工具结果评估与格式化

从 react_core.py 提取，负责：
- 工具执行结果的质量评估
- 结构化格式化输出给 LLM
- 错误类型 → 修复建议映射
"""

import json
import re
from typing import Any, Dict

from core.errors import has_status_token
from core.multi_agent_v2.tools.tool_result import extract_command

# ═══════════════════════════════════════════════════════════════════
# 错误类型 → 修复建议映射
# ═══════════════════════════════════════════════════════════════════

ERROR_SUGGESTIONS = {
    "SyntaxError": "检查代码语法，注意缩进和括号匹配",
    "NameError": "检查变量名是否已定义，是否有拼写错误",
    "TypeError": "检查函数参数类型是否正确",
    "KeyError": "检查字典 key 是否存在，使用 .get() 安全访问",
    "FileNotFoundError": "检查文件路径是否正确，文件是否存在",
    "ConnectionError": "网络连接失败，检查 URL 或稍后重试",
    "TimeoutError": "请求超时，尝试简化请求或稍后重试",
    "ModuleNotFoundError": "缺少模块，检查 import 语句或安装依赖",
    "PermissionError": "权限不足，检查文件权限或使用正确路径",
    "JSONDecodeError": "JSON 解析失败，检查返回内容是否为有效 JSON",
    "429": "API 限流，稍后重试",
    "500": "服务器内部错误，稍后重试",
    "404": "资源不存在，检查 URL 是否正确",
}


def get_error_suggestion(error_text: str) -> str:
    """根据错误文本返回修复建议"""
    for err_type, suggestion in ERROR_SUGGESTIONS.items():
        if err_type.isdigit():
            # 数字键 (429/500/404) 词边界匹配 — "v1.4290" 不得误命中 429
            if has_status_token(error_text, int(err_type)):
                return suggestion
        elif err_type in error_text:
            return suggestion
    return "检查输入参数，或换用其他工具"


# ═══════════════════════════════════════════════════════════════════
# 语义条目计数 — "数据够了" 的判据 (2026-09-21)
# 根因: 原先按字符数(>500/>2k)判"数据充足/别搜了", 残片也能触发假信号。
# 改为语义判定: 结果里已拿到 N 个具体条目才算充足。
# ═══════════════════════════════════════════════════════════════════

_FETCH_ITEM_LIST_KEYS = ("items", "results", "data", "hits", "entries", "repos")


def _count_fetched_items(text: str) -> int:
    """从工具结果文本提取"具体条目数"。识别不了 → 0（调用方退回内容级判断）。

    来源（按优先级）:
      1) 显式条数头: "[JSON 投影] 字段 'items' 共 N 条，展示前 M 条" → 取 M（展示数 =
         模型实际能 grounding 的条目）；只有 "共 N 条" / "获取到 N 条热搜" 无展示数 → N
      2) 原始 JSON 数组 / items 字段（旧格式或 execute_python 打印）
      3) 编号列表 "1. 2. 3."（web_search 风格）
    """
    m_shown = re.search(r"展示前 (\d+) 条", text)
    m_total = re.search(
        r"(?:字段 '[\w.]+' 共 (\d+) 条|共 (\d+) 条|获取到 (\d+) 条)", text
    )
    if m_shown or m_total:
        n_total = int(next((g for g in m_total.groups() if g), 0)) if m_total else 0
        n_shown = int(m_shown.group(1)) if m_shown else 0
        if m_shown and m_total:
            return min(
                n_shown, n_total
            )  # 源数据更多但只展示了 M 条 → 按可 grounding 的 M 判
        return n_shown or n_total
    s = text.strip()
    if s.startswith("[") or s.startswith("{"):
        try:
            parsed = json.loads(s)
        except Exception:
            return 0
        if isinstance(parsed, list):
            return len(parsed)
        if isinstance(parsed, dict):
            for k in _FETCH_ITEM_LIST_KEYS:
                if isinstance(parsed.get(k), list):
                    return len(parsed[k])
        return 0
    return len(re.findall(r"(?:^|\n)\s*\d+[\.\、]", text))


# ═══════════════════════════════════════════════════════════════════
# 工具结果质量评估
# ═══════════════════════════════════════════════════════════════════


def evaluate_tool_result(
    name: str, result_text: str, success: bool, arguments: Dict
) -> str:
    """对工具执行结果进行质量评估，生成结构化评价

    评估维度:
      - 结果是否为空 / 数量是否足够
      - 是否有明显的质量问题
      - 下一步建议（继续 / 重试 / 换方式）

    返回格式: [评估] {emoji} {评价摘要}
    """
    if not success:
        return ""  # 失败时已有错误信息，不再重复评价

    text = result_text.strip() if result_text else ""
    text_len = len(text)

    # ── web_search 评估 ──
    if name == "web_search":
        # 计算搜索结果数
        item_count = 0
        has_hot_data = False
        # 1) 数字编号: "1.", "2." 等
        numbered = re.findall(r"(?:^|\n)\s*\d+[\.\、]", text)
        if numbered:
            item_count = len(numbered)
        # 2) 热搜格式: "【源名】" 后每行包含热度
        if "热度:" in text:
            hot_lines = [line for line in text.split("\n") if "热度:" in line]
            item_count = len(hot_lines)
            has_hot_data = True
        # 3) 单换行条目: 每行 ≈ 一条（跳过标题行）
        if item_count == 0:
            lines = [
                l.strip() for l in text.split("\n") if l.strip() and len(l.strip()) > 10
            ]
            item_count = len(lines)
        # 4) 热搜列表：大段结构化数据
        if item_count == 0 and len(text) > 200:
            item_count = 5  # 有实质性内容就当足够

        if item_count == 0:
            return "[数据状态: 无结果] [评估] ⚠️ 搜索未返回有效结果\n📌 建议：修改查询关键词或换搜索引擎重试"
        elif item_count >= 5 or has_hot_data:
            return f"[数据状态: 充足] [评估] ✅ 搜索成功，找到 {item_count} 条结果\n📌 建议：数据已充足，直接输出答案，不要继续搜索也不要反问用户"
        else:
            return f"[数据状态: 不足] [评估] ⚠️ 仅找到 {item_count} 条结果，可能不全面\n📌 建议：换个搜索词补充搜索以获取更完整信息"

    # ── fetch_url 评估 ──
    if name == "fetch_url":
        # 语义判定优先: 拿到 N 个具体条目才算"充足"（残片不再触发"别搜了"假信号）
        n_items = _count_fetched_items(text)
        if n_items > 0:
            if n_items >= 5:
                return (
                    f"[数据状态: 充足] [评估] ✅ 已拿到 {n_items} 个具体条目（语义判定，非字符数）\n"
                    "📌 建议：数据已充足，直接输出答案，不要继续搜索/补抓，也不要反问用户"
                )
            return (
                f"[数据状态: 不足] [评估] ⚠️ 只拿到 {n_items} 个具体条目，可能不全面\n"
                "📌 建议：对同一 URL 加 per_page=50（或更大）重新抓取补齐数据"
            )
        # 非结构化内容（普通网页正文）→ 字符数只作弱信号，不下"数据充足"结论
        if text_len < 100:
            return "[数据状态: 不足] [评估] ⚠️ 获取内容极短（<100字符）\n📌 建议：可能未获取到完整数据，换用 execute_python 或 web_search 重试"
        elif text_len < 500:
            return f"[数据状态: 不足] [评估] ⚠️ 内容偏少（{text_len}字符）\n📌 建议：可能只获取到部分信息，可尝试换一个数据源或 URL"
        else:
            len_display = f">{text_len // 1000}k" if text_len > 1000 else str(text_len)
            return (
                f"[数据状态: 已获取内容] [评估] ✅ 已获取页面内容（{len_display}字符，无结构化条数）\n"
                "📌 建议：自行判断内容是否覆盖任务所需，不够再补抓；不要因字符多就当数据充足"
            )

    # ── execute_python 评估 ──
    if name == "execute_python":
        # 2026-11-15: 超时单独说（与 execute_shell 同口径），别落「✅ 代码执行成功」。
        if "预算到点" in text or "执行超时" in text:
            return (
                "[评估] ⏱️ 代码未跑完：timeout 预算到点（不是代码本身失败）\n"
                "📌 建议：加大 timeout 重发，或拆成几段；不要当成任务失败"
            )
        if "❌" in text or "Error:" in text or "Traceback" in text:
            return ""
        if text_len < 10 or text == "(无输出)":
            code = arguments.get("code", "") if isinstance(arguments, dict) else ""
            has_print = "print(" in code
            has_return = "return " in code
            if not has_print and not has_return:
                return "[评估] ⚠️ 代码没有 print() 输出\n📌 建议：在代码末尾加 print() 查看结果"
            return "[评估] ⚠️ 代码执行输出为空\n📌 建议：检查代码逻辑，加 print() 调试"
        else:
            return "[评估] ✅ 代码执行成功\n📌 建议：结果已出，可继续下一步处理"

    # ── write_file 评估 ──
    if name == "write_file":
        path = arguments.get("path", "") if isinstance(arguments, dict) else ""
        content = arguments.get("content", "") if isinstance(arguments, dict) else ""
        content_len = len(content)
        if content_len < 100:
            return f"[评估] ⚠️ 写入内容很短（{content_len}字符）\n📌 建议：确认是否为完整文件，如是模板骨架可继续追加内容"
        return f"[评估] ✅ 文件写入成功（{content_len}字符）\n📌 建议：已完成文件创建，可结束任务或继续其他步骤：{path}"

    # ── read_file 评估 ──
    if name == "read_file":
        return ""  # ponytail: 结果本身已含文件内容，模板评估纯属噪音

    # ── execute_shell 评估 ──
    if name == "execute_shell":
        # 2026-11-15: 真模型会话暴露的错位 —— 超时结果被这里判成「✅ 命令执行成功」，
        # 模型把两句话一起抄进交付物（"超时"和"执行成功"并存）。超时单独说。
        if "预算到点" in text or "执行超时" in text:
            return (
                "[评估] ⏱️ 命令未跑完：timeout 预算到点（不是命令本身失败）\n"
                "📌 建议：加大 timeout 重发同一条命令，或拆段执行；不要换写法重做"
            )
        if "❌" in text or "command not found" in text.lower():
            return ""
        if text_len < 5:
            return "[评估] ✅ 命令执行成功（无输出）"
        return "[评估] ✅ 命令执行成功\n📌 建议：输出已获取，可继续下一步"

    # ── search_files 评估 ──
    if name == "search_files":
        file_count = len(re.findall(r"(?:^|\n)\s*[-•]?\s*[\w./]", text))
        if file_count == 0:
            return "[评估] ⚠️ 未找到匹配的文件\n📌 建议：放宽搜索条件重试"
        elif file_count >= 10:
            return f"[评估] ✅ 找到 {file_count} 个匹配文件，结果充足\n📌 建议：覆盖全面，可直接使用这些文件"
        else:
            return f"[评估] ⚠️ 仅找到 {file_count} 个匹配文件，可能不全面\n📌 建议：调整搜索模式以覆盖更多"

    # ── git 评估 ──
    if name == "git":
        if "fatal" in text.lower() or "error" in text.lower():
            return "[评估] ⚠️ Git 操作异常\n📌 建议：检查仓库状态和配置"
        return "[评估] ✅ Git 操作成功"

    # 通用评估
    if text_len == 0:
        return "[评估] ⚠️ 工具返回结果为空\n📌 建议：检查输入参数是否正确"
    return "[评估] ✅ 工具执行成功\n📌 建议：结果可用，继续下一步"


# ═══════════════════════════════════════════════════════════════════
# 工具结果格式化
# ═══════════════════════════════════════════════════════════════════


def _join_content_list(content: Any) -> Any:
    """LLM 消息形态的 content 列表 → 可读文本 (join text 字段), 非列表原样返回。

    handler 规范 payload {"content":[{"type":"text","text":...}]} 经剥壳后 raw
    常是 content 列表本身 — str(list) 字面 dump 会污染 LLM message。这里展开 text。
    """
    if not isinstance(content, list) or not content:
        return content
    parts = []
    for item in content:
        if isinstance(item, dict):
            t = item.get("text")
            parts.append(
                t
                if isinstance(t, str)
                else json.dumps(t, ensure_ascii=False, default=str)
            )
        else:
            parts.append(str(item))
    joined = "\n".join(p for p in parts if p)
    return joined if joined else content


def _structured_task_footer(
    result: Any, max_items: int = 6, item_cap: int = 160
) -> str:
    """task/orchestrate 结果的「结构化交接」脚注 —— 不参与截断, 永远附在正文之后。

    2026-10-29 P0 (12:21 事故 3dc8de08 根因): 失败分支正文走"头 70% + 尾 20%"截断,
    `<subagent_handoff>`/`<cognitive_handoff>` 落在中段会被吃掉, 主代理于是既拿不到
    session_id (钥匙) 也拿不到 known/open (认知), 只能"重派"或"全量重读"。
    修法: 结构化字段单独成段, 在截断**之后**追加, 格式化器怎么截都不伤关键信息。
    非 task 形状的 dict (没有 sid/handoff/读写) → 返回 "" (零回归)。
    """
    if not isinstance(result, dict):
        return ""
    handoff = result.get("handoff")
    h = handoff if isinstance(handoff, dict) else {}
    sid = str(result.get("session_id") or h.get("session_id") or "")
    state = str(result.get("state") or h.get("state") or "")
    did_read = result.get("did_read") or h.get("did_read") or []
    did_write = result.get("did_write") or h.get("did_write") or []
    if not isinstance(did_read, (list, tuple)):
        did_read = []
    if not isinstance(did_write, (list, tuple)):
        did_write = []
    if not (sid or h or did_read or did_write):
        return ""

    bits = []
    if state:
        bits.append(f"state={state}")
    if sid:
        bits.append(f"session_id={sid}")
    bits.append(f"已读{len(did_read)} 已写{len(did_write)}")
    lines = ["[结构化交接] " + " · ".join(bits)]

    def _sec(tag: str, label: str) -> None:
        vals = [
            str(x).strip()[:item_cap] for x in (h.get(tag) or []) if str(x).strip()
        ][:max_items]
        if not vals:
            return
        lines.append(f"{label}:")
        lines.extend(f"  - {v}" for v in vals)

    _sec("known", "handoff.known（子代理已确认的结论）")
    _sec("open", "handoff.open（未竟部分）")
    _sec("next", "handoff.next（建议下一步）")
    if sid:
        lines.append(f'过程细节: read_agent_history(session_id="{sid}")')
    return "\n\n" + "\n".join(lines)


def format_tool_result(
    name: str,
    result: Any,
    success: bool,
    arguments: Dict,
    max_content: int = 2500,
) -> str:
    """将工具结果格式化为 LLM 可读的结构化文本，质量评估在最前面

    格式:
      成功: [tool_name] OK\n{评估(含建议)}\n\n---\n{结果摘要}
      失败: [tool_name] FAIL\n错误: {error}\n建议: {suggestion}

    max_content: 单个结果最大字符数。默认 2500 服务 LLM 上下文；SQLite
    归档传 65000，让 DB 的 messages.content 保留接近原文的正文（DB 自身
    在 65535 处截断）。**不要**把大值用于拼 LLM 消息。

    2026-11-04: read_file 单独放宽到 50000 —— 行数优先读全后, 旧 2500 字砍
    会让"一次读全"的 763 行 README 又被撕成头70%+尾20% (中间段落丢失 → 逼 LLM
    逐页翻重读)。read_file 是**唯一**给读文件全文用的工具, 放宽上限配合
    _MAX_READ_LINES_PER_CALL 行数控制, 让长文档一次读完。其它工具仍 2500。

    2026-11-26 (v2_result 根因): execute_shell/execute_python 走动态限额
    (dynamic_output_limit)。旧固定 2500 会把 grep/sed 查代码的**中段上下文**
    剪掉 → LLM 以为没找到 → 换写法重跑 → 反复勘察却不动手 (355 次 execute_shell
    中大量同意图换写法重跑)。现在: 自收敛命令(tail/wc/ls)低档、普通命令中档、
    需要大段上下文(sed 区间/grep -A/-B/cat/跑脚本/测试)高档 50000, 一次看全。
    """
    if max_content == 2500 and name == "read_file":
        MAX_CONTENT = 50000
    elif max_content == 2500 and name in (
        "execute_shell",
        "execute_python",
        "bash",
        "shell",
        "sh",
    ):
        # 动态输出限额 —— 从 arguments 里提命令文本（execute_shell 用 command / execute_python 用 code）
        from core.multi_agent_v2.tools.tool_result import dynamic_output_limit

        MAX_CONTENT = dynamic_output_limit(name, extract_command(arguments))
    else:
        MAX_CONTENT = int(max_content or 0)  # 0/负数 = 不截断

    if success:
        # 提取结果内容
        raw = result
        if isinstance(raw, dict):
            # 2026-10-16 根因修复: 工具规范返回 {"result": {"content":[...]}} 双层壳,
            # 旧代码取到 "content" key 值 = [{...}] list → str() 字面 dump 进 LLM message。
            # 先递归剥 "result" 壳, 再取 payload。
            while isinstance(raw, dict) and "result" in raw:
                nxt = raw["result"]
                if isinstance(nxt, (dict, list, str)):
                    raw = nxt
                    if isinstance(raw, dict) and (
                        "content" in raw
                        or "data" in raw
                        or "error" in raw
                        or "text" in raw
                        or "output" in raw
                    ):
                        break
            # 优先取 content / text / output / data 字段 (双层壳已剥, 剩单层 payload 或 str/list)
            if isinstance(raw, dict):
                for key in ("content", "text", "output", "data"):
                    if key in raw:
                        raw = raw[key]
                        break
                else:
                    raw = json.dumps(raw, ensure_ascii=False, default=str)
            # content 列表 → 展开 text 字段 (LLM message 原文, 不再 str(list) dump)
            raw = _join_content_list(raw)
            if not isinstance(raw, str):
                raw = json.dumps(raw, ensure_ascii=False, default=str)

        text = str(raw).strip()

        # 修复: 编辑类工具返回 {data, diff}，diff（新增 + / 删除 -）单独字段，
        # 之前只取了 data("编辑成功:x处") 就 break，diff 没进 LLM 文本 → LLM 看不到改动。
        # 现在把 diff 一并拼进文本，让 LLM 明确看到加了什么/删了什么。
        if isinstance(result, dict) and "diff" in result:
            diff = str(result.get("diff", "")).strip()
            if diff:
                text = f"{text}\n\n--- 变更内容 (新增前 + / 删除前 -) ---\n{diff}"

        if MAX_CONTENT > 0 and len(text) > MAX_CONTENT:
            # 智能截断：保留头尾，中间省略
            head = text[: int(MAX_CONTENT * 0.7)]
            tail = text[-int(MAX_CONTENT * 0.2) :]
            text = f"{head}\n\n... [省略 {len(text) - MAX_CONTENT} 字符] ...\n\n{tail}"

        if not text or text == "None" or text == "(无输出)":
            text = "(无输出)"

        # 质量评估（放在结果前面，LLM 第一时间看到）
        evaluation = evaluate_tool_result(name, text, success, arguments)
        if evaluation:
            return f"[{name}] OK\n{evaluation}\n\n---\n{text}"
        return f"[{name}] OK\n{text}"

    else:
        # 失败 — 提取错误 + 给建议
        error_text = ""
        if isinstance(result, dict):
            # 优先级: 顶层 error → data → 嵌套 result.error → result 本身
            error_text = (
                result.get("error", "")
                or result.get("data", "")
                or (result.get("result", {}) or {}).get("error", "")
                or str(result.get("result", ""))[:300]
            )
            # 2026-10-29 (9c9154f5 / c2d60d5c 真机): task/orchestrate 失败的结构化
            # 载荷在 `output` 字段 (XML: <summary> 结论 + <task_result> +
            # <subagent_handoff> 断点), 旧代码这里直接掉到 dict-repr 兜底 →
            # did_read/did_write 路径、session_id、fallback_hint 全被撕掉,
            # 主代理只能瞎猜。现取 output 全文, 下方统一走"保头尾"截断
            # (结论在头, handoff 在尾, 两头都活)。
            if not error_text:
                _out = result.get("output")
                if isinstance(_out, str) and _out.strip():
                    error_text = _out
                else:
                    error_text = (
                        str(result.get("content", ""))[:300] or str(result)[:300]
                    )

        # 长 error 保头尾截断 (与成功分支同款: 头 70% + 尾 20%)。
        # MAX_CONTENT=0/负数 = 不截断 (DB 归档等调用方传大值, 此处 0 时跳过)。
        if MAX_CONTENT > 0 and len(error_text) > MAX_CONTENT:
            _head = error_text[: int(MAX_CONTENT * 0.7)]
            _tail = error_text[-int(MAX_CONTENT * 0.2) :]
            error_text = f"{_head}\n\n... [省略 {len(error_text) - MAX_CONTENT} 字符] ...\n\n{_tail}"

        suggestion = get_error_suggestion(error_text)

        # 2026-10-29 P0: 结构化交接字段逃逸截断 (见 _structured_task_footer 文档)
        _sf = _structured_task_footer(result)

        # 保留原始参数摘要（帮助 LLM 理解上下文）
        args_summary = ""
        if arguments:
            args_str = json.dumps(arguments, ensure_ascii=False, default=str)
            if len(args_str) > 200:
                args_str = args_str[:200] + "..."
            args_summary = f"\n参数: {args_str}"

        return (
            f"[{name}] FAIL\n错误: {error_text}{_sf}\n建议: {suggestion}{args_summary}"
        )
