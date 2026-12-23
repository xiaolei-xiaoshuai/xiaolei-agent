"""澄清回复里的编号选项解析 — core 侧零 UI 的选项结构化 (2026-10-07 P1+P2)。

根因: ClarificationMiddleware 中断后只回纯文本 "需要您的确认:...", CLI 层拿不到
结构化选项, 只能自由文本回显, 用户得在文本里手挑编号再打一遍。本模块把
≥2 条编号行的回复解析成 (question, options), 由中间件写进 ctx、run_react
返回 dict、WorkAgent metadata 一路传到 CLI 弹窗 (cli/popups.py) 消费。

架构红线 (用户批准): core 不 import 任何 UI (curses/prompt_toolkit/cli.*),
本文件只依赖标准库 re; cli→core 方向依赖允许。
并发契约 (2026-10-07 三方并行): 本文件归 P1+P2 负责, 其他两路不得改动。
"""
import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

# 编号行: "1. xxx" / "1、xxx" / "1) xxx" / "1）xxx" (允许行首缩进, 1-2 位数字)
_NUMBERED_LINE = re.compile(r"^\s*(\d{1,2})[.、)]\s*(\S.*)$", re.MULTILINE)

# final_answer 固定前缀 (react_core.py / CLI 文本兜底都依赖它)
_QUESTION_PREFIX = "需要您的确认："

# ── P0-1 方案选项带 preview/diff (2026-11-10) ────────────────────────────────
# LLM 在编号选项后可内嵌预览, parse 抽出 {"label","description","preview"} 三件套
# 交给 CLI 弹窗渲染 — core 只产结构化数据, 零 UI (架构红线不变)。三种写法:
#   ① 行内「（预览 diff）」/「(预览 python)」+ 其后缩进行的 diff / 代码块
#   ② 行内「（预览）」后紧跟 fenced 代码块 (```lang ... ```)
#   ③ 选项块内单独一行 <!-- preview: diff --> 后跟 fenced 代码块
# 老格式 (无标记) 零变化: description 恒 ""、preview 键不出现。
_INLINE_PREVIEW = re.compile(
    r"（\s*预览\s*[:：]?\s*([A-Za-z0-9_+/-]*)\s*）|\(\s*预览\s*[:：]?\s*([A-Za-z0-9_+/-]*)\s*\)")
_PREVIEW_HTML_COMMENT = re.compile(r"\s*<!--\s*preview\s*[:：]\s*([A-Za-z0-9_+/-]*)\s*-->")
_FENCE = re.compile(r"^[ \t]*(```|~~~)[ \t]*(\S*)[ \t]*$")
_DIFF_HEAD = ("---", "+++", "@@", "+", "-", "diff ", "index ")
_PREVIEW_MAX_CHARS = 20000          # 单选项预览字符上限 (渲染层再按行截)
_PREVIEW_CAP_MARK = "\n… (预览过长, 已截断)"


def _strip_inline_marker(line: str) -> Tuple[str, Optional[str]]:
    """去掉行内预览标记, 返回 (剩文本, kind 或 None)。无标记 → (原行, None)。

    显式语言/diff 标记保留 kind; 无标记种 (裸「（预览）」) 返回 kind="" —
    调用方在收集预览体时按 "fence 语言 → diff 兜底" 决议。
    """
    m = _INLINE_PREVIEW.search(line)
    if not m:
        return line, None
    kind = (m.group(1) if m.group(1) is not None else m.group(2))
    kind = (kind or "").strip()
    rest = (line[: m.start()] + " " + line[m.end():]).strip()
    return rest, kind


def _collect_preview(lines: List[str], pos: int, kind: str) -> Tuple[Optional[dict], int]:
    """从 lines[pos] 起收集预览块, 返回 (preview_dict 或 None, 消费到的行号)。

    收集规则 (顺序优先, 命中即止):
      - 当前行是 fence 起始 → 读到配对的 fence 收尾, kind 缺省取 fence 语言;
      - 当前行非 fence → 吃后续**缩进行** (空格/tab 开头) 为 diff 正文,
        kind 缺省 "diff"。
    预览体为空 → (None, 0); 字符超上限截断并打截断标记。
    """
    i = pos
    kind = kind or None
    # 跳过 pos 起连续空行 (编号行与预览体之间允许空行)
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and _FENCE.match(lines[i]):
        fence_char = _FENCE.match(lines[i]).group(1)
        if not kind:
            kind = _FENCE.match(lines[i]).group(2) or None
        i += 1
        body: List[str] = []
        while i < len(lines):
            close = _FENCE.match(lines[i])
            if close and close.group(1) == fence_char:
                i += 1
                break
            body.append(lines[i])
            i += 1
        # 配对的 fence 首/尾行从预览体里剔掉: kind 已单独记录, 渲染层不再画
        # 裸 ``` 栅栏 (diff 语义是 +/- 行, fence 只是 LLM 侧的包装语法)
        if body and body[0].lstrip().startswith(fence_char * 3):
            body.pop(0)
        while body and body[-1].lstrip().startswith(fence_char * 3):
            body.pop()
    else:
        if not kind:
            kind = "diff"
        body = []
        while i < len(lines):
            ln = lines[i]
            if ln.strip() and not ln.startswith((" ", "\t")):
                break   # 下一行顶格非缩进 → 预览块结束
            if ln.strip():
                body.append(ln)
            i += 1
    # 去公共缩进 (LLM 常把预览块整体缩进 2 空格, diff 语义是行首 +- 开头):
    # 按非空行公共前缀剥, 顶格 diff 行 (-/+ 开头) 保持行首语义
    indents = [len(ln) - len(ln.lstrip(" ")) for ln in body if ln.strip()]
    pad = min(indents) if indents else 0
    if pad:
        body = [ln[pad:] if len(ln) >= pad else "" for ln in body]
    body = [ln.rstrip() for ln in body]
    while body and not body[-1].strip():
        body.pop()
    text_body = "\n".join(body)
    if not text_body:
        return None, 0
    return ({"kind": kind or "diff",
             "text": text_body[:_PREVIEW_MAX_CHARS] +
             (_PREVIEW_CAP_MARK if len(text_body) > _PREVIEW_MAX_CHARS else "")}, i)


def _build_options(text: str, matches: list) -> List[dict]:
    """把编号行 + 其间的预览标记解析成 [{"label","description","preview"}]。

    老格式零变化: 无标记时 description="" 且 preview 键不出现。
    description = 编号行去掉预览标记后的行尾文本 + 选项块内顶格非预览行 (最多 3 行)。
    """
    options: List[dict] = []
    for idx, m in enumerate(matches):
        this_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        block = text[m.end():this_end].splitlines()
        label_text, kind = _strip_inline_marker(m.group(0).strip())
        preview: Optional[dict] = None
        consumed = 0
        if kind is not None:
            # 标记在编号行本身 → 预览体从下一行开始; kind="" = 无标记种,
            # 收集时按 fence 语言/diff 兜底
            preview, consumed = _collect_preview(block, 0, kind)
        if preview is None:
            # ③ HTML 注释标记: 块内单独一行, 其后预览体 (fence 或缩进 diff)
            for j, ln in enumerate(block):
                cm = _PREVIEW_HTML_COMMENT.search(ln)
                if cm:
                    preview, _consumed = _collect_preview(block, j + 1, cm.group(1) or "")
                    consumed = _consumed
                    break
        desc_parts: List[str] = []
        for ln in block[consumed:]:
            s = ln.strip()
            if not s:
                continue
            if ln.startswith((" ", "\t")):
                break   # 未消费的缩进行 = 残留预览体, 不进描述
            if _FENCE.match(ln) or _PREVIEW_HTML_COMMENT.search(ln):
                continue
            desc_parts.append(s)
            if len(desc_parts) >= 3:
                break
        opt: dict = {"label": label_text, "description": " ".join(desc_parts)}
        if preview is not None:
            opt["preview"] = preview
        options.append(opt)
    return options


def parse_numbered_options(text: str) -> tuple[str, list]:
    """返回 (question, options); 无 ≥2 条编号项时 options=[]。

    - question = 首条编号行之前的文本, 去掉前导 "需要您的确认：" 前缀并 strip
    - options  = [{"label", "description", ("preview",)}, ...] 按出现顺序;
      label 保留原始编号行文本 (去掉行内预览标记, 弹窗编号列表 / "补充信息：" 重跑都靠它)
      preview 仅在 LLM 内嵌了预览块时出现 (P0-1, 2026-11-10): {"kind","text"}
    - 不足 2 条编号行不值得打断用户 ⇒ 返回 (清理后的原文, [])
    """
    text = text or ""
    matches = list(_NUMBERED_LINE.finditer(text))
    if len(matches) < 2:
        return (text.strip(), [])
    question = text[: matches[0].start()].strip()
    if question.startswith(_QUESTION_PREFIX):
        question = question[len(_QUESTION_PREFIX):].strip()
    options = _build_options(text, matches)
    return (question, options)


def parse_clarified_options(text: str) -> tuple[str, list]:
    """parse_numbered_options 的 CLI 便捷别名 (cli/popups.py 再导出给消费方)。"""
    return parse_numbered_options(text)


# ── P0-3 方案选完的回路 (2026-11-10): PickedOption 结构化回传 ───────────────
# 用户选完一个方案后, 回路不只是"返回 label 字符串", 而是:
#   accepted — 原样接受 (LLM 侧直接消费)
#   edited   — 用户改了 label 文本 (LLM 用改后的, 注明"用户修改")
#   rejected — 用户驳回 (LLM 换方案, 不重跑原方案)
# core 只产结构化数据 (架构红线: 零 UI); 弹窗的确认/编辑交互在 cli 层。
PICK_ACTION_ACCEPTED = "accepted"
PICK_ACTION_EDITED = "edited"
PICK_ACTION_REJECTED = "rejected"
# 2026-12-05 P3: 质检弹窗第 3 项 — 同 token 连续 N 轮 spec 门 FAIL 后，
# 用户裁决放行 spec 缺失，标记 spec 未验证，不作完成凭证。
PICK_ACTION_ACCEPT_PASS_SPEC = "accepted_pass_spec"


@dataclass(frozen=True)
class PickedOption:
    """select_option 的完整回传 (P0-3)。

    老调用兼容: `.label` 属性让 "补充信息：<label>" 拼串的场景零改;
    `.action` 缺省 accepted — 不消费回路的调用方行为不变 (红线③)。
    """
    label: str
    description: str = ""
    preview: Optional[dict] = None
    action: str = PICK_ACTION_ACCEPTED
    original_label: str = ""   # edited 时存改前 label

    @property
    def is_accepted(self) -> bool:
        return self.action == PICK_ACTION_ACCEPTED

    @property
    def is_edited(self) -> bool:
        return self.action == PICK_ACTION_EDITED

    @property
    def is_rejected(self) -> bool:
        return self.action == PICK_ACTION_REJECTED

    def __str__(self) -> str:
        """老调用契约 (红线③): f"补充信息：{sel}" / str(sel) 直接给 label,
        行为与 P0-3 前 (返回 label 字符串) 逐字等价。"""
        return self.label

    def as_followup(self) -> str:
        """拼进澄清回复的 "补充信息：" 段 (cli 层消费, 保持文本形态)。"""
        if self.action == PICK_ACTION_REJECTED:
            return f"（驳回）用户不选 {self.original_label or self.label}"
        if self.action == PICK_ACTION_EDITED:
            return f"（用户修改）{self.label}"
        return self.label


__all__ = ["parse_numbered_options", "parse_clarified_options", "PickedOption",
          "PICK_ACTION_ACCEPTED", "PICK_ACTION_EDITED", "PICK_ACTION_REJECTED",
          "PICK_ACTION_ACCEPT_PASS_SPEC"]
