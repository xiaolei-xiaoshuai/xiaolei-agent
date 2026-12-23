"""外层循环命令处理器 — /goal（含 /goal add 追加子命令）。

根因：
  CLI 已在 `cli/command_parser.py` 注册了 `CommandType.LOOP` / `CommandType.ADD`
  并把 `/goal` 加入 COMMAND_MAP 与 `_nl_commands`（任务/条件全文作 action；
  顶层 /add 于 2026-11-22 退役，追加走 /goal add 子命令，由 handle_loop 路由），
  但缺少对应的处理器，导致输入这两条命令时要么落进 `smart_request` 兜底静默 no-op，
  要么命中 handler_map 缺项而被忽略，外层循环功能形同虚设。

修法：
  提供 `handle_loop` / `handle_add` 两个 async 处理器，按约定接口操作
  `core.multi_agent_v2.agents.loop_manager.LoopManager`，并把实例挂到
  `cli.loop_manager`，持久化 `kind="outer_loop"` 的账本条目；
  输出沿用 `cli.colors.print_info / print_success / print_warning / print_error`
  与现有 handler 一致。

/goal 语义（2026-11-22 由 /loop 改名，对齐 Claude Code /goal 条件达成型语义）：
  - 无子命令 `/goal 「任务」「条件」`：解析任务与条件（支持「」/引号包裹，
    或空格分两段：第一段任务、第二段条件），新建 LoopManager、start_loop、
    挂 cli.loop_manager、persist。
  - `/goal status`：显示当前循环进度（已做/总任务、条件满足情况、轮次、exit_reason）。
  - `/goal stop`：强制终止当前循环，exit_reason="user_stopped"。

/goal add 语义（2026-11-22 顶层 /add 退役，追加走 /goal add，不留 /add）：
  - `/goal add 「任务」 / 「条件」`：由 handle_loop 路由进 handle_add；斜杠分隔，
    左任务右条件；只写一段时默认当任务。
    追加到当前 LoopManager 并 persist；追加后若还有未完成任务/未满足条件
    （例如往已完成的循环里加东西），重置终态、扩迭代预算并重新驱动循环，
    让「追加 → 验收审查 → 修文件」闭环（2026-11-21 死穴修复）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from types import SimpleNamespace
from typing import Optional, Tuple

from cli.colors import print_error, print_info, print_success, print_warning

from core.memory.loop_continuation import list_loops, load_loop_state
from core.multi_agent_v2.agents.loop_manager import (
    LoopManager,
    _loop_budget_cap,
    _loop_wall_cap_s,
)
from core.multi_agent_v2.agents.react_core import (
    _quality_gate_enabled,
    run_react,
)
from core.multi_agent_v2.agents.verify_claim import verification_issue

__all__ = ["handle_loop", "handle_add", "try_resume_pending_loop"]

logger = logging.getLogger(__name__)

_BRACKET_RE = re.compile(r"「([^」]*)」")
_QUOTE_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'')

# 工具返回文案里的路径提取（验收证据面 F3）：
# - write_file 的「✅ 已写入文件: <path> (N 字节)」；
# - edit_file 的「✅ 编辑完成: <path>（+N 行）」（全角（）/半角()、空格边界）。
_WRITE_PATH_RE = re.compile(r"已写入文件:\s*([^\s(（]+)")
_EDIT_PATH_RE = re.compile(r"编辑完成:\s*([^\s(（]+)")

# /goal add 尾部 "@N" 阶段标记：如「写测试文件 @2」表示该任务属于第 2 阶段。
# 不带 @N 时 stage=None，add_task 将使用当前阶段 current_stage。
_STAGE_SUFFIX_RE = re.compile(r"\s+@(\d+)\s*$")


def _extract_stage(text: str) -> Tuple[str, Optional[int]]:
    """从文本尾部提取 @N 阶段标记。

    返回 (去掉标记后的任务文本, stage 或 None)。None 表示不指定阶段，
    由 add_task 默认当前阶段。
    """
    m = _STAGE_SUFFIX_RE.search(text or "")
    if m:
        return text[:m.start()].strip(), int(m.group(1))
    return text, None


def _llm_stages_enabled() -> bool:
    """LLM 自动识别阶段开关；默认开，XIAOLEI_LOOP_LLM_STAGES=0 回滚到单任务。"""
    raw = os.environ.get("XIAOLEI_LOOP_LLM_STAGES", "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


_LLM_STAGE_PROMPT = (
    "你是任务规划专家。判断下面的任务是否包含「按先后顺序执行」的多个阶段"
    "（例如「阶段1做A；阶段2做B；阶段3做C」、「先X再Y最后Z」、「第一步…第二步…」）。\n"
    "如果包含，**按原顺序**拆成若干阶段；每个阶段是一段可直接执行的任务描述，"
    "保留该阶段原有的细节和交付物。\n"
    "如果任务没有明确的先后阶段（只是一件独立的事），返回只含 1 个元素的数组。\n"
    "不要新增任务里没提到的阶段，不要把一件事拆碎。\n\n"
    "只输出 JSON 数组，不要解释、不要 ``` 围栏：\n"
    '[{{"stage": 1, "task": "第1阶段完整任务描述"}}, {{"stage": 2, "task": "第2阶段完整任务描述"}}]\n\n'
    "任务：{task}\n"
)


async def _llm_split_stages(task_text: str) -> Optional[list]:
    """让 LLM 从自然语言任务里识别阶段，返回 [{stage:int, task:str}, ...]。

    - 失败 / 超时 / router 不可用 / 解析失败 → None（调用方回退单任务）。
    - 只有 1 个阶段 → None（无需拆分，回退单任务）。
    - 至少 2 个阶段 → 返回按 stage 升序排列的列表。
    永不抛。
    """
    if not _llm_stages_enabled():
        return None
    try:
        from core.engine.llm_backend import get_llm_router

        router = get_llm_router()
        if not router or not router.is_available():
            return None
        prompt = _LLM_STAGE_PROMPT.format(task=str(task_text)[:2000])
        resp = await asyncio.wait_for(
            router.chat([{"role": "user", "content": prompt}], temperature=0, max_tokens=1200),
            timeout=15.0,
        )
        body = resp.content if hasattr(resp, "content") else resp
        raw = str(body or "").strip()
        if not raw:
            return None
        m = re.search(r"\[.*\]", raw, re.DOTALL)
        data = json.loads(m.group(0) if m else raw)
        if not isinstance(data, list):
            return None
        stages = []
        for item in data:
            if not isinstance(item, dict):
                continue
            task = str(item.get("task", "") or "").strip()
            if not task:
                continue
            try:
                stage = int(item.get("stage", len(stages) + 1))
            except (TypeError, ValueError):
                stage = len(stages) + 1
            if stage < 1:
                stage = len(stages) + 1
            stages.append({"stage": stage, "task": task[:2000]})
        if len(stages) < 2:
            return None
        stages.sort(key=lambda s: s["stage"])
        return stages
    except Exception:
        return None

# 验收审查时喂给 LLM 验收员的交付物内容上限（字符）。
_ACCEPTANCE_CONTENT_CAP = 6000


def _strip_wraps(text: str) -> str:
    """剥掉「」与引号包裹，保留内文。"""
    s = (text or "").strip()
    s = _BRACKET_RE.sub(r"\1", s)
    s = _QUOTE_RE.sub(lambda m: m.group(1) or m.group(2), s)
    return s.strip()


def _extract_segments(text: str) -> list:
    """按序提取「…」或 "…"/'…' 里的片段。"""
    segs = [m.group(1) for m in _BRACKET_RE.finditer(text or "")]
    if not segs:
        segs = [m.group(1) or m.group(2) for m in _QUOTE_RE.finditer(text or "")]
    return segs


def _split_task_condition(text: str) -> Tuple[str, str]:
    """解析 /goal 无子命令时的任务与条件。

    优先两段「…」/引号；其次按空格分两段（第一段任务、第二段条件）；
    只有一段时当任务，条件为空。
    """
    text = (text or "").strip()
    if not text:
        return "", ""
    segs = _extract_segments(text)
    if len(segs) >= 2:
        return segs[0], segs[1]
    if len(segs) == 1:
        return segs[0], ""
    parts = text.split(None, 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return text, ""


def _make_mini_ctx(result: dict, task_desc: str) -> SimpleNamespace:
    """构造 verify_claim 所需的最小 ctx-like 对象。

    从 run_react 的返回字典里提取 tool_results / final_answer，任务描述
    取当前检查的条件文本。缺失属性给 None，verify_claim 内部均通过
    getattr(..., default) 安全访问，不会因缺属性而抛异常。
    """
    return SimpleNamespace(
        tool_results=list(result.get("tool_results", []) or []),
        task_description=task_desc or "",
        final_answer=str(result.get("answer", "") or ""),
        _written_files=None,
        task_progress=None,
    )


def _extract_written_files(tool_results: list) -> list:
    """从 tool_results 中提取成功写入/编辑的文件路径。

    tool_results 条目有两种形状：
    - 新格式: {"tool_call": ..., "success": True, "result": {"ok": True, "data": "✅ 已写入文件: ..."}}
    - 旧格式: {"ok": True, "data": "✅ 已写入文件: ..."}
    通过 success 字段判断是否成功，再从 result.data / data 中提取路径。

    同时认 edit_file 的「✅ 编辑完成: <path>（+N 行）」文案（F3：纯
    edit_file 任务——给现有文件补段——旧实现提取不到任何路径，验收审查
    拿不到文件正文）。同一文件被 write 又 edit 时去重（保持首次出现顺序）。
    """
    paths: list = []
    for r in tool_results or []:
        if not isinstance(r, dict):
            continue
        if not r.get("success") and not r.get("ok"):
            continue
        result = r.get("result")
        if isinstance(result, dict):
            data = result.get("data", "") or ""
        else:
            # 旧形状：条目顶层直接挂 ok/data（没有 result 键）。
            data = r.get("data", "") or ""
        for m in list(_WRITE_PATH_RE.finditer(data)) + list(_EDIT_PATH_RE.finditer(data)):
            p = m.group(1)
            if p not in paths:
                paths.append(p)
    return paths


def _has_urls_in_files(file_paths: list) -> bool:
    """检查任一文件是否包含 http/https 链接。"""
    url_re = re.compile(r"https?://[^\s\"'<>]+")
    for path in file_paths:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                if url_re.search(f.read()):
                    return True
        except Exception:
            continue
    return False


def _condition_evidence_met(condition_desc: str, tool_results: list):
    """按条件关键词检查交付物证据是否齐全。

    返回 True 表示证据明确满足，False 表示证据缺失，None 表示
    无法通过证据判断（回退 verification_issue 的结果）。

    当前支持的关键词：
    - 链接 / 网页链接 / 网址 / url：任一已写入文件含 http/https 链接
    - 文件存在 / 已创建文件 / 文件已写入：任一文件写入成功
    """
    desc = (condition_desc or "").lower()
    written = _extract_written_files(tool_results)

    if any(k in desc for k in ("链接", "网页链接", "网址", "url")):
        return _has_urls_in_files(written)

    if any(k in desc for k in ("文件存在", "已创建文件", "文件已写入")):
        return len(written) > 0

    return None


# ⑩ 条件目标文件 token：条件里点名的、可盘上现读的具名文件路径。
# 只认 ~/... 或 /abs/...（带目录特征、可 expanduser 落盘的明确路径）；
# 不把正文里的 3.14 / 50% / 裸相对 src/app.py 之类误判成文件（宁缺勿误杀，
# 抽不到就不启用「盘上现读」判定、维持旧口径）。
# 前导 lookbehind (?<![\w./~-])：路径起点必须落在「串首 / 空白 / 非词字符」，
# 否则 src/app.py 里那个夹在中间的 / 会被当成绝对路径 /app.py 抽出来（误判）。
_TARGET_FILE_RE = re.compile(r"(?<![\w./~-])(?:~/|/)(?:[\w.@-]+/)*[\w.@-]+\.\w{1,6}(?![\w.])")


def _condition_target_file(condition_desc: str) -> Optional[str]:
    """从条件文本抽「目标文件」路径 token（发现⑩）。

    条件是「某具体文件 含/存在/已写入 …」这类时返回该文件的明确路径
    （~/... 或 /abs/...）；条件不指向具名文件（纯链接/质量/数字）时返回
    None。抽不到即不启用「盘上现读」判定，维持旧口径避免误伤。
    """
    m = _TARGET_FILE_RE.search(str(condition_desc or ""))
    return m.group(0) if m else None


def _read_target_file(path: str) -> Tuple[Optional[str], bool]:
    """expanduser 后盘上现读目标文件真身（发现⑩）。

    返回 (content, exists)。文件不存在 / 读失败 → (None, False)；IO 不抛
    （外层循环不因 IO 中断，读不到就当「盘上没有」→ 条件未满足）。
    """
    p = os.path.expanduser(str(path or "").strip())
    try:
        if not os.path.isfile(p):
            return None, False
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return f.read(), True
    except Exception:
        return None, False


def _trim_head_tail(text: str, room: int) -> str:
    """把 text 压进 room 字符额度（F2：单文件超长时保留首段 + 尾段）。

    旧实现从头部硬截断，单文件超限时尾部（缺陷常在后半）被整段切掉。
    现按「首段一半额度 + 尾段另一半」保留，中间插 `…(中段省略 N 字)…`
    标记；省略标记自身也占额度，超出的部分从首/尾对称裁掉并重算 N。
    短于额度的文件原样返回。返回值长度保证 ≤ room。
    """
    if room <= 0:
        return ""
    if len(text) <= room:
        return text
    head_budget = room // 2
    tail_budget = room - head_budget
    head = text[:head_budget]
    tail = text[-tail_budget:]
    omitted = len(text) - len(head) - len(tail)
    out = f"{head}…(中段省略 {omitted} 字)…{tail}"
    over = len(out) - room
    if over > 0:
        # 标记自身也占额度：从首段尾、尾段头各裁掉一半超额，再重算省略字数。
        # 注意：尾段取的是 text 的末尾，裁时必须丢「尾段的前面」（靠近中段
        # 一侧），保住 text 的最后一部分。
        cut_head = over // 2
        cut_tail = over - cut_head
        head = head[: max(0, len(head) - cut_head)]
        tail = tail[cut_tail:] if cut_tail < len(tail) else ""
        omitted = len(text) - len(head) - len(tail)
        out = f"{head}…(中段省略 {omitted} 字)…{tail}"
    return out[:room]


def _read_deliverable_content(file_paths: list, final_answer: str) -> str:
    """拼出喂给验收审查员的交付物内容：各写入文件正文 + 最终答复。

    单文件/总长超限截断，避免大 HTML 把 prompt 撑爆；单文件超过可用
    额度时保留首段 + 尾段（见 _trim_head_tail），缺陷常在文件后半。
    读不到文件不抛——验收审查不该因 IO 中断外层循环，缺内容时验收员
    只能看到 final_answer。
    """
    parts: list = []
    total = 0
    for path in file_paths:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception:
            continue
        if total >= _ACCEPTANCE_CONTENT_CAP:
            break
        header = f"📄 {path}\n"
        # 文件头也占额度：不扣的话末尾的尾部标记会被总长 slice 切掉。
        if total + len(header) >= _ACCEPTANCE_CONTENT_CAP:
            break
        room = _ACCEPTANCE_CONTENT_CAP - total - len(header)
        trimmed = _trim_head_tail(text, room)
        parts.append(header + trimmed)
        total += len(header) + len(trimmed)
    if final_answer:
        parts.append(f"【最终答复】\n{final_answer[:500]}")
    return "\n\n".join(parts)[:_ACCEPTANCE_CONTENT_CAP]


async def _acceptance_review(condition_desc: str, content: str) -> Optional[bool]:
    """条件级验收审查：让 LLM 验收员判「这条验收条件是否被交付物真的满足」。

    返回 True = 判 PASS；False = 判 FAIL（缺了什么/不对）；None = 判不了
    （验收门关闭 / router 不可用 / 交付物内容为空 / 回复无明确关键字）——
    调用方对 None 走「判不了就放行」的旧口径（宁缺勿误杀），只有显式 FAIL
    才保持未满足。分类为关键字归一（先 lower，FAIL 优先：PASS/FAIL 同现按
    False），口语化通过（「应该是 PASS」等）不再误判 FAIL（2026-11-22）。

    只用于 `_condition_evidence_met` 判不了的具体条件（链接/文件存在等
    关键词证据已能确定性判定的，不进这条 LLM 路径，省调用）。
    """
    if not _quality_gate_enabled():
        return None
    content = (content or "").strip()
    if not content:
        return None
    try:
        from core.engine.llm_backend import get_llm_router

        router = get_llm_router()
        if not router or not router.is_available():
            return None
        prompt = (
            "你是交付物验收审查员。判断下面这条【验收条件】是否被【交付物内容】"
            "真的满足。只依据交付物实际出现的字面内容判断，不要臆测未写出的东西；"
            "条件点名的要素确实存在 → PASS，缺失/不符 → FAIL: 一句话说明缺了什么。\n"
            "只回一行：`PASS` 或 `FAIL: 一句话理由`\n\n"
            f"<验收条件>\n{str(condition_desc)[:300]}\n</验收条件>\n\n"
            f"<交付物内容>\n{content}\n</交付物内容>"
        )
        resp = await asyncio.wait_for(
            router.chat([{"role": "user", "content": prompt}], temperature=0, max_tokens=80),
            timeout=10.0,
        )
        body = resp
        if hasattr(resp, "content"):
            body = resp.content
        result = str(body or "").strip()
        # 2026-11-22 修：验收员输出归一化关键字三态分类（FAIL 优先）。
        # 旧口径是「startswith PASS → True；其余非空一律 False」—— 口语化的
        # 「应该是 PASS」「基本满足，PASS」全被误判 FAIL，触发外层循环全量重做。
        # 现按关键字归一：FAIL 语义命中（或 PASS/FAIL 同现）→ False；
        # 仅 PASS 语义 → True；无明确关键字 → None（判不了放行，宁缺勿误杀）。
        low = result.lower()
        has_fail = any(k in low for k in (
            "fail", "未通过", "不通过", "不满足", "没有满足", "未满足"))
        has_pass = any(k in low for k in ("pass", "通过", "满足", "已完成"))
        if has_fail:  # PASS/FAIL 同现按 FAIL 优先（防误判为通过）
            logger.info("外层循环验收审查未通过（条件=%s…）: %s",
                        str(condition_desc)[:30], result[:80])
            return False
        if has_pass:
            return True
        logger.info("外层循环验收审查判不了，按旧口径放行（条件=%s…）: %s",
                    str(condition_desc)[:30], result[:80])
        return None
    except Exception:
        # 验收审查失败不应中断外层循环：判不了 → 放行（None），不误杀
        # （超时 / router 异常 / 判不了均走这条独立日志，与「判了 FAIL」区分开）。
        logger.info("外层循环验收审查异常，判不了按旧口径放行（条件=%s…）",
                    str(condition_desc)[:30])
        return None


def _print_loop_summary(lm, tool_results: list) -> None:
    """打印外层循环结束后的详细摘要（任务/条件/交付文件/exit_reason/阶段）。"""
    print_success("━" * 58)
    print_success("外层循环执行摘要")
    print_success("━" * 58)
    print_info(f"  exit_reason: {lm.exit_reason or '—'}")
    print_info(f"  轮次: {lm.iteration} / {lm.max_iterations}")

    # 阶段信息（stage allocation）
    st = lm.get_status()
    cur_stage = st.get("current_stage", 1)
    completed = st.get("completed_stages", [])
    total = st.get("total_stages", 1)
    print_info(
        f"  阶段: {cur_stage}/{total}  "
        f"(已完成 {', '.join(str(s) for s in completed) or '—'})"
    )
    sr_all = getattr(lm, "stage_results", {}) or {}
    if sr_all:
        print_info("  阶段产出:")
        for s in sorted(sr_all):
            sr = sr_all[s]
            wf = sr.get("written_files") or []
            fa = (sr.get("final_answer") or "").strip()
            line = f"    Stage {s}: {len(sr.get('tasks') or [])} 个任务"
            if wf:
                line += f", 写入 {len(wf)} 个文件"
            if fa:
                line += f", 最终答复: {fa[:80]}"
            print_info(line)

    tasks_done = sum(1 for t in lm.tasks if t.get("done"))
    tasks_total = len(lm.tasks)
    print_info(f"  任务: {tasks_done}/{tasks_total} 已完成")
    for t in lm.tasks:
        status = "✅" if t.get("done") else "❌"
        print_info(f"    {status} {t.get('desc', '')}")

    conditions_sat = sum(1 for c in lm.conditions if c.get("satisfied"))
    conditions_total = len(lm.conditions)
    print_info(f"  条件: {conditions_sat}/{conditions_total} 已满足")
    for c in lm.conditions:
        status = "✅" if c.get("satisfied") else "❌"
        print_info(f"    {status} {c.get('desc', '')}")

    written = _extract_written_files(tool_results or [])
    if written:
        print_info(f"  交付文件 ({len(written)} 个):")
        for p in written:
            print_info(f"    📄 {p}")

    print_success("━" * 58)


def _resolve_loop_manager(cli, loop_id_prefix: str = "") -> Optional[LoopManager]:
    """获取当前的 LoopManager。

    优先使用内存中的 `cli.loop_manager`；若传入 loop_id_prefix，则在全部
    循环里按前缀精确定位并加载该循环（前缀歧义或未命中返回 None，由调用方
    提示用户更精确，避免跨进程误拿 list_loops()[0] 导致串门）；
    否则从 JSONL 账本恢复最近一条外层循环状态（向后兼容，跨 `cli.py`
    独立调用时 /goal status / stop / add 仍可用）。
    """
    lm = getattr(cli, "loop_manager", None)
    if lm is not None and getattr(lm, "loop_id", None) is not None:
        return lm

    user_id = getattr(cli, "user_id", "default_user")
    loops = list_loops(user_id)
    if not loops:
        return None

    if loop_id_prefix:
        matches = [e for e in loops if str(e.get("loop_id", "")).startswith(loop_id_prefix)]
        if len(matches) != 1:
            return None
        state = load_loop_state(matches[0]["loop_id"], user_id)
    else:
        latest = loops[0]  # list_loops 已按 saved_at 降序
        state = load_loop_state(latest["loop_id"], user_id)

    if state is None:
        return None

    lm = LoopManager(user_id, state["session_id"])
    # 集中还原全部字段（含 _stuck / watch）——旧版逐字段赋值会丢 _stuck，
    # 导致跨进程恢复后卡死计数清零、同一任务反复重试不被拦。
    # （工具面瘦身批 31c727fb 曾误回退为逐字段赋值 + 丢 loop_id_prefix 参数，
    # 2026-11-28 恢复：F9c-lite loop_id 选择与 _stuck/watch 保全是既有守卫
    # test_regress_goal_command_rename 钉住的行为。）
    lm.restore_from_state(state)
    cli.loop_manager = lm
    return lm


def _parse_add_action(text: str) -> Tuple[str, str, Optional[int]]:
    """解析 /goal add 动作文本 -> (task, condition, stage)。

    「…」片段优先：先按「」/引号切出段落，≥2 段时左任务右条件，
    1 段时当任务；只有无包裹段时才按第一个斜杠切（保留旧语义）。
    尾部 "@N" 表示任务所属阶段（如 "写测试 @2" → task="写测试", stage=2）。
    不带 @N 时 stage=None，add_task 将使用当前阶段。
    （F9a 修复，工具面瘦身批 31c727fb 曾误回退为纯斜杠切，2026-11-28 恢复。）
    """
    text = (text or "").strip()
    if not text:
        return "", "", None
    segs = _extract_segments(text)
    if len(segs) >= 2:
        task, stage = _extract_stage(segs[0])
        return task, segs[1], stage
    if len(segs) == 1:
        task, stage = _extract_stage(segs[0])
        return task, "", stage
    # 无包裹段：保留旧语义，按第一个斜杠切任务/条件
    if "/" in text:
        left, _, right = text.partition("/")
        task, stage = _extract_stage(_strip_wraps(left))
        return task, _strip_wraps(right), stage
    task, stage = _extract_stage(_strip_wraps(text))
    return task, "", stage


def _build_run_react_fn(cli):
    """构造 run_react_fn(task_desc) -> dict，供 LoopManager.run_iteration 调用。

    包装 run_react，注入 CLI 的 user_id / session_id；单个任务失败时吞掉异常
    并返回 success=False，使失败任务下一轮会被重试，不中断整条外层循环。

    会累积所有轮次的 `tool_results` 到 `run_react_fn._accumulated_tool_results`，
    供 `_run_loop_iterations` 的条件证据检查使用（因为 `run_iteration` 的返回
    里不包含历史轮次的 tool_results）。
    """
    user_id = getattr(cli, "user_id", "default_user")
    session_id = getattr(cli, "session_id", "unknown")
    accumulated_tool_results: list = []

    async def run_react_fn(task_desc: str) -> dict:
        try:
            result = await run_react(
                task_description=task_desc,
                user_id=user_id,
                session_id=session_id,
                # 2026-11-29: 外层循环是批处理，短任务文案不是闲聊 ——
                # 豁免 P0 trivial 短路（现场 0d47ab51：28 字任务被短成 1 轮
                # 1 步、执行工具全没收，「执行能力极低」）。
                trivial_exempt=True,
            )
            if isinstance(result, dict):
                accumulated_tool_results.extend(result.get("tool_results", []) or [])
                return result
            return {"success": bool(result), "answer": str(result)}
        except Exception as e:
            logger.error("外层循环任务执行失败: %s — %s", task_desc[:80], e)
            return {"success": False, "error": str(e), "answer": ""}

    run_react_fn._accumulated_tool_results = accumulated_tool_results
    return run_react_fn


def _get_or_build_run_react_fn(cli):
    """取（或首次构造）缓存的 run_react_fn，跨事件重入复用同一实例。

    证据累积在 fn._accumulated_tool_results（见 _build_run_react_fn），事件
    触发/启动续接必须复用同一实例，否则每轮证据池清零 → 条件误判不满足。
    （工具面瘦身批 31c727fb 曾整体删掉本函数与 run_loop_once，
    2026-11-28 恢复：cli/loop_trigger.py 依赖 run_loop_once 生产导入。）
    """
    cached = getattr(cli, "_loop_run_react_fn", None)
    if cached is None:
        cached = _build_run_react_fn(cli)
        cli._loop_run_react_fn = cached
    return cached


def _tick_skip_waiting() -> bool:
    """2026-11-29: waiting_for_user 的 tick 是否跳过驱动（单一读法）。

    默认开（waiting 循环 tick 直接跳过，不烧 LLM 撞同一堵墙）；
    "0"/"off" = 关（回滚旧行为：tick 照驱动、再撞墙再暂停）。
    """
    raw = (os.environ.get("XIAOLEI_LOOP_TICK_SKIP_WAITING") or "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


async def run_loop_once(cli, lm=None, run_react_fn=None) -> dict:
    """跑一轮外循环（启动续接 / 事件触发的共用入口）。

    不新建 loop_id；无 lm 时从账本恢复一个 pending 循环。成功与否都返回
    本轮状态 dict，调用方据此决定是否继续等待下一个事件。

    2026-11-29 waiting_for_user tick 跳过（env 门控）：pending 循环正停在
    「等用户操作」（exit_reason=waiting_for_user，done 仍 False）时，无人值守
    tick 再驱动只会撞同一堵墙、再暂停一遍（白烧一轮 LLM）。默认直接跳过、
    不打 LLM；用户完成操作后走 D 组「继续」回复通道（try_resume_pending_loop）
    或 /goal add 重驱。XIAOLEI_LOOP_TICK_SKIP_WAITING=0/off → 旧行为照驱动。
    """
    if lm is None:
        lm = _resolve_loop_manager(cli)
    if lm is None or lm.loop_id is None:
        return {"ran": False, "reason": "no_pending_loop"}
    if (
        not lm.done
        and str(lm.exit_reason or "") == "waiting_for_user"
        and _tick_skip_waiting()
    ):
        print_info(
            "⏸ 外层循环正等你操作（waiting_for_user），tick 跳过本轮不烧 LLM；"
            "你完成操作后说「继续」或 /goal add 即可重新驱动。"
        )
        return {"ran": False, "reason": "waiting_for_user", "loop_id": lm.loop_id}
    if run_react_fn is None:
        run_react_fn = _get_or_build_run_react_fn(cli)
    # 保证 while 进得去：single_iteration 一轮，max_iterations 不能小于当前轮+1
    cap = _loop_budget_cap()
    target = lm.iteration + 1
    if cap > 0:
        target = min(target, cap)
    lm.max_iterations = max(lm.max_iterations, target)
    await _run_loop_iterations(cli, lm, run_react_fn, single_iteration=True)
    return {
        "ran": True,
        "loop_id": lm.loop_id,
        "iteration": lm.iteration,
        "done": bool(lm.done),
        "exit_reason": lm.exit_reason,
    }


async def _run_loop_iterations(cli, lm, run_react_fn, *, single_iteration: bool = False) -> None:
    """自动运行外层循环迭代，直至全部完成或达到 max_iterations。

    每轮为每个 pending（未 done）任务启动一次内层 ReAct（通过 run_react_fn
    调用 run_react），轮末对尚未满足的条件用 verify_claim 做验证证据检查：
    若 verification_issue 返回 None 且条件特定证据齐全，则把该条件标记
    satisfied=True。全部任务 done 且全部条件 satisfied 则退出（all_done）；
    达到 max_iterations 则退出（max_iterations_reached）。

    F6 两道外层闸（env 门控，各自可关）：
      - 墙钟上限 XIAOLEI_LOOP_WALL_CAP_S：开表后 elapsed > cap → wall_cap_reached；
      - 卡死检测 XIAOLEI_LOOP_STUCK_MAX：run_iteration 判定 task_stuck 后提前停。

    2026-11-29 waiting_for_user 软停（非 env 门控，等待语义本身无开关）：
    内层以「等用户操作/确认」交接收尾时 run_iteration 定标 waiting_for_user
    （等待不计卡死、done 保持 False）→ 本函数打印交接指引并停本轮驱动，
    循环保持可续驱动（-c / 事件 tick / /goal add）。

    2026-11-22 事件/触发式外循环：single_iteration=True 时只跑一轮就 break，
    但验收/修复/persist 全部照常——事件触发与启动续接都走这个参数，复用同一套
    验证逻辑，不另写分支。（工具面瘦身批 31c727fb 曾误删，2026-11-28 恢复。）
    """
    # 墙钟上限：默认 0 = 关；设正数才开表
    wall_cap = _loop_wall_cap_s()
    wall_start = time.monotonic() if wall_cap > 0 else None

    while not lm.done and lm.iteration < lm.max_iterations:
        # 每轮开头记录当前阶段，用于检测本轮是否发生阶段推进
        _prev_stage = lm.current_stage
        # ── 闸 2: 墙钟上限（在开新轮之前检查 elapsed）─────────────────
        if wall_start is not None and (time.monotonic() - wall_start) > wall_cap:
            lm.exit_reason = "wall_cap_reached"
            lm.done = True
            tool_results = list(getattr(run_react_fn, "_accumulated_tool_results", []) or [])
            lm.persist()
            print_warning(
                f"外层循环达到墙钟上限（{wall_cap:.1f}s），提前停止；"
                "可 /goal stop 或 /goal add 换写法"
            )
            _print_loop_summary(lm, tool_results)
            print_success("外层循环结束（exit_reason=wall_cap_reached）")
            break

        iter_result = await lm.run_iteration(run_react_fn)

        # ── 阶段推进提示：Stage N → Stage M，并展示系统提示词回填内容 ──
        _new_stage = iter_result.get("current_stage", lm.current_stage)
        if _new_stage != _prev_stage:
            print_success("━" * 58)
            print_success(f"🔁 阶段推进：Stage {_prev_stage} → Stage {_new_stage}")
            _block = ""
            try:
                _block = lm._build_stage_context_block()
            except Exception:  # 回填块构造失败不应中断循环日志
                _block = ""
            if _block:
                print_info("【本轮系统提示词回填内容（下一阶段任务将消费）】")
                for _line in _block.splitlines():
                    print_info(f"  {_line}")
            else:
                print_info("（首阶段，无需回填）")
            print_success("━" * 58)

        # ── 2026-11-29: waiting_for_user 软停 — 内层以「等用户操作/确认」交接 ──
        # 等待不是失败（卡死计数已在 run_iteration 内清零）：不打 task_stuck
        # 警告，改打交接指引；本轮驱动到此为止（lm.done 保持 False，循环仍可
        # -c / 事件 tick / /goal add 重新驱动，账本已落 waiting_for_user 快照）。
        if iter_result.get("exit_reason") == "waiting_for_user":
            w_desc = str(iter_result.get("waiting_task") or "?")
            print_info(
                f"⏸ 任务「{w_desc[:40]}」在等你操作/确认（球在你这边）；"
                "循环已暂停且不计卡死计数。你完成操作后，"
                "用 /goal add <新任务/条件> 或 /loop 重新驱动，或 -c 续接。"
            )

        # ── 闸 1: 卡死检测（run_iteration 已按 XIAOLEI_LOOP_STUCK_MAX 定标）─
        if iter_result.get("exit_reason") == "task_stuck":
            stuck_desc = iter_result.get("stuck_task") or "?"
            stuck_cnt = iter_result.get("stuck_count", 0)
            print_warning(
                f"任务「{str(stuck_desc)[:40]}」连续 {stuck_cnt} 轮未过，已停；"
                "可 /goal stop 或 /goal add 换写法"
            )

        # 使用累积的 tool_results（包含所有历史轮次的 write_file 等结果；
        # run_iteration 的返回里不含 historical tool_results，故需从 run_react_fn
        # 上挂载的累积列表取）。
        tool_results = list(getattr(run_react_fn, "_accumulated_tool_results", []) or [])

        # ── 验证条件是否已满足（条件满足验证）──────────────────────────
        # 只有全部任务已 done 才有意义去核验条件；否则本轮还有 pending 任务，
        # 条件不可能真正满足，下一轮会重新跑 pending 任务后再检查。
        # 判定需同时满足：(1) verification_issue 无验证问题；
        # (2) 条件特定证据齐全（如条件要求“网页链接”，交付文件需含
        # http/https 链接；缺证据则不标记 satisfied，避免假完成）。
        tasks_done = sum(1 for t in lm.tasks if t["done"])
        tasks_total = len(lm.tasks)
        if tasks_done == tasks_total and tasks_total > 0:
            # 验收审查内容一次读好，供本轮所有「关键词判不了」的条件复用
            review_content = _read_deliverable_content(
                _extract_written_files(tool_results),
                str(iter_result.get("answer", "") or ""),
            )
            for c in lm.conditions:
                if c.get("satisfied"):
                    continue
                mini_ctx = SimpleNamespace(
                    tool_results=tool_results,
                    task_description=c.get("desc", "") or "",
                    final_answer=str(iter_result.get("answer", "") or ""),
                    _written_files=None,
                    task_progress=None,
                )
                try:
                    issue = verification_issue(mini_ctx, "")
                except Exception:  # 验证器异常不应中断外层循环，保守判未满足
                    issue = {"kind": "verify_error", "message": "verify_claim raised"}

                evidence = _condition_evidence_met(c.get("desc", ""), tool_results)
                if issue is not None:
                    continue  # 验证器有问题 → 不判满足，走下方修复机制
                if evidence is True:
                    c["satisfied"] = True
                elif evidence is False:
                    pass  # 证据缺失（确定性判定）→ 不满足，走修复机制
                else:
                    # 关键词判不了的具体条件 → 内容级验收审查（不再橡皮图章放行）。
                    desc = c.get("desc", "") or ""
                    target = _condition_target_file(desc)
                    if target:
                        # ⑩ 发现：条件点名的目标文件，判定须以该文件盘上现读为准
                        # （旧口径只看 agent 自写正文 + LLM 橡皮图章，S3 场景目标
                        # 文件 user_confirm.md 还没被用户写、agent 正确地不伪造 → 外层
                        # 却判「文件含『已确认』」satisfied=True → 假 all_done）。
                        ttext, texists = _read_target_file(target)
                        if not texists:
                            # 目标文件盘上不存在 → 确定性未满足，不得橡皮图章放行；
                            # 走下方修复机制（重置任务 + 修复提示），等文件真写好再驱动。
                            print_warning(
                                "⚠️ 目标文件「%s」盘上不存在，条件「%s」暂不满足；"
                                "待其写好后再驱动。" % (target, desc[:40])
                            )
                            continue
                        # 目标文件存在 → 把真身并入审查内容交 LLM 判，且须明确
                        # PASS 才放行（真身已喂仍判不了(None)/判 FAIL → 保守未满足，
                        # 宁缺勿误杀——⑩ 是误放方向，保守即不放行）。
                        aug = (
                            "📄 目标文件 %s（盘上现读）:\n%s\n\n"
                            % (target, (ttext or "")[:3000])
                            + review_content
                        )[: _ACCEPTANCE_CONTENT_CAP]
                        review = await _acceptance_review(desc, aug)
                        if review is True:
                            c["satisfied"] = True
                    else:
                        # 非文件条件：判不了（None）仍按旧口径放行，只有显式 FAIL
                        # 保持未满足（不误伤无具名文件的条件）。
                        review = await _acceptance_review(desc, review_content)
                        if review is not False:
                            c["satisfied"] = True

        # ── 条件未满足时的修复机制 ──
        # 若所有任务 done 但存在未满足条件，重置任务为 pending 并把未满足条件
        # 作为修复提示追加到任务描述，让下一轮 LLM 知道要修什么（例如给 HTML
        # 补链接），而不是空转直到 max_iterations 放弃。max_iterations 仍是
        # 上限，防止无限循环。
        unsatisfied = [c for c in lm.conditions if not c.get("satisfied")]
        if tasks_done == tasks_total and tasks_total > 0 and unsatisfied and not lm.done:
            for t in lm.tasks:
                t["done"] = False
            hint_lines = [f"- {c.get('desc', '')}" for c in unsatisfied]
            hint = "\n\n【验收条件尚未满足，请修复交付物】\n" + "\n".join(hint_lines)
            for t in lm.tasks:
                if "【验收条件尚未满足，请修复交付物】" not in t["desc"]:
                    t["desc"] = t["desc"] + hint

        # ── 重新计算状态（可能因修复机制重置了任务）──────────────────
        # all_done 定标必须在 persist 之前：账本是跨进程恢复的真相源，
        # 若 done/exit_reason 在 persist 之后才置位，落盘快照永远是
        # 「进行中 exit_reason=None」—— 即使任务与条件其实全部完成
        # （2026-11-21 cli.py 实跑 abfacc77 / 9cd48187 双现场坐实）。
        tasks_done = sum(1 for t in lm.tasks if t["done"])
        conditions_sat = sum(1 for c in lm.conditions if c.get("satisfied"))
        conditions_total = len(lm.conditions)
        all_done = (tasks_done == tasks_total) and (conditions_sat == conditions_total)

        if all_done:
            lm.done = True
            lm.exit_reason = "all_done"

        lm.persist()

        exit_reason = lm.exit_reason

        _cur_stage = lm.current_stage
        _total_stages = lm._total_stages()
        _completed = lm.completed_stages
        print_info(
            f"第 {lm.iteration} 轮: 阶段 {_cur_stage}/{_total_stages}, "
            f"任务 {tasks_done}/{tasks_total} 已完成, 条件 {conditions_sat}/{conditions_total} 已满足, "
            f"已完成阶段 {', '.join(str(s) for s in _completed) or '—'}"
        )

        if single_iteration:
            # 事件/启动触发只跑一轮：验收与 persist 已在上方完成，不打印
            # 「循环结束」横幅（这不是真的结束，下个事件还会再来一轮）。
            break

        if all_done or exit_reason:
            _print_loop_summary(lm, tool_results)
            if exit_reason == "waiting_for_user":
                # 暂停 ≠ 结束：done 保持 False，等用户操作完成后可再驱动
                print_success(
                    f"外层循环已暂停（exit_reason={exit_reason}；"
                    "等待结束后可 /goal add / -c / /loop 重新驱动）"
                )
            else:
                print_success(f"外层循环结束（exit_reason={exit_reason or 'all_done'}）")
            break


# ---------------------------------------------------------------------------
# /goal
# ---------------------------------------------------------------------------

async def handle_loop(parsed_cmd, cli) -> None:
    """处理 /goal 与 /loop 命令：启动/查看/停止/追加/内部 tick。

    /goal = 一次性自检（达成即停，watch=False）；
    /loop = 事件/触发型循环（watch=True，由调度层驱动）。
    内部 `__tick__` 分支供启动续接/事件触发跑一轮，不打印启动横幅。
    （工具面瘦身批 31c727fb 曾误删 __tick__/loop 路由/watch 与 status 前缀，
    2026-11-28 恢复：cli/loop_trigger.py / command_parser.py 依赖这些生产链路。）
    """
    action = (getattr(parsed_cmd, "action", None) or "").strip()

    # 内部 tick：启动续接 / 事件触发跑一轮，复用同一 run_react_fn 与账本
    if action.startswith("__tick__"):
        extra = action[len("__tick__"):].strip()
        try:
            await run_loop_once(cli)
        except Exception as e:
            logger.warning("loop tick 执行失败（不影响主流程）: %s", e)
        return

    if action == "status" or action.startswith("status "):
        loop_id_prefix = action[len("status"):].strip()
        _show_loop_status(cli, loop_id_prefix=loop_id_prefix)
        return
    if action == "stop":
        _stop_loop(cli)
        return

    # /goal add: 追加子命令（顶层 /add 已退役，2026-11-22）。"add" 后跟空白即路由，
    # 追加文本原样透传给 handle_add（其内部再按「」/斜杠解析任务与条件）。
    if action == "add" or action.startswith("add "):
        rest = "" if action == "add" else action[4:]
        await handle_add(SimpleNamespace(action=rest), cli)
        return

    task, condition = _split_task_condition(action)
    if not task:
        print_warning(
            '用法: /goal 「任务」「条件」 启动循环；/goal status 查进度；'
            '/goal stop 强制终止；/goal add 「任务」/「条件」 追加'
        )
        return

    # 首任务也可带 @N 指定阶段（如 /goal 「写脚本 @1」「条件」）—— @N 显式优先，
    # 向后兼容；没带 @N 时交给 LLM 从自然语言识别阶段（XIAOLEI_LOOP_LLM_STAGES）。
    task, _initial_stage = _extract_stage(task)

    # 2026-12-13: 让大模型自己从任务文本识别阶段，不再要求 @N 特殊写法。
    # 识别失败/单阶段 → None → 回退单任务原行为；@N 显式指定时不触发 LLM。
    _stages = None
    if _initial_stage is None and _llm_stages_enabled():
        _stages = await _llm_split_stages(task)

    is_loop = bool(getattr(parsed_cmd, "_is_loop_cmd", False))
    lm = LoopManager(getattr(cli, "user_id", "default_user"),
                     getattr(cli, "session_id", "unknown"))
    if _stages:
        # 分阶段建任务：首个 start_loop，其余 add_task(stage=N, depends_on=[N-1])。
        # 阶段依赖让下游必须等上游完成（串行接力，与并行子任务不同）。
        lm.start_loop([_stages[0]["task"]], [condition] if condition else [])
        for _s in _stages[1:]:
            lm.add_task(_s["task"], stage=_s["stage"],
                        depends_on=[_s["stage"] - 1])
        print_info(f"  🤖 已让大模型识别为 {len(_stages)} 个阶段（按序接力）")
    else:
        lm.start_loop([task], [condition] if condition else [])
        if _initial_stage is not None and _initial_stage != 1:
            lm.tasks[0]["stage"] = _initial_stage
    # /loop 注册的是事件/触发型循环（watch=True），供启动续接/事件调度识别；
    # /goal 一次性自检保持 watch=False。
    lm.watch = is_loop
    cli.loop_manager = lm
    lm.persist()

    print_success(f"外层循环已启动（loop_id={str(lm.loop_id)[:8]}...）")
    _st = lm.get_status()
    print_info(f"  阶段: 共 {_st.get('total_stages', 1)} 个阶段（Stage 1 → … → Stage {_st.get('total_stages', 1)}）")
    if _stages:
        print_info(f"  任务: {_stages[0]['task']}（共 {len(_stages)} 阶段）")
    else:
        print_info(f"  任务: {task}")
    if condition:
        print_info(f"  条件: {condition}")
    if is_loop:
        print_info("  类型: 事件/触发型（/loop status 查进度；可往触发目录放文件再跑一轮）")

    # 缓存 run_react_fn：事件重入复用同一证据池
    run_react_fn = _get_or_build_run_react_fn(cli)
    await _run_loop_iterations(cli, lm, run_react_fn)


def _show_loop_status(cli, loop_id_prefix: str = "") -> None:
    """显示外层循环状态。

    未传 loop_id_prefix 时列出全部循环（按 saved_at 新→旧），避免跨进程
    误拿 list_loops()[0] 导致串门；传了前缀且命中唯一循环时展开该循环
    的任务/条件/退出原因等详情。
    （工具面瘦身批 31c727fb 曾误回退为仅看最近一条，2026-11-28 恢复。）
    """
    user_id = getattr(cli, "user_id", "default_user")
    loops = list_loops(user_id)
    if not loops:
        print_warning("当前没有运行中的外层循环，先用 /goal 「任务」「条件」启动。")
        return

    def _line(e) -> str:
        lid = str(e.get("loop_id", ""))
        return (
            f"  {lid[:8]} ...  iter={e.get('iteration', 0)} / {e.get('max_iterations', 10)} "
            f"{'已完成' if e.get('done') else '进行中'} "
            f"exit={e.get('exit_reason') or '—'} @ {e.get('saved_at','')}"
        )

    # 指定 loop_id 前缀 → 显示该循环详情
    if loop_id_prefix:
        matches = [e for e in loops if str(e.get("loop_id", "")).startswith(loop_id_prefix)]
        if not matches:
            print_warning(f"未找到 loop_id 以「{loop_id_prefix}」开头的循环。")
            return
        if len(matches) > 1:
            print_warning(
                f"loop_id 前缀「{loop_id_prefix}」命中 {len(matches)} 个循环，请更精确："
            )
            for e in matches:
                print_info(_line(e))
            return
        lm = _resolve_loop_manager(cli, loop_id_prefix=loop_id_prefix)
        st = lm.get_status() if lm else {}
        tasks = st.get("tasks", [])
        conditions = st.get("conditions", [])
        tasks_done = sum(1 for t in tasks if t.get("done"))
        conditions_sat = sum(1 for c in conditions if c.get("satisfied"))
        lid = st.get("loop_id")
        print_info(
            f"外层循环详情（loop_id={str(lid)[:8] if lid else '—'}...）")
        print_info(f"  轮次: {st.get('iteration', 0)} / {st.get('max_iterations', 10)}")
        print_info(f"  任务: {tasks_done}/{len(tasks)} 已完成")
        print_info(f"  条件: {conditions_sat}/{len(conditions)} 已满足")
        print_info(
            f"  状态: {'已完成' if st.get('done') else '进行中'}  "
            f"exit_reason={st.get('exit_reason') or '—'}"
        )
        # 2026-12-03 (发现⑧): 数据引用门事件一行 —— 有门拒收/自复核放行才打
        _gev = getattr(lm, "_gate_events", []) or []
        if _gev:
            _n_rej = sum(1 for e in _gev if e.get("kind") == "rejected")
            _n_rel = sum(1 for e in _gev if e.get("kind") == "misjudgment_self_release")
            _last = _gev[-1]
            _last_ids = ",".join(str(x) for x in (_last.get("ids_sample") or [])[:3])
            _kind_cn = "自复核放行" if _last.get("kind") == "misjudgment_self_release" else "拒收"
            print_info(
                f"  质检门事件: 拒收 {_n_rej} 轮 / 自复核放行 {_n_rel} 次"
                f"（末次: {_kind_cn}，标识 {_last_ids or '—'}）"
            )
        return

    # 未指定前缀 → 列出全部循环
    print_info(f"外层循环列表（共 {len(loops)} 个，按 saved_at 新→旧）：")
    for e in loops:
        print_info(_line(e))
    if len(loops) == 1:
        # 只有一条时顺便展开详情（保留旧行为）
        lm = _resolve_loop_manager(cli)
        st = lm.get_status() if lm else {}
        tasks = st.get("tasks", [])
        conditions = st.get("conditions", [])
        tasks_done = sum(1 for t in tasks if t.get("done"))
        conditions_sat = sum(1 for c in conditions if c.get("satisfied"))
        print_info(f"  任务详情: {tasks_done}/{len(tasks)} 已完成, "
                   f"{conditions_sat}/{len(conditions)} 条件已满足, "
                   f"exit_reason={st.get('exit_reason') or '—'}")
    else:
        print_info("使用 /goal status <loop_id 前缀> 查看指定循环详情 / 终止 / 追加")


def _stop_loop(cli) -> None:
    lm = _resolve_loop_manager(cli)
    if lm is None or getattr(lm, "loop_id", None) is None:
        print_warning("当前没有运行中的外层循环。")
        return

    reason = lm.stop_loop()
    lm.persist()
    print_success(f"外层循环已强制终止（exit_reason={reason}）")


# ---------------------------------------------------------------------------
# /goal add（handle_add；顶层 /add 已退役）
# ---------------------------------------------------------------------------

async def handle_add(parsed_cmd, cli) -> None:
    """处理 /goal add（原顶层 /add，2026-11-22 退役）：向当前外层循环追加任务或条件。"""
    lm = _resolve_loop_manager(cli)
    if lm is None or getattr(lm, "loop_id", None) is None:
        print_warning("未启动循环，请先用 /goal 「任务」「条件」启动，再 /goal add 追加。")
        return

    action = (getattr(parsed_cmd, "action", None) or "").strip()
    if not action:
        print_warning('用法: /goal add 「任务」 / 「条件」 追加任务或条件')
        return

    task, condition, stage = _parse_add_action(action)
    if not task and not condition:
        print_warning("未解析出可追加的任务或条件。")
        return
    if task:
        if stage is not None:
            lm.add_task(task, stage=stage)
        else:
            lm.add_task(task)
    if condition:
        lm.add_condition(condition)

    if task:
        print_success(f"已追加任务: {task}")
    if condition:
        print_success(f"已追加条件: {condition}")

    # 追加后若还有未完成任务/未满足条件，重新驱动循环（2026-11-21 死穴修复：
    # 旧实现往已完成循环追加只落账本、无人重跑 —— status 显示「已完成」但任务 1/2）。
    # 重置终态标记 + 扩迭代预算，让「追加 → 验收审查 → 修文件」闭环。
    has_pending = any(not t.get("done") for t in lm.tasks) or any(
        not c.get("satisfied") for c in lm.conditions
    )
    if has_pending:
        lm.done = False
        lm.exit_reason = None
        # 闸 3: /goal add 预算上限 XIAOLEI_LOOP_BUDGET_CAP（默认 50；0 = 不封顶 = 旧无界行为）
        budget_cap = _loop_budget_cap()
        if budget_cap > 0:
            lm.max_iterations = min(
                budget_cap, max(lm.max_iterations, lm.iteration + 10))
        else:
            lm.max_iterations = max(lm.max_iterations, lm.iteration + 10)
        lm.persist()
        print_info(f"重新驱动外层循环（迭代预算 → {lm.max_iterations}）…")
        run_react_fn = _build_run_react_fn(cli)
        await _run_loop_iterations(cli, lm, run_react_fn)
        if lm.done:
            print_success(f"外层循环完成: exit_reason={lm.exit_reason}")
        else:
            print_warning(f"外层循环进行中: exit_reason={lm.exit_reason}（/goal status 查看进度）")
    else:
        lm.persist()


# ---------------------------------------------------------------------------
# D 组（2026-11-29）：pending 循环的「继续」回复通道（现场 0d47ab51）
# ---------------------------------------------------------------------------
# 内层以确认弹窗 / 「需要您的确认」交接收尾后，用户的后续回复旧来被当新
# smart_request（或落进命令解析器「Command not found」）→ 换词任务又开新
# 循环、又 task_stuck。回复通道两种命中：
#   ① 「继续」类短语精确词表（"继续/继续吧/接着干/注册完了继续/ok/…"）：
#      重驱最近的可重驱候选循环。
#   ② 任务换词折叠：输入与 pending 循环任务文案 difflib 相似度 ≥ 阈值
#      （XIAOLEI_LOOP_RESUME_SIM 默认 0.65；<=0 关）→ 重驱原循环不开新。
# 候选口径：pending（done==False，含 B 组 waiting_for_user）永远可重驱；
# 已关闭循环仅 exit_reason ∈ {task_stuck, max_iterations_reached,
# wall_cap_reached}（"没干完"三类）且在新鲜度窗口内（XIAOLEI_LOOP_RESUME_
# RECENT_S 默认 3600s；<=0 只认 pending）。all_done / user_stopped 永不。
# 词表独占「继续上次」外的词（"继续上次" 是 task_continuation 的 goals
# 快照续接标记，不在词表）→ 与续接通道不打架；无候选直接 False 落原流程。

_RESUME_PHRASES = frozenset({
    "继续", "继续吧", "继续做", "继续做吧", "继续修", "继续修复",
    "继续执行", "继续任务", "接着干", "接着来", "接着做", "接着说",
    "接着修", "接着弄", "好的继续", "好继续", "可以了", "可以了继续",
    "好了", "好了继续", "行", "行吧", "完成了", "做完了", "搞定了",
    "弄好了", "弄好了继续", "注册完了", "注册完了继续", "注册好了",
    "注册好了继续", "continue", "goon", "keepgoing", "resume", "next",
    "yes", "ok", "okay",
})

# 归一化时剥掉的空白/标点（保留中英文字母数字与汉字）
_RESUME_PUNCT_RE = re.compile(
    r"[\s，,。.！!？?、；;：:\"'""''「」『』（）()~～…-]"
)


def _norm_resume_text(text: str) -> str:
    """小写 + 去首尾空白 + 剥内部空白/标点 —— 短语与相似度都走归一后比较
    （"APIKey" 与 "api"、"注册完了，继续" 与 "注册完了继续" 视为同一串）。"""
    return _RESUME_PUNCT_RE.sub("", (text or "").strip().lower())


def _is_resume_phrase(text: str) -> bool:
    """短「继续」类短语判定：精确词表，或 ≤12 字且以 继续/接着/继续吧/接着吧
    收尾（"好的继续吧"、"邮箱填完了继续" 这类自然收尾）。含 不/别（"先不继续
    了"）一律不吃 —— 那是明确反信号。"""
    t = _norm_resume_text(text)
    if not t:
        return False
    if t in _RESUME_PHRASES:
        return True
    if "不" in t or "别" in t:
        return False
    return len(t) <= 12 and t.endswith(("继续", "接着", "继续吧", "接着吧"))


def _resume_sim_threshold() -> float:
    """任务换词折叠相似度阈值（2026-11-29 D 组）。

    XIAOLEI_LOOP_RESUME_SIM 默认 0.65：现场实测同任务两种换词 0.83/0.769，
    换目标站点的真新任务 0.571 → 0.65 正好夹在中间。<=0 关折叠（只剩短语通道）。
    """
    try:
        return float(os.environ.get("XIAOLEI_LOOP_RESUME_SIM", "0.65"))
    except (TypeError, ValueError):
        return 0.65


def _resume_recent_s() -> int:
    """已关闭「没干完」循环的重驱新鲜度窗口（秒，默认 3600；<=0 = 只认
    pending，不做 closed 回驱 —— 回滚口径）。XIAOLEI_LOOP_RESUME_RECENT_S。"""
    try:
        return int(os.environ.get("XIAOLEI_LOOP_RESUME_RECENT_S", "3600"))
    except (TypeError, ValueError):
        return 3600


# 可回驱的已关闭 exit_reason（「没干完」三类；all_done/user_stopped 永不）
_RESUME_DONE_EXIT_REASONS = frozenset({
    "task_stuck", "max_iterations_reached", "wall_cap_reached",
})


def _saved_at_ts(saved_at: str) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(saved_at or "")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _resume_candidates(cli) -> list:
    """返回可重驱的循环状态字典（load_loop_state 全量 state），新→旧。"""
    user_id = getattr(cli, "user_id", "default_user")
    loops = list_loops(user_id)
    if not loops:
        return []
    recent_s = _resume_recent_s()
    now = time.time()
    out = []
    for lp in loops:
        lid = str(lp.get("loop_id", ""))
        if not lid:
            continue
        if not lp.get("done"):
            s = load_loop_state(lid, user_id)
            if not s:
                continue
            s["_resume_pending"] = True
            out.append(s)
            continue
        if lp.get("exit_reason") not in _RESUME_DONE_EXIT_REASONS:
            continue
        if recent_s <= 0:
            continue
        ts = _saved_at_ts(lp.get("saved_at", ""))
        if ts and 0 < now - ts <= recent_s:
            s = load_loop_state(lid, user_id)
            if not s:
                continue
            s["_resume_pending"] = False
            out.append(s)
    return [s for s in out if s]


def _redrive_state_for_resume(cli, state: dict) -> LoopManager:
    """从账本 state 重驱循环（D 组共用收尾）：与 /goal add 重驱同口径 —
    重置终态标记 + 卡死计数清零（用户那边做完后新一轮不应被旧计数秒拉闸）
    + 扩迭代预算（闸 3 XIAOLEI_LOOP_BUDGET_CAP）+ persist + 挂 cli。"""
    user_id = getattr(cli, "user_id", "default_user")
    lm = LoopManager(
        user_id,
        state.get("session_id") or str(getattr(cli, "session_id", "unknown")),
    )
    lm.restore_from_state(state)
    lm.done = False
    lm.exit_reason = None
    lm._stuck = {}
    budget_cap = _loop_budget_cap()
    if budget_cap > 0:
        lm.max_iterations = min(
            budget_cap, max(lm.max_iterations, lm.iteration + 10))
    else:
        lm.max_iterations = max(lm.max_iterations, lm.iteration + 10)
    cli.loop_manager = lm
    lm.persist()
    return lm


async def try_resume_pending_loop(request: str, cli) -> bool:
    """D 组（2026-11-29）：pending 外层循环的「继续」回复通道。

    消费输入并重驱循环时返回 True（调用方直接 return，不再进 smart 流程）：
      ① 「继续」类短语命中（_is_resume_phrase）→ 重驱最近候选；
      ② 输入与某 pending 循环任务文案相似度 ≥ _resume_sim_threshold() →
         判「同一任务换词」，重驱原循环不开新（现场 0d47ab51：同任务换词
         两次各开新循环、各拉闸 3 轮）。
    无可重驱候选 / 无命中 → False，调用方按新任务照常处理。
    """
    text = (request or "").strip()
    if not text:
        return False
    candidates = _resume_candidates(cli)
    if not candidates:
        return False

    hit_state = None
    hit_kind = ""
    if _is_resume_phrase(text):
        hit_state, hit_kind = candidates[0], "continue"
    else:
        sim = _resume_sim_threshold()
        if sim > 0:
            from difflib import SequenceMatcher
            t_norm = _norm_resume_text(text)
            # 只拿 pending（done==False）候选做相似度折叠 —— 已关闭循环的任务
            # 已经「没干完被拉闸」过，换词再撞旧任务多半是误伤新任务。
            for state in candidates:
                if not state.get("_resume_pending"):
                    continue
                for t in state.get("tasks", []) or []:
                    desc = _norm_resume_text(t.get("desc", ""))
                    if desc and SequenceMatcher(None, t_norm, desc).ratio() >= sim:
                        hit_state, hit_kind = state, "rephrase"
                        break
                if hit_state:
                    break
    if hit_state is None:
        return False

    lm = _redrive_state_for_resume(cli, hit_state)
    lid = str(lm.loop_id or "?")
    desc0 = next(
        (str(t.get("desc", "")) for t in lm.tasks if t.get("desc")), "?")
    if hit_kind == "continue":
        print_info(
            f"识别为「继续」→ 重新驱动外层循环（loop_id={lid[:8]}…，"
            f"任务: {desc0[:30]}）…"
        )
    else:
        print_info(
            f"识别为待续循环的任务换词（loop_id={lid[:8]}…，"
            f"任务: {desc0[:30]}）→ 重驱原循环，不另开新循环…"
        )
    run_react_fn = _build_run_react_fn(cli)
    # 2026-11-29 (D 组第 5 坑, 现场 cf934e6e 轮 4/5/6): 重驱输入正文旧来只用于
    # 识别「重驱哪个循环」，正文本身被丢弃 → 内层看不到用户确认，反复重问
    # 同一交接点、循环永不 all_done。现把正文记为最近用户回复，run_iteration
    # 随任务 desc 附注下发；两条通道共用（「继续」通道正文即短语本身，同样有效）。
    lm.latest_user_reply = text.strip()
    lm.persist()
    await _run_loop_iterations(cli, lm, run_react_fn)
    if lm.done:
        print_success(f"外层循环完成: exit_reason={lm.exit_reason}")
    else:
        print_warning(
            f"外层循环进行中: exit_reason={lm.exit_reason}"
            "（/goal status 查看进度；等待确认时完成操作后再说继续）"
        )
    return True
