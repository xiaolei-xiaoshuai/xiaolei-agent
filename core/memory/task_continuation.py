"""任务衔接 — 跨会话续接被中间件强制中断的未完成任务。

根因 (2026-09-20 审计): xiaolei 每次 `xiaolei <task>` 都是全新会话。
被 LoopDetection/Clarification 等中间件 kill 的任务 (goals/*.json exit_reason=
被强中断的任务 (middleware_kill_*) 只留下快照, 没有任何续接通道 — 用户只能把
agent 最后一句 "I'll continue..." 原样粘回来, 新会话还会跑偏 (实测粘回后分析错了项目)。
Hermes 等价物: `hermes -c/--continue` (resume 最近会话)。

本模块提供纯数据层: 找最近一次未完成任务 + 生成续接上下文块,
CLI 层 (cli/cli.py -c/--continue, REPL 文本识别) 负责注入。
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

from core.paths import state_dir

# 完成类 exit_reason（与 react_core goal 持久化的"完成类收尾"集合一致）→ 不可续接。
# 其余非空 exit_reason 一律视为未完成任务（2026-09-21 放宽: 不再只认 middleware_kill）。
_COMPLETED_EXIT_REASONS = frozenset({
    "plan_completed", "completed_with_answer", "deliverable_complete",
    "agent_declared_complete",
})


def _is_unfinished_exit_reason(exit_reason: str) -> bool:
    """是否属于未完成任务的 exit_reason（任一未完成收尾, 不只 middleware_kill）。

    覆盖 idle_round_limit / llm_timeout / llm_error / llm_empty_response / round_limit /
    loop_detected / no_progress_8_rounds / missing_deliverable /
    production_gate_no_deliverable / data_reference_missing /
    agent_declared_blocked / user_aborted / interrupted …
    仅空 reason 与完成类排除。
    """
    er = str(exit_reason or "").strip()
    return bool(er) and er not in _COMPLETED_EXIT_REASONS


def _goals_dir():
    return state_dir() / "goals"


def _norm_task(text: str) -> str:
    """任务文本归一化 (比对"是不是同一件事"用)。

    会剥掉两类注入物: 续跑后缀 `（从上次断点继续…` 和 CLI 侧拼进去的上下文块
    (`<之前的对话>` / `<上次已经做过的探查>`) —— 否则同一件事因为"多了几段话"
    就比对不上, 切进会话说"继续"会认不到自己的断点。
    """
    t = " ".join(str(text or "").split())
    for marker in ("（从上次断点继续", "<之前的对话>", "<上次已经做过的探查>"):
        i = t.find(marker)
        if i > 0:
            t = t[:i]
    return t.strip().lower()


_TASK_BLOCK_MARKERS = (
    "<任务接续>", "<上次会话记录", "<之前的对话>", "<上次已经做过的探查>",
)
_CONT_SHELL_PREFIXES = (
    "继续上次未完成任务", "继续上次没做完的任务",
)


def original_task(text: str) -> str:
    """把"续接壳"还原成用户真正说的任务。

    两个用途:
      1. 展示/去重（清单里不显示满屏尖括号）
      2. **任务类型判定**（产出型 / 分析型）—— 2026-10-27 真机:
         续接壳的硬约束里有"确需某条工具**输出**原文时…"，"输出"命中产出型关键词,
         于是一个纯问答任务被当成"要写交付物" → 逼它写文件 → 无进展停住。
         分类只看用户原话，不看我们注入的脚手架。

    续接会话的 task 长这样:

        继续上次未完成任务

        <任务接续> ... 原任务: 搜索百度热搜并写报告 ...

    直接展示会满屏尖括号。这里优先取 `<任务接续>` 里的 `原任务:` 一行，
    再退化为"剥掉上下文块"。
    """
    t = " ".join(str(text or "").split())
    m = re.search(r"原任务:\s*([^\n]+?)\s*(?:中断前进度:|已产出文件:|中断原因:|$)", t)
    if m:
        t = m.group(1).strip()
    for marker in _TASK_BLOCK_MARKERS:
        i = t.find(marker)
        if i > 0:
            t = t[:i]
    for prefix in _CONT_SHELL_PREFIXES:
        if t.startswith(prefix):
            rest = t[len(prefix):].strip(" :：，,。;；")
            t = rest or ""
    return t.strip(" :：，,。;；")


# 兼容旧名（本模块内/外都在用；语义就是 original_task）
_display_task = original_task


# ── 续接口令识别 (2026-10-26) ──
# `xiaolei -c "继续"` / `-c "接着做吧"` 里 hint 只是个"往下走"的口令, 不带任何
# 任务内容 → 等价于空 hint (取全局最新未完成)。否则"继续"两个字既匹配不上任务
# 文本、又没有项目路径可回退, 最常见的用法反而接不上。
_CONT_FILLER_TOKENS = (
    "继续", "接着", "接下来", "往下做", "往下", "续上", "续做", "接着来",
    "做完它", "做完", "完成它", "干完", "收尾", "下一步",
    "continue", "resume", "go on", "keep going", "next",
)


def _strip_continuation_filler(text: str) -> str:
    """剥掉"往下走"的口令词/语气词/标点, 剩下的才算任务内容。"""
    t = _norm_task(text)
    for w in _CONT_FILLER_TOKENS:
        t = t.replace(w, " ")
    # 只留"字词"(字母/数字/下划线/CJK), 标点与空白全剥; 不能用黑名单,
    # 否则 `multi_agent_v2` 这类名字会被拆成 `multiagentv2`, 词重叠判定失效。
    t = re.sub(r"[^\w]+", "", t, flags=re.UNICODE)
    for w in ("吧", "它", "了", "啊", "呀", "呢", "哦"):
        t = t.replace(w, "")
    return t.strip()


def _is_pure_continuation(task_hint: str) -> bool:
    """hint 是否只是"继续/接着做"这类口令 (无任务内容)。"""
    return len(_strip_continuation_filler(task_hint)) <= 1


def _shares_task_token(hint: str, task: str) -> bool:
    """hint 与任务文本是否有实质词重叠 (英文词 >=4 字符 / CJK 四字片段)。

    用途: cwd 回退的附加保险 — 站在同一项目里说"继续", 还要能对上任务里的具体
    名词才接; 防止"继续 B 项目那份报告"被 A 项目的断点顶掉。
    """
    h = _strip_continuation_filler(hint)
    t = _norm_task(task)
    if not h or not t:
        return False
    for tok in re.findall(r"[a-z0-9][a-z0-9_\-.]{3,}", h):
        if tok in t:
            return True
    for seg in re.findall(r"[\u4e00-\u9fff]{4,}", h):
        for i in range(len(seg) - 3):
            if seg[i:i + 4] in t:
                return True
    return False


def _legacy_unfinished_goals() -> list:
    """兼容源: 旧的 `goals/*.json` 便利贴（`saved_at` 从新到旧）。

    2026-10-27 起清单主源是 SQLite（C10 之后翻为 runs/ + JSONL 账本）：
    便利贴只在"正常收尾"时写，Ctrl-C/硬杀根本走不到，是今天丢断点的根因。
    这里保留旧格式读取，老断点仍能续接；等观察一版再停写/删除。
    """
    d = _goals_dir()
    if not d.is_dir():
        return []
    out = []
    for f in d.glob("*.json"):
        try:
            g = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(g, dict):
            continue
        if not _is_unfinished_exit_reason(str(g.get("exit_reason", ""))):
            continue
        # 测试残渣/workflow 子阶段/子代理提示词 → 不列（只影响展示, 不删数据）
        try:
            from core.memory.run_state import is_noise_session as _is_noise
            if _is_noise(str(g.get("session_id", "") or ""), str(g.get("task", "") or "")):
                continue
        except Exception:
            pass
        out.append(g)
    out.sort(key=lambda g: str(g.get("saved_at", "")), reverse=True)
    return out


_RUN_STATE_FILL_FIELDS = (
    "progress_note", "files_written", "spill_refs",
    "rounds_done", "max_rounds", "exit_reason", "saved_at",
)


def _current_project_id() -> str:
    """当前项目 id（会话/续接共用的过滤锚点）；门控关或无依赖时返回空串。"""
    try:
        from core.memory.session_db_standard import project_scope_on
        if not project_scope_on():
            return ""
        from core.project_config import current_project_id
        return current_project_id()
    except Exception:  # noqa: BLE001 - 过滤是增强，失败退回全量
        return ""


def _unfinished_from_run_state() -> list:
    """主源: 从 runs/ 磁盘痕迹 + JSONL 账本推导未完成会话（C10 翻转点）。

    C10（2026-11-18）停写 sessions 表后，新 agent 会话不再有 SQLite 行，
    旧「SQLite 主源」对新会话会静默漏掉。run_state.list_unfinished 已翻为
    三源合并：① runs/ 枚举 + ② 账本补 task/last_ts + ③ SQLite 兼容兜底。
    2026-12-20: SQLite 源按当前项目过滤（老会话无标记仍全项目可见）。
    """
    try:
        from core.memory import run_state
        return run_state.list_unfinished(
            reason_ok=_is_unfinished_exit_reason,
            project_id=_current_project_id() or None,
        )
    except Exception:
        return []


def _merge_unfinished(primary: list, legacy: list) -> list:
    """合并主源与兼容源: 同一会话只留一条，主源优先，缺的字段用兼容源补。"""
    merged: dict = {}
    order: list = []
    for g in list(primary) + list(legacy):
        if not isinstance(g, dict):
            continue
        key = str(g.get("session_id") or "") or _norm_task(g.get("task", ""))
        if not key:
            continue
        if key not in merged:
            merged[key] = dict(g)
            order.append(key)
            continue
        for field in _RUN_STATE_FILL_FIELDS:
            if not merged[key].get(field) and g.get(field):
                merged[key][field] = g[field]
    out = [merged[k] for k in order]
    out.sort(key=lambda g: str(g.get("saved_at", "")), reverse=True)
    return out


def _all_unfinished() -> list:
    """所有未完成任务快照, `saved_at` 从新到旧。

    2026-10-27 (环境即记忆·第一步): 主源换成 SQLite 会话表。
    C10（2026-11-18）翻转为 runs/ + JSONL 账本（见 run_state.list_unfinished）。
    `goals/` 降级为兼容源（老断点续接用），两条来源合并去重。

    再按"真正的任务文本"去重一次: 续接壳会为同一件事造出多个会话
    （"继续上次未完成任务 + <任务接续>"），清单里只留最新一次尝试。
    """
    merged = _merge_unfinished(_unfinished_from_run_state(), _legacy_unfinished_goals())
    out: list = []
    index: dict = {}
    for g in merged:
        shown = _display_task(g.get("task", ""))
        key = _norm_task(shown) or str(g.get("session_id", "") or "")
        if key and key in index:
            # 同一件事的旧条目: 只补缺的字段（老便利贴常带着 files_written/progress_note）
            prev = out[index[key]]
            for field in _RUN_STATE_FILL_FIELDS:
                if not prev.get(field) and g.get(field):
                    prev[field] = g[field]
            continue
        if key:
            index[key] = len(out)
        out.append(g)
    return out



def find_last_unfinished(task_hint: str = "") -> Optional[Dict[str, Any]]:
    """最近一次未完成任务快照。

    2026-10-26 重构: 匹配层放宽 — 旧实现"前 80 字符精确/前缀"太窄, 换个说法就
    接不上; 但**不能**无脑"回退最近"（会重新引入 2026-10-20 修掉的"切进 A 却
    接着 B 干活"跑偏）。折中:
    - 空 hint → 取全局最新未完成（保持旧行为, 供 `xiaolei -c`）;
    - 有 hint → 先按 session_id / 归一化任务精确匹配; 匹配不上再按**项目路径**
      回退（hint 与 goal 任务里的项目目录相同才算同一件事）; 都没有 → None
      （绝不拿无关项目的断点顶上）。

    判据: exit_reason 为任一未完成收尾（_is_unfinished_exit_reason）—
    middleware_kill_* / idle_round_limit / llm_timeout / round_limit / loop_detected …
    完成类 (plan_completed / completed_with_answer / deliverable_complete /
    agent_declared_complete) 与空 reason 不算。无快照/目录缺失 → None。
    """
    goals = _all_unfinished()
    if not goals:
        return None
    hint = _norm_task(task_hint)
    if not hint or _is_pure_continuation(task_hint):
        # 空 hint / 纯"继续"口令 → **优先当前项目**的最新未完成；
        # 本项目没有（或老会话无标记）才退回全局最新（`-c` 的本义不变）。
        _pid = _current_project_id()
        if _pid:
            for g in goals:
                if (g.get("project_id") or "") == _pid:
                    return g
        return goals[0]
    # ① 精确: session_id 或归一化任务相同 / 前缀互含
    for g in goals:
        t = _norm_task(g.get("task", ""))
        sid = str(g.get("session_id", "") or "")
        if (t and (t == hint or t.startswith(hint[:80]) or hint.startswith(t[:80]))
                or (sid and sid in task_hint)):
            return g
    # ② 项目路径回退: hint 与 goal 任务里含相同的项目目录 → 视为同一件事
    _hp = _project_hint(hint)
    if _hp:
        for g in goals:
            if _hp in _norm_task(g.get("task", "")):
                return g
    # ③ 当前目录回退 (2026-10-26): hint 没写路径（如"继续把 xxx 分析做完"），但断点
    #    的项目目录就是当前工作目录, 且与断点任务有实质词重叠 → 同一件事（站在这个
    #    项目里说"继续"）。cwd 是客观锚, 仍要求词重叠, 不做模糊文本匹配。
    try:
        _cwd = _norm_task(os.getcwd()).rstrip("/")
    except Exception:
        _cwd = ""
    if _cwd:
        for g in goals:
            _task = _norm_task(g.get("task", ""))
            _gp = _project_hint(_task).rstrip("/")
            if not _gp:
                continue
            same_proj = (_cwd == _gp or _cwd.startswith(_gp + "/")
                         or _gp.startswith(_cwd + "/"))
            if same_proj and _shares_task_token(task_hint, _task):
                return g
    return None


def _project_hint(text: str) -> str:
    """从任务文本里抽项目路径（续接匹配用）。形如 /Volumes/... 或 /Users/... 或 ~/...。"""
    m = re.search(
        r"((?:/|~)(?:Volumes|Users|app|home|opt|data)[\w./~-]*)",
        str(text or ""), re.I,
    )
    return m.group(1) if m else ""


def find_session_to_resume(task_hint: str = "") -> Optional[Dict[str, Any]]:
    """续接入口 (2026-10-26): 找要恢复的会话快照。

    与 `find_last_unfinished` 语义一致（保留精确匹配 + 项目路径回退, 不跑偏）。
    保留 find_last_unfinished 仅为向后兼容旧调用。
    """
    return find_last_unfinished(task_hint)


# ── 多个未完成任务的"选哪个" + 真会话记录回放 (2026-10-26) ─────────────────
# 现场反馈两件事:
#   ① `-c 继续` 闷头挑"最新一个"就跑 —— 桌上好几件没干完的活儿时, 用户没得选;
#   ② 续接只递了张"会话全文在 sessions/<id>.json"的纸条, 新会话里是空的 ——
#      模型得自己去读那个文件才真知道之前干了啥 (上次能接上纯属碰巧存了进度笔记)。
# 因此: 多个未完成 → 列菜单让用户选; 选完把**上次会话的真实对话**压缩后灌进上下文。

_TRANSCRIPT_MAX_CHARS = 6000      # 整块预算
_TRANSCRIPT_PER_MSG = 400         # 单条消息内容上限
# 2026-10-26 遗留项 3: 只留"最近 6000 字"会把开头的关键结论整段裁掉
# (例如上次会话很早就算出 "答案 41", 之后全是噪音) —— 新会话看着一堆最近步骤
# 却不知道结论。改为两级: ① 从头摘"承重行"(结论/数字/已写入/关键结果)
# ② 最近上下文原样保留。总预算不变。
_TRANSCRIPT_HEAD_CHARS = 1400

# 承重行分强弱两档 (2026-10-26 遗留项 2 的加强):
#   强 = 结论/答案/落盘事实 —— 最该留住;
#   弱 = 进度类(确认/发现/下一步/OK) —— 留, 但让位给强的。
# 只按"从头到尾顺序"摘要的话, 一串 "已完成第 N 步" 会把"结论: 41"挤出预算。
_KEY_STRONG_RE = re.compile(
    r"(结论|答案|根因|已写入|已创建|已生成|合计|总计|"
    r"因此|所以|完成|结果)", re.I)
_KEY_WEAK_RE = re.compile(
    r"(确认|确定|发现|下一步|待办|TODO|✅|❌|\bOK\b|passed|failed)", re.I)
_NUMERIC_LINE_RE = re.compile(r"^[\s\d.,%+\-:/]+$")


def _line_shape(line: str) -> str:
    """把数字抹平成"形状", 用于折叠 "已完成第 3 步 / 第 4 步 …" 这类同构噪音。"""
    return re.sub(r"\d+", "#", line)[:80]


def _key_score(line: str) -> int:
    """3 = 结论级事实, 2 = 进度/纯数值, 0 = 过程噪音。"""
    if _KEY_STRONG_RE.search(line):
        return 3
    if _KEY_WEAK_RE.search(line):
        return 2
    # 工具输出就一个数值 (例如 "… OK ⏎ 41") —— 极短纯数值行也是结论
    body = line.split("]", 1)[-1].strip()
    if body and len(body) <= 40 and _NUMERIC_LINE_RE.match(body):
        return 2
    return 0


def _is_key_line(line: str) -> bool:
    """这条压平的消息算不算"承重行"（结论/数字/落盘事实）。"""
    return _key_score(line) > 0


def _sessions_dir():
    """会话文件目录 (`~/.xiaolei/sessions`), 与 CLI 会话库同源。"""
    return state_dir() / "sessions"


def list_unfinished() -> list:
    """所有"没做完"的任务快照, 从新到旧 (供 CLI 列菜单)。"""
    return _all_unfinished()


_EXIT_REASON_LABELS = {
    "user_aborted": "手动中断",
    "crashed": "异常退出",
    "interrupted": "中断（未收尾）",
    "round_limit": "轮次用尽",
    "idle_round_limit": "无进展停住",
    "llm_timeout": "模型超时",
    "llm_error": "模型报错",
    "llm_empty_response": "模型空回复",
    "llm_unavailable_suspended": "模型暂不可用",
    "missing_deliverable": "缺少交付物",
    "production_gate_no_deliverable": "该交文件但没写",
    "data_reference_missing": "数据未落地",
    "agent_declared_blocked": "代理声明受阻",
    "loop_detected": "检测到绕圈",
    "no_progress_8_rounds": "连续无进展",
    "completion_contract_unmet": "完成契约未满足",
    "subagent_verification_missing": "子代理结论未核实",
}


def _exit_label(reason: str) -> str:
    r = str(reason or "").strip()
    if not r:
        return "未知"
    label = _EXIT_REASON_LABELS.get(r)
    return f"{label}（{r}）" if label else r


def format_unfinished_menu(goals: list) -> str:
    """把未完成快照渲染成可选菜单 (1 起编号)。"""
    lines = [f"发现 {len(goals)} 个没做完的任务:"]
    for i, g in enumerate(goals, 1):
        task = _display_task(g.get("task", "")) or "(没记下任务内容，见会话记录)"
        task = " ".join(task.split())[:58]
        _r, _m = int(g.get("rounds_done", 0) or 0), int(g.get("max_rounds", 0) or 0)
        _round = f" (第 {_r}/{_m} 轮)" if _m else ""
        lines.append(
            f"  {i}) [{str(g.get('saved_at', ''))[:16]}] {task}"
            f"\n       中断: {_exit_label(g.get('exit_reason', ''))}{_round}"
            f" · 会话 {g.get('session_id', '')}"
        )
    return "\n".join(lines)



def _db_row_to_msg(row: dict) -> dict:
    """SQLite 消息行 → 回放用的消息形状（tool_data → tool_calls，供 _one_line 显示）。"""
    td = row.get("tool_data") or {}
    calls = []
    if isinstance(td, dict):
        name = td.get("name") or td.get("tool") or td.get("tool_name")
        if name:
            args = td.get("arguments") or td.get("tool_args") or td.get("args") or ""
            calls.append({"function": {"name": str(name), "arguments": args}})
    return {
        "role": str(row.get("role", "") or ""),
        "content": row.get("content", "") or "",
        "tool_calls": calls,
        # `_one_line()` 对 role=tool 读的是 name 字段（不是 tool_calls）
        "name": str((calls[0]["function"]["name"] if calls else "")),
    }


def _messages_from_db(sid: str, limit: int = 80) -> list:
    """从 SQLite 会话库读最近 N 条（真实运行的主源，中断也有）。"""
    try:
        from core.memory.session_db_standard import StandardSessionDB
        db = StandardSessionDB()
        total = int(db.count_messages(sid) or 0)
        if total <= 0:
            return []
        offset = max(0, total - limit)
        rows = db.get_messages(sid, limit=limit, offset=offset)
        return [_db_row_to_msg(r) for r in rows if isinstance(r, dict)]
    except Exception:
        return []


def _messages_from_ledger(sid: str, limit: int = 80,
                          user_id: str = "default_user") -> list:
    """对话账本（append-only JSONL，按会话过滤）— C3: 单一真相源，现在是主源。

    旧实现用 `recent()`（全局最近 N 条再按 session_id 过滤，口径偏全局）；
    C1/C3 后账本是全量真相源，改用 `session_entries(sid, user_id)` 按会话
    拎全事件流，只取最近 limit 条。llm_round 机器心跳不是对话行，剔除。
    """
    if not sid:
        return []
    try:
        from core.memory import conversation_ledger as _cl
        # exclude_btw: 插话备注 (meta.btw) 不进续接上下文 — 只读参考不是对话行
        entries = [e for e in _cl.session_entries(sid, user_id)
                   if not ((e.get("meta") or {}).get("btw"))]
    except Exception:
        return []
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        role = str(e.get("role", "") or "")
        if role in ("llm_round", "thinking"):
            continue  # 机器事件 (轮次度量 / 逐轮思考落盘), 不是对话行, 别灌进续接上下文
        calls = []
        name = e.get("tool")
        if name:
            calls.append({"function": {"name": str(name), "arguments": e.get("tool_args", "")}})
        out.append({
            "role": role,
            "content": e.get("content", "") or "",
            "tool_calls": calls,
        })
    if limit and len(out) > limit:
        out = out[-limit:]
    return out


def _session_messages(sid: str) -> list:
    """读上次会话的消息列表 — C3: 三级回退（JSONL 单一真相源优先）。

    顺序（收敛后）: ① 账本 JSONL（单一真相源，全量事件流，主源）
                    ② SQLite（每步实时写，账本空的旧会话兜底）
                    ③ 旧 JSON 壳（只在主循环正常结束写一次，最后兜底）

    历史（2026-10-27）: 旧顺序是 shell → SQLite → 账本；账本当兜底。
    2026-11 记忆收敛拍板「JSONL 为唯一真相源」后翻成账本优先（C3）——
    账本全量（C1）且 append-only 中断也有，比 shell（只在正常收尾写）更全。
    守卫 test_regress_session_messages_fallback.py 已随本语义迁移（未删）。
    """
    if not sid:
        return []
    # ① 账本 JSONL — 单一真相源，优先
    msgs = _messages_from_ledger(sid)
    if msgs:
        return msgs
    # ② SQLite（账本空的旧会话 / 尚未 backfill）
    msgs = _messages_from_db(sid)
    if msgs:
        return msgs
    # ③ 旧 JSON 壳（最后兜底，兼容老数据）
    p = _sessions_dir() / f"{sid}.json"
    try:
        if p.exists():
            import json as _json
            doc = _json.loads(p.read_text(encoding="utf-8"))
            if isinstance(doc, list):
                msgs = [m for m in doc if isinstance(m, dict)]
            elif isinstance(doc, dict):
                msgs = [m for m in (doc.get("messages") or doc.get("history") or [])
                        if isinstance(m, dict)]
            else:
                msgs = []
            if msgs:
                return msgs
    except Exception:
        pass
    return []



def _one_line(m) -> str:
    """把一条消息压成一行 (角色 + 内容摘要 + 工具名)。"""
    role = str(m.get("role", "") or "")
    content = str(m.get("content", "") or "").strip()
    if len(content) > _TRANSCRIPT_PER_MSG:
        content = content[:_TRANSCRIPT_PER_MSG] + "…(截断)"
    content = content.replace("\n", " ⏎ ")
    calls = m.get("tool_calls") or []
    names = []
    for c in calls:
        fn = (c or {}).get("function") or {}
        if fn.get("name"):
            names.append(str(fn["name"]))
    name = str(m.get("name", "") or "")
    if role == "tool":
        tag = f"[工具:{name or '?'}]"
    elif names:
        tag = f"[助手→{','.join(names[:4])}]"
    elif role == "user":
        tag = "[用户]"
    elif role == "assistant":
        tag = "[助手]"
    elif role == "system":
        return ""          # 系统提示不必回放 (新会话有自己的)
    else:
        tag = f"[{role or '?'}]"
    if not content and not names:
        return ""
    return f"{tag} {content}".rstrip()


def _compact_transcript(messages: list, max_chars: int = None) -> str:
    """把上次会话压成"能直接接着做"的记录。

    两级 (2026-10-26):
      ① 尾部: 最近的上下文原样保留 (占到预算大头);
      ② 头部: 从更早的部分摘"承重行"(第一条任务 + 结论/数字/已写入 …)。
    超预算时中间那些纯过程步骤才省略, 并在原位置注明省略了多少条。
    """
    budget = max_chars or _TRANSCRIPT_MAX_CHARS
    lines = [x for x in (_one_line(m) for m in messages) if x]
    if not lines:
        return ""
    if sum(len(x) + 1 for x in lines) <= budget:
        return "\n".join(lines)          # 装得下就原样全给, 不做压缩

    head_budget = min(_TRANSCRIPT_HEAD_CHARS, max(200, budget // 4))
    tail_budget = max(0, budget - head_budget - 60)

    # ① 先定尾部窗口 (最近的消息)
    tail_idx = []
    used = 0
    for i in range(len(lines) - 1, -1, -1):
        ln = lines[i]
        if used + len(ln) + 1 > tail_budget and tail_idx:
            break
        tail_idx.append(i)
        used += len(ln) + 1
    tail_idx.reverse()
    tail_start = tail_idx[0] if tail_idx else len(lines)

    # ② 再从更早的部分摘承重行: 第一条(原始任务)保底, 其余按"强弱"挑,
    #    同构噪音(已完成第3步/第4步…)只留一条 —— 否则它们会挤掉真正的结论。
    head_idx = []
    seen_shapes = set()
    if tail_start > 0:
        head_idx.append(0)                      # 原始任务, 永远保留
        seen_shapes.add(_line_shape(lines[0]))
        used = len(lines[0]) + 1
        cands = [(i, _key_score(lines[i])) for i in range(1, tail_start)]
        cands = [(i, s) for i, s in cands if s > 0]
        for i, _score in sorted(cands, key=lambda x: (-x[1], x[0])):
            ln = lines[i]
            shape = _line_shape(ln)
            if shape in seen_shapes:
                continue                        # 同构噪音折叠
            if used + len(ln) + 1 > head_budget:
                continue                        # 放不下就试下一条(别被长行卡死)
            head_idx.append(i)
            seen_shapes.add(shape)
            used += len(ln) + 1
        head_idx.sort()

    dropped = len(lines) - len(head_idx) - len(tail_idx)
    parts = [lines[i] for i in head_idx]
    if dropped:
        parts.append(f"…（更早的 {dropped} 条已省略；关键结论已摘录在上方）")
    parts.extend(lines[i] for i in tail_idx)
    return "\n".join(parts)


def build_transcript_block(sid: str) -> str:
    """上次会话的真实对话记录块 (拿不到会话文件 → 空串)。"""
    msgs = _session_messages(sid)
    body = _compact_transcript(msgs)
    if not body:
        return ""
    return (
        f"<上次会话记录 会话={sid} 条数={len(msgs)}>\n"
        "（下面是你上一次会话的真实对话与工具结果，已按长度截断。\n"
        " 这是「接着干」的依据：已经查过的东西不要再查一遍，直接往下做。）\n"
        f"{body}\n</上次会话记录>"
    )


def build_continuation_context(task_hint: str = "", session_id: str = "") -> str:
    """生成续接上下文块 (空串 = 没有可续任务)。

    结构 = `<任务接续>` 指针块 + `<上次会话记录>` 真实对话回放。
    2026-10-26 二次重构: 原先只给"会话全文在 sessions/<id>.json"的路径提示,
    新会话是空的, 模型得自己去读文件才真知道之前干了啥（多数时候不会读）。
    现在把上次会话的消息压缩后直接灌进上下文 —— 真正"接着干", 对齐 OpenCode
    的"同一 session 全量回放", 同时用长度预算防撑爆。

    session_id: 用户在菜单里明确选中的会话 (优先于 task_hint 匹配)。
    """
    g = None
    if session_id:
        for _g in _all_unfinished():
            if str(_g.get("session_id", "") or "") == str(session_id):
                g = _g
                break
    if g is None:
        g = find_session_to_resume(task_hint)
    if not g:
        return ""
    _sid = str(g.get("session_id", "") or "")
    _spill_refs = g.get("spill_refs") or []
    task = str(g.get("task", "")).strip()
    # 是否"精确匹配命中" vs "回退最近": 无 hint 命中 session 时给个提示
    _fuzzy = bool(task_hint and _sid and _norm_task(task) != _norm_task(task_hint)
                  and not _norm_task(task).startswith(_norm_task(task_hint)[:80]))
    lines = [
        "<任务接续> 上一次会话未完成任务（<会话即状态> 续接，不是从头重做）。"
        "权威状态在会话全量 + 已存档工具结果 + 待办清单(todo)，请先核对再补缺，不要从头重做：",
        # 2026-12-04 事前防糊（对齐 OpenCode compaction.ts:216）：项目规则
        # (AGENTS.md/CLAUDE.md 等共有文件) 每轮单独注入最新版，不写进折叠摘要；
        # 若旧对话里引用过规则，以本轮注入的 <project_rules> 为准，别信摘要转述。
        "项目规则(AGENTS.md/CLAUDE.md 等)由系统在每轮单独注入最新版，不写进折叠摘要；"
        "若下方旧对话提到规则，以本轮 <project_rules> 块为准。",
    ]
    if _sid:
        lines.append(f"会话 id: {_sid}（全文: ~/.xiaolei/sessions/{_sid}.json）")
        try:
            from core.memory import run_state as _rs
            if _rs.is_run_dir(_sid):
                lines.append(
                    f"工作目录: {_rs.run_dir(_sid)}"
                    "（里面是原任务 / 进度笔记 / 工具流水，先用 read_file 看一眼）"
                )
        except Exception:
            pass
    if task:
        lines.append(f"原任务: {task[:400]}")
    note = str(g.get("progress_note", "")).strip()
    if note:
        lines.append(f"中断前进度: {note}")
    files = g.get("files_written") or []
    if files:
        lines.append("已产出文件: " + ", ".join(str(x) for x in files))
    if _spill_refs:
        lines.append("已存档工具结果(spill): " + ", ".join(str(x) for x in _spill_refs[:8]))
    lines.append(f"中断原因: {g.get('exit_reason', '')} "
                 f"(第 {g.get('rounds_done', 0)}/{g.get('max_rounds', 0)} 轮, {g.get('saved_at', '')})")
    _exit_reason = str(g.get("exit_reason", "") or "")
    if _exit_reason:
        lines.append(f"⚠️ 前置任务失败: {_exit_reason} — 本轮需明确修正上述失败或放弃该任务，"
                     "不得沉默继续；若任务已无意义，直接回复用户说明原因。")
    if _fuzzy:
        lines.append("⚠️ 本次按'最近未完成会话'回退匹配，不一定与你的输入是同一件事。"
                     "请先核对上述内容；若不是同一件事，明说并先问用户。")
    # 2026-12-04 档3: 结构化续接状态（已完成文件 / 最后失败命令+退出码 / 阻塞点）
    # 来自账本真实工具流水，非 LLM 摘要 —— 折叠不会把"为什么停"糊掉。
    if _sid:
        try:
            from .structured_state import build_structured_state_block
            from .conversation_ledger import session_entries
            _entries = session_entries(_sid, "default_user")
            _sb = build_structured_state_block(_entries, str(g.get("exit_reason", "")))
            if _sb:
                lines.append(_sb)
        except Exception:
            pass
    lines.append(
        "硬约束: 先 read_file 核对上述 durable state（工作目录笔记/会话记录/spill），"
        "只补抓/补齐缺失的部分 — 缺什么补什么，不要从头重做整个任务。"
        "不要用 search_history 去翻别的会话/别的任务（会把你带到旧任务上）；"
        "确需某条工具输出原文时，用 action=recent 且只查本会话。</任务接续>"
    )
    block = "\n".join(lines)
    transcript = build_transcript_block(_sid)
    return f"{block}\n\n{transcript}" if transcript else block


def restore_session(session_id: str, user_id: str = "default_user") -> str:
    """切回某会话时恢复其上下文块 (JSONL 事件流 + run_state 耐久状态).

    返回可直接注入新会话 system/context 的文本块; 不存在则空串。

    这是"切换到这个对话的时候再把它弄回来"的主入口:
      ① conversation_ledger (JSONL 月账本) 按 session_id 过滤出该会话全部事件,
          带 tool/tool_success/tool_args 元数据 (可查谁改了什么文件/跑了什么命令);
      ② run_state 耐久状态 (task.md 原任务锚 / notes.md 进度 / evidence.md 工具流水).
    两者互补: JSONL 还原对话全貌, run_state 还原结构化进度锚点。
    """
    sid = str(session_id or "").strip()
    if not sid:
        return ""
    parts: List[str] = []

    # ① 账本 JSONL 事件流 (最近 200 条, 带工具元数据)
    try:
        from core.memory import conversation_ledger as _cl
        # exclude_btw: 插话备注 (meta.btw) 不进 <任务接续> 块事件流
        entries = [e for e in _cl.session_entries(sid, user_id)
                   if not ((e.get("meta") or {}).get("btw"))]
    except Exception:
        entries = []
    if entries:
        lines = [
            f"<恢复会话 {sid} 账本事件流 条数={len(entries)}>",
            "（下面是该会话的全部事件，按时间顺序；已产出文件/工具流水可直接复用，不要重复查。）",
        ]
        for e in entries[-200:]:
            ts = e.get("ts", "")
            role = e.get("role", "?")
            content = str(e.get("content", ""))
            tool = e.get("tool")
            tag = f"[工具:{tool}]" if tool else f"[{role}]"
            lines.append(f"[{ts}] {tag} {content[:300]}")
        lines.append("</恢复会话账本事件流>")
        parts.append("\n".join(lines))

    # ② run_state 耐久状态 (task.md / notes.md / evidence.md)
    try:
        from core.memory import run_state as _rs
        if _rs.is_run_dir(sid):
            rdir = _rs.run_dir(sid)
            rparts = [f"<恢复会话 {sid} 耐久状态>", f"工作目录: {rdir}"]
            for fname in ("task.md", "notes.md", "evidence.md"):
                p = rdir / fname
                if p.exists():
                    try:
                        t = p.read_text(encoding="utf-8").strip()
                    except OSError:
                        continue
                    if t:
                        rparts.append(f"### {fname}\n{t}")
            if len(rparts) > 2:
                rparts.append("</恢复会话耐久状态>")
                parts.append("\n".join(rparts))
    except Exception:
        pass

    return "\n\n".join(parts) if parts else ""


_CONT_SESSION_RE = re.compile(r"会话 id:\s*([A-Za-z0-9_-]+)")


def continuation_session_id(task_text: str) -> str:
    """从 `<任务接续>` 块里取出被选中的会话 id（不是续接任务 → 空串）。

    用途: `search_history` 在续接任务里默认只看**本任务**的会话，
    避免翻到别的未完成任务上、把模型带到旧线上去（2026-10-26 遗留项 2）。
    """
    t = str(task_text or "")
    if "<任务接续>" not in t:
        return ""
    m = _CONT_SESSION_RE.search(t)
    return m.group(1) if m else ""


# `-c list` — 只列未完成任务, 不续接、不执行 (2026-10-26 遗留项 4)。# 现场: 想先看看桌上有几件没干完的活儿, 只能 `-c 继续` 让模型进去, 或者自己
# 去翻 `~/.xiaolei/goals/`。给一个只读入口: 看完再决定接哪个。
_LIST_TOKENS = ("list", "ls", "列表")


def is_list_request(extra_args: list) -> bool:
    """`-c list` / `-c ls` / `-c 列表` → 只要清单, 不续接。

    必须是**单独一个** token: `-c list 那个报告` 仍按任务提示处理 (用户可能在
    描述一个叫 list 的东西)。
    """
    args = [str(a) for a in (extra_args or []) if str(a).strip()]
    if len(args) != 1:
        return False
    return args[0].strip().lower() in _LIST_TOKENS


def needs_choice(extra_args: list) -> bool:
    """`-c` 是否需要用户先"选哪个未完成任务"。

    只有"没给任务内容"(空参或纯续接口令) 且未完成快照 > 1 个时才需要选;
    给了具体任务 / 明确编号 → 不需要。
    """
    goals = _all_unfinished()
    if len(goals) <= 1:
        return False
    args = [str(a) for a in (extra_args or []) if str(a).strip()]
    if len(args) == 1 and args[0].isdigit():
        return False
    hint = " ".join(args)
    return (not hint) or _is_pure_continuation(hint)


# ── 非交互作答通道 (P0-B 同语义, 2026-12-19) ──
# 弹窗重驱的「用户已回答: 「…」→ 直接按此结论行动, 不要重问、不要再列选项」
# (cli/handlers/chat_handler._gc_continuation_instruction) 只有交互弹窗一条路。
# 非交互续接 (argv `-c` / REPL 文本) 用户同样可以带指示: `-c "继续上次: 选方案 B"`,
# 该指示必须进重驱任务文本, 否则内层会在交接点原样重问 (cf934e6e 坑 5 的非交互形)。
# 跨文件不变式: 约束尾句与 chat_handler 共用「不要重问、不要再列选项」措辞。
_REPLY_SHELL_PREFIXES = ("继续上次未完成任务", "继续上次没做完的任务", "继续上次")


def _reply_instruction_content(user_text: str) -> str:
    """从续接文本里剥出"实质性指示内容" (剥掉续接壳 + 纯口令词 + 空格噪声)。

    - 无壳/无内容的纯口令 ("继续" / "继续上次" / "继续 上次" 空格形 / 空) → ""
    - 带指示 ("继续上次: 选方案 B" / "把报告写完") → 指示本体
    """
    t = str(user_text or "").strip()
    if not t:
        return ""
    compact = re.sub(r"\s+", "", t)
    for prefix in _REPLY_SHELL_PREFIXES:
        i = t.find(prefix)
        if i >= 0:
            t = t[i + len(prefix):]
            break
        i = compact.find(prefix)
        if i >= 0:
            # 空格噪声形 ("继续 上次"): 壳按去空白文本匹配, 残余也取紧凑形
            t = compact[i + len(prefix):]
            break
    t = t.strip(" :：，,。;；")
    if not t:
        return ""
    # 剩的仍是纯续接词 ("继续上次没做完" 剥壳后剩 "没做完") → 不算指示
    for w in ("上次没做完的任务", "上次未完成的", "没做完", "未完成", "上次", "上次的"):
        t = t.replace(w, "")
    t = t.strip(" :：，,。;；")
    if not t:
        return ""
    # 剩的仍是纯口令词 (剥掉后 <=1 个字符) → 不算指示
    if len(_strip_continuation_filler(t)) <= 1:
        return ""
    return t


def continuation_user_reply_constraint(user_text: str) -> str:
    """非交互续接文本携带实质指示时, 追加进重驱任务文本的作答通道约束。

    与交互弹窗通道 (chat_handler._gc_continuation_instruction) 同一不变式:
    用户已给出结论 → 直接按此行动; 上轮若停在等待确认/作答处, 该指示即视为
    用户对该挂起项的回答; 不要重问、不要再列选项。

    Returns: 空串 (无指示: 空文本 / 纯续接口令 / 剥壳后无内容) 或以
    "\n\n" 开头的约束段 (调用方直接拼在任务文本末尾)。
    """
    content = _reply_instruction_content(user_text)
    if not content:
        return ""
    return (
        "\n\n用户续接时已给出指示: 「" + content[:300] +
        "」 → 直接按此结论行动（若上轮停在等待确认/作答处, "
        "该指示即视为用户对该挂起项的回答）; 不要重问、不要再列选项。"
    )


def resolve_cli_continuation(extra_args: list, chooser=None) -> tuple:
    """`xiaolei -c [task]` 的续接裁决 — 有 task 时只接**同一件事**的断点。

    2026-10-22 dive 真机: 非交互 `python cli.py "分析 dive..."` 前面带了 `-c`,
    旧 CLI 调 `build_continuation_context()` 不传 task_hint → 永远取全局最新断点
    (那时是 deerflow 的 middleware_kill), 于是新任务的第一段上下文就是
    "上次 deerflow 分析 + 补跑 echo hello && date"; 模型照着旧任务开场。

    Returns:
        (cmd_str, found):
          - found=True  → cmd_str = 当前任务 + <任务接续> 块 (匹配同一件事)
          - found=False → cmd_str = 当前任务原文 (没有匹配断点, 按新任务执行)
                          或 "继续上次未完成任务" (无 task 且全局也没有断点)
    """
    args = [str(a) for a in (extra_args or []) if str(a).strip()]
    hint = " ".join(args)
    goals = _all_unfinished()
    base = " ".join(args) if args else "继续上次未完成任务"
    # 非交互作答通道: hint 携带实质指示时, 重驱文本追加约束段 (纯口令/编号/空 → "")
    _reply = continuation_user_reply_constraint(hint)
    # `-c list`: 只列不接 —— 即使有断点也不许被当成 hint 匹配上
    if is_list_request(args):
        return base, False
    if not goals:
        return base, False

    # ① 显式编号: `xiaolei -c 2` → 接菜单里第 2 个
    if len(args) == 1 and args[0].isdigit():
        idx = int(args[0])
        if 1 <= idx <= len(goals):
            g = goals[idx - 1]
            block = build_continuation_context(
                str(g.get("task", "") or ""), session_id=str(g.get("session_id", "") or ""))
            if block:
                return f"继续上次未完成任务\n\n{block}{_reply}", True
        return base, False

    # ② 纯口令/空参 + 多个未完成 → 交给用户选 (chooser 由 CLI 提供; 无 chooser
    #    说明非交互, 由调用方打印菜单后让用户用编号重跑 —— 绝不闷头挑一个)
    _pure = (not hint) or _is_pure_continuation(hint)
    if _pure and len(goals) > 1:
        if chooser is None:
            return base, False
        g = chooser(goals)
        if not g:
            return base, False
        block = build_continuation_context(
            str(g.get("task", "") or ""), session_id=str(g.get("session_id", "") or ""))
        if block:
            return f"继续上次未完成任务\n\n{block}{_reply}", True
        return base, False

    # ③ 给了具体任务 → 只认同一件事 (匹配不上按新任务执行)
    block = build_continuation_context(hint) if hint else build_continuation_context()
    if block:
        return f"{base}\n\n{block}{_reply}", True
    return base, False


# ── REPL 文本层续接识别（不靠 argv）─────────────────────────────────────
# 用户在 REPL 自然语言里说 "-c 继续" / "--continue 完成报告" / "继续上次: 把报告写完"
# 同样要走 build_continuation_context — 根因: 原先只有 cli/cli.py 非交互模式
# 的 argv -c 触发, REPL 内说"继续上次"只会开全新会话跑偏。
_CONTINUE_FLAG_TOKENS = ("--continue", "-c")


def render_unfinished_list() -> str:
    """未完成任务清单的**唯一渲染源**（argv `-c list` 与 REPL `-c list` 共用）。"""
    goals = _all_unfinished()
    if not goals:
        return "没有未完成的任务（近 14 天没有中断/未收尾的会话）。"
    return (f"{format_unfinished_menu(goals)}\n"
            f"共 {len(goals)} 个没做完的任务。只列不接；要接第 N 个: `-c N`")


def list_request_from_text(text: str) -> bool:
    """REPL 文本里的"只列不接": `-c list` / `--continue list` / `继续上次 list`。

    与 argv 的 `is_list_request` 同一口径: 标记后必须**只有一个** token。
    """
    t = str(text or "").strip()
    rest = None
    if t.startswith("--continue"):
        rest = t[len("--continue"):].strip()
    elif t.startswith("-c") and (len(t) == 2 or not t[2].isalnum()):
        rest = t[2:].strip()
    elif t.startswith("继续上次"):
        rest = t[len("继续上次"):].strip()
    if rest is None:
        return False
    return is_list_request([rest]) if rest else False


def maybe_attach_continuation(text: str, task_hint: str = ""):
    """REPL/自然语言文本里的续接标记识别 → 挂 <任务接续> 块。

    识别: 文本以 -c / --continue 开头（独立 token）, 或文本含 "继续上次"。
    task_hint: 当前会话的任务原文 —— 切进哪条会话就只接哪件事的断点, 不拿别人的顶上。
    Returns (new_text, attached, marker_found):
      - attached=True   → 已挂上续接块（goals 有未完成任务）
      - marker_found=True 且 attached=False → 无未完成任务: 剥掉头部标记, 原样继续
      - 幂等: 文本已含 <任务接续> 不重复挂
    Scheme A: 文本含 "@critical_path" 时，标记及之前的全部文本被视为历史噪声剥离，
              仅保留标记后内容作为本轮任务；不再挂续接块（标记即“从这里开始”的
              明确边界，历史不入账）。
    """
    t = (text or "").strip()
    # Scheme A: @critical_path 标记 — 剥离标记及之前的全部历史噪声
    cp_idx = t.find("@critical_path")
    if cp_idx >= 0:
        rest = t[cp_idx + len("@critical_path"):].strip()
        return rest, False, True
    rest = t
    marker_found = False
    if t.startswith("--continue"):
        marker_found = True
        rest = t[len("--continue"):].lstrip()
    elif t.startswith("-c") and (len(t) == 2 or not t[2].isalnum()):
        marker_found = True
        rest = t[2:].lstrip()
    elif "继续上次" in t:
        marker_found = True
    if not marker_found:
        return text, False, False
    if "<任务接续>" in t:  # 幂等
        return text, False, True
    block = build_continuation_context(task_hint)
    if not block:
        return rest, False, True
    task_text = rest if rest else "继续上次未完成任务"
    # 非交互作答通道: 文本带实质指示 ("继续上次: 选方案 B") → 追加约束段, 纯口令 → ""
    return f"{task_text}\n\n{block}{continuation_user_reply_constraint(task_text)}", True, True
