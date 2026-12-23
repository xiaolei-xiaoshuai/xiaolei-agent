"""跨回合上下文整形 — 历史在前、当前任务在后、脚手架不进 LLM 输入 (2026-11-01)

## 事故（网页信任模式，2026-11-01 13:04 现场）

同一会话第二次开口（`搜索百度热搜。`）被答成"收到，目标已收尾"，第一条
（`搜索百度的搜`）也被做成了"列出当前目录下的文件"。用户看到的不是不会做，
而是**照着上下文最后一条"给模型的指令"做完了**：

    sessions/<sid>.json 里的历史尾巴 =
        <goal_round> Objective: /orchestrate 列出当前目录下的文件 …（另一轮的旧目标）
        [tool] ls / find / write_file …
        [user] 【系统观察】✅ 交付物验证通过！…任务已完成，请直接调用 update_goal(action='complete') 结束

`react_core` 旧实现是 `messages = [system, user] + history`
（react_core.py 原 3154-3186），历史排在**当前用户消息之后** —— 模型服从的是
"最后读到的那句指令"，于是调用 `update_goal` 收尾，把三天前的交付物当成这轮的成果。

## 为什么 CLI 不复现（`/switch` 到别的 C 线还能接着干）

CLI 早就在 2026-10-22 dive 真机踩过同一坑，修法在
`cli/handlers/chat_handler.py::_prior_conversation_block` + `_task_description_with_prior`：

  · 历史只取**真实 user/assistant 人话**，包成 `<之前的对话>` 放**前面**；
  · 当前这句话包成 `<当前任务>` 放**最后**；
  · 再追加一句"以上 <当前任务> 才是本次要执行的事，忽略历史里的旧目标"。

本模块把那套语义抽成纯函数（单一来源），react_core 只负责调用；
CLI 侧的行为保持不变（它自己的上下文块仍由 chat_handler 组装）。

## 三条硬规则

1. 顺序：`system → 历史（清洗后，含在当前 user 消息里）→ 本轮流水`；
2. 历史只留真实人话：`<goal_round>` / `【系统观察】` / 工具行 / 空 assistant /
   重复落账一律丢；
3. 历史在场时，当前消息尾部追加锚点：本次要执行的是 `<当前任务>`，
   历史里的"任务已完成 / 请调用 update_goal"属于已收尾的旧回合。

纯函数、无 IO、无全局状态 —— 便于回归守卫生成"构造历史 → 断言顺序"的用例。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

# 历史里这些 user 行是"系统脚手架"，不是用户说过的话。
# 与 `text_utils._CTX_TAGS` 同源语义（那边管显示层剥标签，这边管 LLM 输入）。
SCAFFOLD_PREFIXES = (
    "<goal_round>",
    "<goal_resume>",
    "<forced_instructions>",
    "<warnings>",
    "<execution_status>",
    "<current_date>",
    "<任务接续>",
    "<之前的对话>",
    "<上次已经做过的探查>",
    "【系统观察】",
    "【系统强制指令】",
    "【质量改进】",
    "【二次改进】",
)

# 只对 user 行生效：这些是"写给模型的指令"，不是用户原话
SCAFFOLD_SUBSTRINGS = (
    "请直接调用 update_goal",
    "允许调用 update_goal",
)

# 最多回放多少条真实消息（≈ 4 轮对话）；再往前对"理解指代"没有边际收益，
# 只会把上下文预算烧在旧任务上。
PRIOR_MSG_LIMIT = 8
_PRIOR_PER_MSG_CHARS = 400
_PRIOR_TOTAL_CHARS = 2400
_PRIOR_CONTENT_CAP = 2000

# 2026-11-08 orca 现场根因②: 短任务（≤N 字）+ 重历史 时指代消解失效。
# "你来跑吧"（4 字）前后挂几百字 <之前的对话>（github/orca 两条线），
# 模型把指代宾语解析到"最近活跃的旧任务"而非当前要推进的 DAG。
# 修法: 任务短 + 历史提及了具体项目路径/文件 → 在 wrap 尾部追加
# "指代锚定"指令, 明确告诉模型当前任务必须绑定历史里**最近一次交付物**
# （而非任一条旧记录），且不得跨项目挪用。
_SHORT_TASK_CHARS = 20  # ≤20 字视为"短任务"（指代敏感区）


def is_scaffold(msg: Any) -> bool:
    """该条历史是否"脚手架/工具流水"，不该进下一轮的 LLM 输入。"""
    if not isinstance(msg, dict):
        return True
    role = str(msg.get("role") or "").strip().lower()
    if role not in ("user", "assistant"):
        return True  # tool 行 / 空角色
    if msg.get("tool_calls"):
        return True  # assistant + tool_calls 必须与 tool 行成对，单拎出来会 400
    content = str(msg.get("content") or "").strip()
    if not content:
        return True
    for prefix in SCAFFOLD_PREFIXES:
        if content.startswith(prefix):
            return True
    if role == "user":
        for marker in SCAFFOLD_SUBSTRINGS:
            if marker in content:
                return True
    # 原始 JSON chunk 残片（content 空 + 悬空 tool_call 的另一形态）
    if content.startswith("{") and '"tool_calls"' in content:
        return True
    return False


def split_turn_history(
    history: Optional[List[Dict[str, Any]]], turn_start: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """把"跨回合历史"切成 (上一轮及更早, 本轮流水)。

    `turn_start` 是本轮开始时 `ctx._conversation_history` 的长度，由
    `run_react` 读 `sessions/<sid>.json` 那一刻记下。越界（压缩重写过列表）
    时整体当本轮流水，宁可少回放历史，也不能把界切错。
    """
    hist = list(history or [])
    try:
        start = int(turn_start or 0)
    except (TypeError, ValueError):
        start = 0
    if start < 0 or start > len(hist):
        start = 0
    return hist[:start], hist[start:]


def sanitize_prior_turns(
    msgs: Optional[List[Dict[str, Any]]], limit: int = PRIOR_MSG_LIMIT,
) -> List[Dict[str, Any]]:
    """只留真实 user/assistant 人话；连续重复（多路径重复落账）只留一条。"""
    out: List[Dict[str, Any]] = []
    for m in (msgs or []):
        if is_scaffold(m):
            continue
        role = str(m.get("role")).strip().lower()
        content = str(m.get("content") or "").strip()[:_PRIOR_CONTENT_CAP]
        if not content:
            continue
        if out and out[-1]["role"] == role and out[-1]["content"] == content:
            continue
        out.append({"role": role, "content": content})
    if limit and limit > 0:
        out = out[-limit:]
    return out


def prior_transcript(
    msgs: Optional[List[Dict[str, Any]]],
    per_msg: int = _PRIOR_PER_MSG_CHARS,
    total: int = _PRIOR_TOTAL_CHARS,
) -> str:
    """把历史压成 `你: … / 助手: …` 的纯文本（给 `<之前的对话>` 块用）。"""
    lines: List[str] = []
    for m in sanitize_prior_turns(msgs):
        who = "你" if m["role"] == "user" else "助手"
        text = " ".join(str(m["content"]).split())[:per_msg]
        if text:
            lines.append(f"{who}: {text}")
    body = "\n".join(lines)
    if total and total > 0 and len(body) > total:
        body = body[-total:]  # 保留最近的对话
    return body


def _prior_transcript_rows(msgs: Optional[List[Dict[str, Any]]], limit: int = 3) -> List[str]:
    """最近 `limit` 条真实 user 行，各截 120 字（给 C 项"会话历史可见性"用）。

    会话 json 里**一条真实 user 行都没有**（59/59 现场实测，用户原话全在
    `session_standard.db` 账本里，json 只存系统流水）→ 返回 []，调用方把
    真实任务文本注入 `<之前的对话>` 补上可见性。
    """
    real = [
        str(m.get("content") or "").strip()[:120]
        for m in (msgs or [])
        if isinstance(m, dict)
        and str(m.get("role")).strip().lower() == "user"
        and not is_scaffold(m)
        and str(m.get("content") or "").strip()
    ]
    return real[-limit:]


def build_prior_block(msgs: Optional[List[Dict[str, Any]]]) -> str:
    """`<之前的对话>` 上下文块；没有可用历史返回 ""。"""
    body = prior_transcript(msgs)
    if not body:
        return ""
    return (
        "<之前的对话>\n"
        f"{body}\n"
        "</之前的对话>\n"
        "（以上是同一会话里更早的轮次，只用于理解指代，**不是本次任务**；"
        "其中出现的「任务已完成 / 请调用 update_goal / 交付物验证通过」"
        "属于已经收尾的旧回合，不要照做。）"
    )


def _prior_project_anchors(prior_block: str) -> str:
    """从 <之前的对话> 块里抽最近出现的 1~3 个项目锚点（路径 / 文件名），
    用于短任务指代锚定指令。无锚点返回空串。

    2026-11-08 orca 现场: 短任务"你来跑吧"被解到 github 线而非 orca 线。
    锚点 = 历史里最近提到的具体文件/目录路径（取块尾 800 字符内的路径形
    token, 按出现顺序, 末端的更"最近"）。

    过滤规则（防误抓）:
      - 段数 ≥2（/Users/x 不算, /a/b/c 才算）—— 防 "/之前的对话" 之类单段误匹配;
      - 文件名须带已知扩展名;
      - 跳过纯中文尾段无扩展名的"路径"（多半是 XML tag 残片）。
    """
    import re
    text = str(prior_block or "")
    # 只看块内最后 800 字符（最近的对话最有指代权）
    tail = text[-800:] if len(text) > 800 else text
    # 路径形: /a/b/c (≥2 段), 段内允许 中文/数字/字母/点/短横
    paths = re.findall(r"(?<![\w/])/[\w.\-]+(?:/[\w.\-]+)+", tail)
    # 文件名形: xxx.html / xxx.md 等 (不带前导 /, 须带扩展名)
    files = re.findall(
        r"(?<![\w/.-])([\w.\-]+\.(?:html|md|py|json|txt|sh|js|ts|yml|yaml))\b",
        tail,
    )
    seen: List[str] = []
    for tok in paths[-3:] + files[-2:]:
        tok = tok.rstrip(".,;:!?，。；：！？)）】]")
        if not tok or tok in seen:
            continue
        # 路径段数 ≥2 才算（/ 后至少两个 / 分隔段）
        if tok.startswith("/") and tok.count("/") < 2:
            continue
        seen.append(tok)
    return " / ".join(seen[:3])


def wrap_current_task(task: str, prior_block: str = "") -> str:
    """历史在前、当前任务包进 `<当前任务>` 放最后（CLI 同款护栏）。

    没有历史时原样返回（不改变单轮任务的提示形态）。

    2026-11-08: 短任务（≤`_SHORT_TASK_CHARS` 字）+ 历史在场 → 尾部追加
    **指代锚定**指令（当前任务绑定历史里**最近一次交付物/项目**, 不得跨项目
    挪用旧记录当本任务交付物）。治 orca 现场"你来跑吧"被解到 github 线。
    """
    req = str(task or "").strip()
    if not prior_block:
        return req
    base = (
        f"{prior_block}\n\n"
        "<当前任务>\n"
        f"{req}\n"
        "</当前任务>\n"
        "（以上 <当前任务> 才是本轮要执行的事；<之前的对话> 只用于理解指代。"
        "若本轮消息明确要求「继续 / 接着做」，按历史里的进度继续，不要从头重做；"
        "若是新任务，忽略历史里的旧目标和旧补跑，不要把历史里的旧任务当成当前任务。）"
    )
    # 短任务指代锚定 (2026-11-08 orca 现场根因②)。
    # 仅在历史块里提到过具体项目/交付物（路径锚点）时才追加锚定指令;
    # 没有锚点的泛历史（如"帮我看目录结构"）保持旧尾注, 不改变既有提示形态。
    if len(req) <= _SHORT_TASK_CHARS:
        anchors = _prior_project_anchors(prior_block)
        if anchors:
            base += (
                f"\n【指代锚定】本轮任务很短（≤{_SHORT_TASK_CHARS}字），历史里最近的项目/交付物是："
                f"{anchors}。当前任务的指代宾语**绑定最近一次活跃的项目/交付物**"
                f"（通常是上面列出的最后一个），**不得**把历史里更早的、"
                f"已完成的其他项目（如桌面旧报告）的产出当作本轮交付物。"
            )
    return base


def assemble_messages(
    system_content: str,
    user_content: str,
    turn_msgs: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """最终消息序：system → 当前 user（含历史块）→ 本轮流水。

    纯函数，便于守护"当前任务必须排在历史之后"这条不变量。
    """
    out: List[Dict[str, Any]] = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]
    out.extend(list(turn_msgs or []))
    return out
