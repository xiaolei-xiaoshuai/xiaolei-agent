"""答复成形 — 把"模型的心里话"变成"用户/父代理能读懂的答复"(2026-10-26)。

## 真实事故 (session e289eb858aa5)

用户 `/switch` 切进旧会话后追问"你看看你刚刚执行的是什么任务？"，屏幕上的
终答是模型的内部推理旁白：

    用户说的是"继续上次未完成任务"，我需要确认上次任务的进度。从历史记录看：
    1. 源文件已读取：/Users/.../e2e_orch_long_src.txt
    2. 摘要文件已写入：/Users/.../e2e_orch_long_summary.md
    但是现在的 forced_instruction 要求我不能仅凭口头结论说"验证通过"……

根因不是模型不会干活，是**系统只有"拒收层"没有"成形层"**：`final_answer`
直接取 LLM 正文 (react_core.py 收尾)，后面全是"这句话能不能算答案"的守卫，
没有一步把它整理成给人看的答复。

## 本模块的三件事

1. `classify_answer()` — 判定答复形态：`user_facing`（正常）/ `self_talk`
   （内心戏）/ `process_log`（流水账）。规则保守，正常回答原样透传。
2. `build_facts()` — 只读账本，抽"任务 / 产物 / 验证 / 没做"四类事实。
   **事实只认 tool_results / task_progress / verify_claim，模型自述不算数。**
3. `render_card()` — 出"结论 / 产物 / 验证 / 没做"卡；模型原文折叠保留，
   **绝不吞回答**。

设计红线：
- 纯函数、无 IO 副作用（除了 os.path.getsize 读大小），不 import react_core；
- 宁可少改：`user_facing` 且无产物时原样返回，绝不给闲聊加表格；
- 与 `verify_claim` / `path_truth` 共用同一份事实来源，不另立"什么算验证过"。
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from .text_utils import extract_display_task

logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════════
# 一、答复形态判定
# ════════════════════════════════════════════════════════════════

class AnswerShape(str, Enum):
    USER_FACING = "user_facing"    # 已经是给人看的答复 → 原样用
    SELF_TALK = "self_talk"        # "用户说的是…我需要确认…" 内部推理旁白
    PROCESS_LOG = "process_log"    # "我读了…我运行了…" 流水账


# 自述旁白开头：第三人称复述用户 / 复述系统指令 / 宣布内部核查动作。
# 刻意不把"你让我做的是…"算进来 —— 那是面向用户的正常说法。
_SELF_TALK_PREFIX_RE = re.compile(
    r"^\s*(?:"
    r"用户(?:说的是|说|要求|让我|希望|的意思是|的意思)"
    r"|我需要(?:先|再)?(?:确认|检查|看看|回顾|核实|梳理)"
    r"|让我(?:先)?(?:确认|检查|回顾|看看|梳理)"
    r"|系统(?:要求|提示|让我|说)"
    r"|从历史记录(?:看|来看)"
    r"|但是现在的|首先我需要|先确认一下"
    r")",
    re.IGNORECASE,
)
# 内部术语/注入标记 —— 只要出现在正文里，基本可以确定是写给系统看的。
_SELF_TALK_MARKERS = (
    "forced_instruction", "<goal_round>", "task_goal_continued",
    "<之前的对话>", "系统提示要求我", "我需要确认上次",
)
# 面向用户的结果信号 —— 命中就说明"已经在跟用户说话"，不判内心戏。
_USER_FACING_MARKERS = (
    "已完成", "已写入", "已生成", "已创建", "已保存", "产物", "文件在",
    "路径", "你可以", "给你", "结论", "总结如下", "如下：",
)
# 流水账：这些动词开头的句子占比过高 = 在复述过程而不是给结论。
_PROCESS_SENT_START_RE = re.compile(
    r"^\s*(?:然后|接着|之后|随后|最后|再)?"
    r"(?:我(?:先|已经|刚才|现在)?)?"
    r"(?:读|看|查|运行|执行|调用|检查|写|改|搜|抓|派|扫)"
)
# 2026-10-26 真机: 终答是一段英文推理 ("The existing merged.md has the wrong
# content — … I need to rewrite it …")。中文前缀规则抓不到，补英文计划句。
_EN_PLAN_RE = re.compile(
    r"(?:\bI\s+(?:need|should|will|must|have\s+to|am\s+going\s+to)\b"
    r"|\blet\s+me\b|\bI'?ll\b|\bI'?m\s+going\s+to\b"
    r"|\bfirst,?\s+I\s+(?:need|should|will)\b)",
    re.IGNORECASE,
)
_SENT_SPLIT_RE = re.compile(r"[。！？!?\n]+")


def _is_self_talk(text: str) -> bool:
    """是否是"对内的推理旁白"（保守判定：开头旁白 + 没有面向用户的结果信号）。"""
    t = (text or "").strip()
    if not t:
        return False
    head = t[:120]
    if any(m in t for m in _SELF_TALK_MARKERS):
        return True
    # 英文计划/重做句（"I need to rewrite…" / "Let me check…"）→ 内部推理
    if _EN_PLAN_RE.search(t[:300]):
        return True
    if not _SELF_TALK_PREFIX_RE.match(t):
        return False
    # 开头是旁白，但如果前几句已经在报结果，仍按正常答复处理
    first = " ".join(_SENT_SPLIT_RE.split(t)[:2])
    return not any(m in first for m in _USER_FACING_MARKERS)


def _is_process_log(text: str) -> bool:
    """是否是"我读了…我运行了…"的流水账（句子占比 > 60% 且无结论段）。"""
    t = (text or "").strip()
    if len(t) < 80:
        return False
    sentences = [s.strip() for s in _SENT_SPLIT_RE.split(t) if s.strip()]
    if len(sentences) < 3:
        return False
    started = sum(1 for s in sentences if _PROCESS_SENT_START_RE.match(s))
    if started / len(sentences) <= 0.6:
        return False
    # 任何一句明确报结果 → 不算流水账（避免误伤"我先读了 A，结论是…"）
    return not any(any(m in s for m in _USER_FACING_MARKERS) for s in sentences)


def classify_answer(text: str, ctx: Any = None) -> AnswerShape:
    """判定答复形态。永不抛；判不出来一律按正常答复放行。"""
    try:
        t = str(text or "").strip()
        if len(t) < 40:
            return AnswerShape.USER_FACING
        if _is_self_talk(t):
            return AnswerShape.SELF_TALK
        if _is_process_log(t):
            return AnswerShape.PROCESS_LOG
    except Exception:
        pass
    return AnswerShape.USER_FACING


# ════════════════════════════════════════════════════════════════
# 二、事实桶（只读账本）
# ════════════════════════════════════════════════════════════════

@dataclass
class AnswerFacts:
    task: str = ""
    status: str = "partial"          # completed | partial
    artifacts: List[Dict[str, Any]] = field(default_factory=list)
    verification: str = ""
    verification_ok: bool = True
    open_items: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task": self.task,
            "status": self.status,
            "artifacts": list(self.artifacts),
            "verification": self.verification,
            "verification_ok": self.verification_ok,
            "open_items": list(self.open_items),
        }


_COMPLETE_EXITS = frozenset({
    "completed_with_answer", "deliverable_complete", "plan_completed",
    "agent_declared_complete", "complete", "completed",
})

# 这些收尾即使有正文也算"没做完"（部分完成）。
_HARD_FAIL_EXITS = frozenset({
    "agent_declared_blocked", "missing_deliverable",
    "production_gate_no_deliverable", "data_reference_missing",
    "completion_contract_unmet", "verification_failed",
    "verification_claim_unbacked", "verification_stale",
    "verification_selftest_failed",
    "verification_html_not_runnable",
    "user_aborted", "interrupted_by_agent", "llm_timeout",
    "no_progress_8_rounds", "round_limit", "loop_check_force_stop",
    "subagent_result_incomplete", "subagent_idle_timeout",
})

# 代码类交付物才要求跑验证器；文档/数据类没有标准验收命令，不硬催。
_CODE_EXT = (
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".go", ".rs",
    ".sh", ".bash", ".java", ".rb", ".php", ".c", ".cc", ".cpp", ".h",
)

# exit_reason → 人话（只映射"没做完"的，做完的不放进 open_items）
_EXIT_OPEN_ITEMS = {
    "round_limit": "到达轮次上限，未完成全量",
    "no_progress_8_rounds": "连续多轮无实质进展",
    "middleware_kill": "执行被中途中止",
    "loop_check_force_stop": "被循环检测强制停止",
    "data_reference_missing": "交付物没有引用实抓到的数据",
    "completion_contract_unmet": "任务要求的交付物/测试未满足",
    "verification_failed": "验证器未通过",
    "verification_claim_unbacked": "声称验证通过但缺少验证记录",
    "verification_selftest_failed": "交付物自带自测未通过（未跑/跑红/改后没重跑）",
    "verification_html_not_runnable": "可运行 HTML 入口/引用对不上（写得出但跑不起来）",
    "verification_stale": "改完文件后没有重跑验证",
    "missing_deliverable": "系统没有检测到交付物写入",
    "subagent_verification_missing": "子代理结论未经独立核实",
    "subagent_result_incomplete": "子代理结果被截断且未回查",
    "subagent_idle_timeout": "子代理空闲超时",
    "context_overflow": "上下文超出上限",
}


def _artifact_paths(ctx: Any) -> List[str]:
    """本会话真实写过的文件（write_file/edit_file 成功），去重保序。"""
    raw: List[str] = list(getattr(ctx, "_written_files", None) or [])
    tp = getattr(ctx, "task_progress", None)
    if tp is not None:
        for c in getattr(tp, "completed_capabilities", None) or []:
            if getattr(c, "kind", "") == "file_written" and getattr(c, "metadata", None):
                p = c.metadata.get("path")
                if p:
                    raw.append(p)
    for r in getattr(ctx, "tool_results", None) or []:
        r = r or {}
        if not r.get("success"):
            continue
        tc = r.get("tool_call") or {}
        if tc.get("name") not in ("write_file", "edit_file"):
            continue
        args = tc.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        p = args.get("path") or args.get("file_path") or args.get("filepath")
        if p:
            raw.append(p)
    out: List[str] = []
    for p in raw:
        try:
            ap = os.path.abspath(os.path.expanduser(str(p)))
        except Exception:
            continue
        if ap and ap not in out:
            out.append(ap)
    return out


def _short_cmd(cmd: str, limit: int = 60) -> str:
    line = (str(cmd or "").strip().splitlines() or [""])[0]
    return line if len(line) <= limit else line[:limit - 1] + "…"


def _needs_verifier(artifacts: List[str]) -> bool:
    """代码类交付物才要求跑验证器；纯文档/数据没有标准验收命令。"""
    return any(str(p).lower().endswith(_CODE_EXT) for p in artifacts)


def _last_write_index(ctx: Any) -> int:
    """最后一次成功写文件的下标（-1 = 没写过）。与 verify_claim 同口径。"""
    last = -1
    for i, r in enumerate(getattr(ctx, "tool_results", None) or []):
        r = r or {}
        if not r.get("success"):
            continue
        if (r.get("tool_call") or {}).get("name") in ("write_file", "edit_file"):
            last = i
    return last


def _verification_facts(ctx: Any, artifacts: List[str]) -> Tuple[str, bool, List[str]]:
    """(人话验证行, 是否可信, 追加的 open_items)。只认 verify_claim 的账本口径。"""
    open_items: List[str] = []
    if not artifacts:
        return "无需（本次没有写交付物）", True, open_items
    needs_run = _needs_verifier(artifacts)
    try:
        from .verify_claim import verification_runs
    except Exception:
        return "无法读取验证记录", False, open_items
    runs = verification_runs(getattr(ctx, "tool_results", None))
    if not runs:
        if needs_run:
            # 回落口径：python3 <带 __main__ 守卫的 .py> 真跑通过也算验证器证据
            # （2026-12-11 06_puzzle-solver 现场：`python3 validate.py` 全部通过，
            # 但 _VERIFIER_CMD_RE 不认 `python3 <script>.py`，导致 runs 为空、ver_ok=False、
            # 状态判为 partial/FAIL，尽管自测已真跑通过）。
            try:
                from .verify_claim import _selftest_evidence_ok
                if _selftest_evidence_ok(ctx, getattr(ctx, "tool_results", None)):
                    return "通过（脚本自测：改动后的 .py 自测已跑通过）", True, open_items
            except Exception:
                pass
            return "未运行验证器（只做了写文件/自检，不算验收）", False, [
                "没做验收：改完代码后没有运行验证器"
            ]
        return "未运行验证器（交付物是文档/数据，没有标准验收命令）", True, []
    last = runs[-1]
    verdict = last.get("verdict")
    # 命令不再 60 字截断（verification_runs 已按 cmd[:300] 收口，这里原样展示，
    # 用户拍板"截断了我还看啥"）；evidence 强制 str —— _tool_text 修复前它可能
    # 是整条 tool_results 条目的 dict repr，这里兜底防再渲染出 `{'tool_call': ...`。
    _cmd = str(last.get("command") or "").strip()
    _ev = last.get("evidence")
    _ev = _ev if isinstance(_ev, str) else str(_ev or "")
    line = f"{_cmd} → {_ev or '无输出'}"
    # 验证必须晚于最后一次写文件，否则就是"改完还没验"（与 verify_claim 证据门同口径）
    if int(last.get("idx", -1)) < _last_write_index(ctx):
        return (f"最后一次验证早于最后一次写文件，结果不算数：{line}",
                False, ["改完文件后没有重跑验证"])
    if verdict == "fail":
        return f"失败：{line}", False, [f"验证未通过：{last.get('evidence') or '见日志'}"]
    if verdict == "pass":
        return f"通过：{line}", True, open_items
    # verdict 为 None（不确定）：verification_runs 已只保留能判定 pass/fail 的
    # 记录，这里理论上不会到；但保留脚本自测回落作为防御，防止边界情况
    #（如工具层 success=True 但输出无 pass 证据）把真跑通过的 .py 自测判成
    # "结果不确定"。
    if verdict is None:
        try:
            from .verify_claim import _selftest_evidence_ok
            if _selftest_evidence_ok(ctx, getattr(ctx, "tool_results", None)):
                return "通过（脚本自测：改动后的 .py 自测已跑通过）", True, open_items
        except Exception:
            pass
    return f"结果不确定：{line}", not needs_run, []
    # 注：verify_claim.verification_runs 已按发生顺序返回；
    # "验证是否晚于最后一次写文件"由 verify_claim 的证据门负责（本卡只如实转述）。


def _open_items(ctx: Any, exit_reason: str, ver_open: List[str]) -> List[str]:
    items: List[str] = []
    # 1) 计划里还挂着的步骤
    pending = [
        str(getattr(s, "description", "") or "").strip()
        for s in (getattr(ctx, "plan", None) or [])
        if getattr(s, "status", "") == "pending"
    ]
    pending = [p for p in pending if p]
    if pending:
        items.append("未完成步骤：" + "；".join(pending[:3]) + ("…" if len(pending) > 3 else ""))
    # 2) 验证相关
    items.extend(ver_open)
    # 3) 退出原因（只映射没做完的）
    reason = str(exit_reason or "")
    if reason and reason not in _COMPLETE_EXITS:
        human = _EXIT_OPEN_ITEMS.get(reason)
        if human:
            items.append(human)
    # 去重保序 + 上限
    out: List[str] = []
    for it in items:
        it = it.strip()
        if it and it not in out:
            out.append(it)
    return out[:4]


def build_facts(ctx: Any, exit_reason: str = "") -> AnswerFacts:
    """从账本抽四类事实。永不抛（最差返回空事实，不阻塞收尾）。"""
    try:
        task = extract_display_task(
            getattr(ctx, "_goal_anchor", "") or getattr(ctx, "task_description", "")
        )
        artifacts = _artifact_paths(ctx)
        arts: List[Dict[str, Any]] = []
        for p in artifacts:
            size = 0
            try:
                size = os.path.getsize(p) if os.path.exists(p) else 0
            except Exception:
                size = 0
            arts.append({"path": p, "bytes": size, "verified": False})
        ver_line, ver_ok, ver_open = _verification_facts(ctx, artifacts)
        items = _open_items(ctx, exit_reason, ver_open)
        reason = str(exit_reason or "")
        hard_fail = reason in _HARD_FAIL_EXITS or reason.startswith("middleware_kill")
        complete = (not hard_fail) and ver_ok
        return AnswerFacts(
            task=task,
            status="completed" if complete else "partial",
            artifacts=arts,
            verification=ver_line,
            verification_ok=ver_ok,
            open_items=items,
        )
    except Exception as e:  # 事实抽取失败不能影响收尾
        logger.debug(f"answer_card 事实抽取失败: {e}")
        return AnswerFacts()


# ════════════════════════════════════════════════════════════════
# 三、渲染
# ════════════════════════════════════════════════════════════════

def _fmt_bytes(n: int) -> str:
    try:
        n = int(n or 0)
    except Exception:
        return ""
    if n <= 0:
        return ""
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _headline(facts: AnswerFacts) -> str:
    lead = "已完成" if facts.status == "completed" else "部分完成"
    task = facts.task.strip()
    if task:
        head = f"{lead}：{task}"
    else:
        head = lead
    n = len(facts.artifacts)
    if n:
        head += f"（写入 {n} 个文件）"
    return head


def _artifact_lines(facts: AnswerFacts) -> str:
    parts = []
    for a in facts.artifacts[:5]:
        size = _fmt_bytes(a.get("bytes", 0))
        parts.append(f"{a['path']}" + (f"（{size}）" if size else ""))
    if len(facts.artifacts) > 5:
        parts.append(f"…另 {len(facts.artifacts) - 5} 个")
    return "；".join(parts)


def render_card(facts: AnswerFacts, raw_text: str, shape: AnswerShape) -> str:
    """按形态渲染。user_facing 且无产物 → 原样返回（闲聊不加表格）。"""
    raw = str(raw_text or "").strip()
    if not raw:
        return ""
    has_facts = bool(facts.artifacts or facts.open_items or not facts.verification_ok)
    # 正常答复 + 无任何事实 → 一个字都不改
    if shape is AnswerShape.USER_FACING and not facts.artifacts:
        if not facts.open_items:
            return raw
        # 有未完成项时只在末尾补一行，不改正文
        return raw + "\n\n【没做】" + "；".join(facts.open_items)

    lines: List[str] = []
    if shape is AnswerShape.USER_FACING:
        # 正常答复：正文在前，事实作页脚
        lines.append(raw)
        lines.append("")
        if facts.artifacts:
            lines.append(f"【产物】{_artifact_lines(facts)}")
        lines.append(f"【验证】{facts.verification}")
        if facts.open_items:
            lines.append("【没做】" + "；".join(facts.open_items))
        return "\n".join(lines)

    # self_talk / process_log：先给结论卡，再折叠保留原文（绝不吞回答）
    lines.append(f"【结论】{_headline(facts)}")
    if facts.artifacts:
        lines.append(f"【产物】{_artifact_lines(facts)}")
    lines.append(f"【验证】{facts.verification}")
    lines.append("【没做】" + ("；".join(facts.open_items) if facts.open_items else "无"))
    if has_facts or raw:
        lines.append("")
        lines.append("── 模型原始说明（折叠保留）──")
        lines.append(raw)
    return "\n".join(lines)


@dataclass
class AnswerCard:
    shape: str
    text: str
    raw: str
    facts: AnswerFacts

    def to_dict(self) -> Dict[str, Any]:
        return {
            "shape": self.shape,
            "text": self.text,
            "facts": self.facts.to_dict(),
        }


def finalize_answer(ctx: Any, exit_reason: str = "") -> Optional[AnswerCard]:
    """收尾统一入口：读 final_answer → 判形态 → 拼事实 → 出答复。

    - 不修改 `ctx.final_answer`（现有多道门/测试仍以它为输入）；
    - 返回 None 表示"没有答复可成形"，调用方回退原逻辑；
    - 永不抛。
    """
    try:
        raw = str(getattr(ctx, "final_answer", "") or "").strip()
        if not raw:
            return None
        shape = classify_answer(raw, ctx)
        facts = build_facts(ctx, exit_reason)
        # 模型嘴上说"验证/测试通过"，账本里却没有验证器记录 → 卡上直接点破。
        # 不覆盖模型原文，只在【没做】里加一条事实（正文与事实并排，用户自己判断）。
        if not facts.verification_ok:
            try:
                from .verify_claim import claims_suite_verification, claims_verification
                if claims_verification(raw) or claims_suite_verification(raw):
                    _item = "模型声称已验证/测试通过，但账本里没有验证器运行记录"
                    if _item not in facts.open_items:
                        facts.open_items = (facts.open_items + [_item])[:4]
                    facts.status = "partial"
            except Exception:
                pass
        text = render_card(facts, raw, shape)
        if not text:
            text = raw
        return AnswerCard(shape=shape.value, text=text, raw=raw, facts=facts)
    except Exception as e:
        logger.debug(f"finalize_answer 跳过（回退原答复）: {e}")
        return None
