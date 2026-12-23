"""共享文本工具 — LLM 输出净化 + 显示层文本整形 (单一来源)

2026-09-20 审计: <thinking> 剥离此前散落在 js_workflow 局部, 主会话收尾路径
完全没有 — 系统提示要求 LLM "输出推理在 <thinking> 标签", 会话在中间被
middleware kill / 轮次耗尽时, 思考碎片原样混进 final_answer (Baidu 热搜会话
实测) 或被注入 JS workflow 下一阶段任务文本 (GitHub 分析 workflow 实测)。

2026-10-26 追加（答复可读性 / 目标行修正）:
  - `extract_display_task()` — 从 task_description 里剥掉 `<之前的对话>` /
    `<任务接续>` / 父代理上下文等包裹，只留"这次要干什么"。
    事故: CLI 目标行显示 `▸ 目标 · <之前的对话>`（events.py 直接 [:80] 截断）。
  - `humanize_tool_intent()` — 步骤行标题用"工具在干嘛"，不再用模型思考碎片。
    事故: `✓ 用户说的是"继续上次…"` 被当成工具标题重放。
"""
import json
import os
import re

_THINKING_PAIR_RE = re.compile(r"<thinking>.*?</thinking>", re.DOTALL)

# 这些块是"上下文包裹"，不是任务本身；显示/目标行必须剥掉。
_CTX_TAGS = ("之前的对话", "上次已经做过的探查", "任务接续", "goal_round")
_CTX_BLOCK_RES = tuple(
    re.compile(rf"<{t}>.*?</{t}>", re.DOTALL) for t in _CTX_TAGS
)
# 必须行首: 提示词里会**提到** `<当前任务>`（"当前任务以消息末尾的 <当前任务> 为准"），
# 旧写法会把那句说明当成块起点，截出半截指令当任务（2026-10-26 真机目标行乱码）。
_TASK_BLOCK_RE = re.compile(r"^[ \t]*<当前任务>\s*(.*?)\s*</当前任务>", re.DOTALL | re.MULTILINE)
# 续接口径: `-c` 的本体是"继续上次未完成任务", 真任务在 <任务接续> 块的
# `原任务: …` 行。显示行/答复标题要取原任务, 否则永远显示"继续上次未完成任务"。
_CONT_BLOCK_RE = re.compile(r"<任务接续>(.*?)</任务接续>", re.DOTALL)
_CONT_TASK_RE = re.compile(r"^\s*原任务\s*[:：]\s*(.+)$", re.MULTILINE)
_ANY_TAG_RE = re.compile(r"</?[A-Za-z][^>]{0,40}>")
_META_LINE_RE = re.compile(
    r"^\s*(?:[（(](?:以上|这是|当前任务|历史|接着|若当前任务)"
    r"|你: |助手: |Assistant:|User:"
    # 2026-11-22: 验证续跑修复指令是脚手架，不是任务标题
    r"|验证未通过[（(]|上次失败原因[:：]|用户补充指示[:：]"
    r"|只补缺的|补齐证据[（(]|修完重跑验证器)"
)
_PARENT_CTX_HEAD = "## Parent Agent Context"


def strip_thinking_blocks(text: str) -> str:
    """剥离 LLM 输出里的 <thinking> 块 (含未闭合尾段)。

    - 成对块整体删除; 尾部未闭合 <thinking>... (LLM 截断残留) 截断丢弃。
    用于: 最终答案定稿前 / 跨阶段上下文注入前 / 子代理结果回传前。
    """
    if not text:
        return ""
    out = _THINKING_PAIR_RE.sub("", str(text))
    i = out.rfind("<thinking>")
    if i != -1:
        out = out[:i]
    return out.strip()


def _shorten(text: str, limit: int = 80) -> str:
    """按句读/词边界截断，避免在单词或标签中间砍。"""
    t = " ".join(str(text or "").split())
    if len(t) <= limit:
        return t
    cut = t[:limit]
    # 优先在标点/空格处收尾（只回看 20 字，避免整句被砍掉）
    span = cut[max(0, limit - 20):]
    for mark in ("。", "！", "？", ". ", "! ", "? ", "；", ";", "，", ",", " "):
        i = span.rfind(mark)
        if i != -1:
            return cut[: max(0, limit - 20) + i + len(mark)].rstrip() + "…"
    return cut.rstrip() + "…"


def extract_display_task(text: str, limit: int = 80) -> str:
    """从任务描述里抽"这次要干什么"，剥掉历史/续接/父上下文包裹。

    处理顺序:
      1. 有 `<当前任务>…</当前任务>` → 只取块内（历史在块外，天然丢弃）；
      2. 否则删掉 `<之前的对话>` / `<上次已经做过的探查>` / `<任务接续>` / `<goal_round>` 块；
      3. 切掉父代理上下文（`## Parent Agent Context` 之后全是背景，不是任务）；
      4. 去掉残留标签、我们追加的说明行，压成一行并按句读截断。
    永不抛；抽不出返回 ""（调用方回退原文）。
    """
    try:
        s = str(text or "").strip()
        if not s:
            return ""
        m = _TASK_BLOCK_RE.search(s)
        if m:
            s = m.group(1)
        elif s.lstrip().startswith("<当前任务>"):
            # 2026-11-22: 半截 <当前任务>（验证续跑把标签截断，无闭合标签）——
            # 旧 _TASK_BLOCK_RE 要求闭合，导致清洗直接放行，污染 ▸ 目标/摘要。
            # 无闭合时取标签之后的全部正文，再走后面的脚手架行过滤。
            s = s.lstrip()[len("<当前任务>"):].strip()
        else:
            # `-c` 续接: 显示原任务，不显示"继续上次未完成任务"这句壳
            cm = _CONT_BLOCK_RE.search(s)
            tm = _CONT_TASK_RE.search(cm.group(1)) if cm else None
            if tm and tm.group(1).strip():
                s = tm.group(1)
            else:
                for rx in _CTX_BLOCK_RES:
                    s = rx.sub(" ", s)
                head = s.find(_PARENT_CTX_HEAD)
                if head != -1:
                    s = s[:head]
        s = _ANY_TAG_RE.sub(" ", s)
        lines = []
        for ln in s.splitlines():
            ln = ln.strip()
            if not ln or _META_LINE_RE.match(ln):
                continue
            lines.append(ln)
        s = " ".join(lines)
        s = " ".join(s.split())
        return _shorten(s, limit)
    except Exception:
        return ""


# ── 步骤行"人话标题" ──────────────────────────────────────────────

_TOOL_VERBS = {
    "read_file": "读", "write_file": "写", "edit_file": "改",
    "execute_shell": "执行", "execute_python": "跑",
    "search_files": "找",  # 2026-12-20: search_code 已并入 search_files (别名), 旧标签删除
    "web_search": "搜", "fetch_url": "抓取",
    "task": "派子代理", "orchestrate": "并行编排",
    "update_goal": "收尾", "read_agent_history": "翻子代理流水",
    "wait_agent": "等子代理", "list_agents": "看子代理",
}
_PATH_TOOLS = {"read_file", "write_file", "edit_file"}
_QUERY_KEYS = ("query", "pattern", "url", "description", "prompt", "command", "code")


def _tool_args(tc: dict) -> dict:
    args = (tc or {}).get("function", {}).get("arguments")
    if isinstance(args, dict):
        return args
    if isinstance(args, str) and args.strip():
        try:
            parsed = json.loads(args)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


# 这些标记说明请求里有\"上下文包裹\"（续接/切会话/子代理），屏幕回显只要任务本体。
_WRAPPER_MARKERS = (
    "<当前任务>", "<之前的对话>", "<上次已经做过的探查>",
    "<任务接续>", "## Parent Agent Context",
)


def display_request_text(text: str, limit: int = 120) -> str:
    """屏幕回显用：有上下文包裹时只显示任务本体，不把内部提示词喷给用户。

    普通请求原样返回（保留换行/标签）；只有命中包裹标记才抽取。抽不出回退原文。
    """
    t = str(text or "")
    if not any(m in t for m in _WRAPPER_MARKERS):
        return t
    try:
        return extract_display_task(t, limit=limit) or t
    except Exception:
        return t


def humanize_tool_intent(tool_calls, limit: int = 80) -> str:
    """把一批工具调用压成"人在干嘛"的一行标题（最多两件）。

    例: `write_file` → "写 hello.md"；`execute_shell` → "执行 pytest -q"。
    取不到参数时退回工具名，**绝不回退到模型思考文本**（那是 2026-10-26 的
    现场 bug：步骤标题变成 `用户说的是"继续上次…"`）。
    """
    parts = []
    try:
        for tc in (tool_calls or [])[:2]:
            name = str((tc or {}).get("function", {}).get("name", "") or "").strip()
            if not name:
                continue
            verb = _TOOL_VERBS.get(name, name)
            args = _tool_args(tc)
            target = ""
            if name in _PATH_TOOLS:
                p = args.get("path") or args.get("file_path") or args.get("filepath") or ""
                target = os.path.basename(str(p)) if p else ""
            else:
                for k in _QUERY_KEYS:
                    v = args.get(k)
                    if v:
                        target = " ".join(str(v).split())
                        break
            if name in ("execute_shell", "execute_python") and target:
                target = target.splitlines()[0]
            head = f"{verb} {target}".strip() if target else verb
            parts.append(head[:48])
    except Exception:
        pass
    return _shorten(" · ".join(parts), limit)

# ── 2026-11-30 T1a (P0-6 压缩回放高价值事实保护, ARC-14 取证 §4) ─────────────
# ARC-14 题: agent 15 秒内挖到「12 格 DIFF, 坐标 rows 0–1 / cols 13–18」, 但
# TruncationMiddleware 把旧工具结果改写成「仅保留摘要」桩后, 这条**自己最好的
# 发现**跟原文一起被抹掉 → 模型无从引用, 44 条探针全部从头重推。
# 事实锚提取器从原始结果里抠「坐标结构行 + 结论行」, 挂进截断占位符。
# 口径: 宁缺勿误杀 — 不命中的行不提取; 系统回执行 (✅ 已写入…) 不算发现。

_FACT_COORD_RE = re.compile(r"\(\s*\d{1,4}\s*,\s*\d{1,4}\s*\)")
_FACT_RANGE_RE = re.compile(
    r"\d+\s*[-–~～]\s*\d+\s*(?:行|列|rows?|cols?|格|cells?)", re.IGNORECASE)
_FACT_VERDICT_MARKERS = (
    "diff", "不一致", "违背", "violation", "violates", "contradict",
    "fail", "pass", "通过", "未通过", "断言", "assert", "残块", "错误",
)
_FACT_MAX_ANCHORS = 4       # 每结果最多挂几条
_FACT_LINE_LIMIT = 160      # 单行截断
_FACT_TOTAL_LIMIT = 480     # 总预算 (截断占位符必须仍"短", 不能本末倒置)


def _fact_line_compact(line: str) -> str:
    """坐标元组超 12 个 → 保留前 12 + 「…(+N 坐标)」, 防单行锚撑爆预算。"""
    coords = _FACT_COORD_RE.findall(line)
    if len(coords) <= 12:
        return line
    out = line
    for c in coords[12:]:
        out = out.replace(c, "", 1)
    return out.strip() + f"…(+{len(coords) - 12} 坐标)"


def extract_fact_anchors(raw_text: str) -> list:
    """从原始工具结果里提取高价值事实锚 (≤4 条, 总长 ≤480 字符)。

    命中判据 (行级, 高精度, 纯文本):
      ① 行内含 ≥2 个坐标元组 `(r,c)` — 坐标结构 (DIFF 清单/残块位置);
      ② 行内含 数值区间 + 行列/格 量词 — 范围结论 ("rows 0–1, cols 13–18");
      ③ 行内含结论标记 (diff/违背/FAIL/PASS/通过/未通过…) 且带具体数字 — 结论行。
    系统回执行 (以 ✅ 已 / ❌ 已 开头) 不算发现, 跳过。
    空输入 / 纯标记 / 已是 [已截断] 占位 → [] (调用方走无锚分支)。
    env `XIAOLEI_FACT_ANCHOR=0` → 全关 (回滚老行为)。
    """
    if os.environ.get("XIAOLEI_FACT_ANCHOR", "").strip() == "0":
        return []
    if not raw_text or not isinstance(raw_text, str):
        return []
    t = raw_text.strip()
    if not t or t.startswith("[已截断"):
        return []
    out: list = []
    total = 0
    for line in t.splitlines():
        s = line.strip()
        if not s or len(s) > 400 or s.startswith(("✅ 已", "❌ 已")):
            continue
        low = s.lower()
        n_coords = len(_FACT_COORD_RE.findall(s))
        _hit = (
            n_coords >= 2
            or _FACT_RANGE_RE.search(s) is not None
            or (any(m in low for m in _FACT_VERDICT_MARKERS) and re.search(r"\d", s))
        )
        if not _hit:
            continue
        anchor = _fact_line_compact(s)[:_FACT_LINE_LIMIT]
        if anchor and anchor not in out:
            out.append(anchor)
            total += len(anchor)
            if len(out) >= _FACT_MAX_ANCHORS or total >= _FACT_TOTAL_LIMIT:
                break
    return out
