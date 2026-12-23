"""跨回合摘要折叠 — 对齐 OpenCode `msgs[summaryInex:]` 语义 (2026-11-08)

## 为什么

OpenCode `agent.go::processGeneration` 在 `session.SummaryMessageID != ""` 时做
`msgs = msgs[summaryMsgInex:]` + `msgs[0].Role = User` — 摘要点之前的旧消息
**整段丢弃**，只保留「摘要消息(转 user 角色) + 摘要之后的新消息 + 当前 user」。
摘要 prompt (`summarizer.go`) 固定聚焦"做了什么/正在做什么/改了哪些文件/
接下来做什么"，天生把旧任务**降级成事实描述**，不是"可执行的旧指令"。

我们的小雷版旧实现把 `<之前的对话>` 的**原话**（"让我跑 orca"、github 问答）
原样塞回去，再叠 14 条 `<上次已经做过的探查>`，当前 4 字任务"你来跑吧"
被旧语境淹没，模型顺着最近活跃的旧任务（github）滑下去（12a1cad6 现场）。

## 本模块

- **落盘**: `save_turn_summary(sid, ctx, task)` 在轮末把结构化摘要
  （做了什么/正在做/改了哪些文件/接下来）写进 `~/.xiaolei/runs/<sid>/turn_summary.md`，
  同时更新 `turn_summary.json` 的 `last_summary_index`（= 摘要点之前的消息数，
  对齐 OpenCode `summaryMsgInex`）。
- **回放**: `build_summary_fold_block(sid, hist, task)` 读回摘要，若存在则
  把 `hist[:last_summary_index]` **整段丢弃**（对齐 `msgs[summaryInex:]`），
  用「摘要(转 user 角色) + 摘要之后的新消息 + 当前 user」替代原话回放。
  无摘要 → 回退到旧的 `build_prior_block`（向后兼容，不破坏既有行为）。

## 红线

- 摘要落盘**失败必须静默**（绝不阻断主流程）；`run_state` 的 `finalize` 已做
  同样的同步 IO 兜底。
- 回放时**找不到摘要文件** → 回退 `build_prior_block`，等价旧行为。
- 子代理 / 已带续接壳的会话不折叠（`_load_session_history` 已判 `_no_replay`）。

纯函数、无全局状态（读写都是对 `run_state.run_dir(sid)` 下文件的 IO）。
"""
from __future__ import annotations

import json
import os
import re
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def _clean_task_label_for_summary(task: Any) -> str:
    """摘要 `## 任务:` 标题统一清洗 — 防验证续跑脚手架自我复制（2026-11-22）。

    真机 session 1a934101 的 turn_summary.md 出现 `## 任务: <当前任务>` 与
    `## 任务: 验证未通过（3 次催改后仍红）...`：验证续跑把修复指令当 task 存进
    摘要，下一轮又读回来当任务标题 → 脏数据自我复制。这里调 react_core 的统一
    清洗入口剥脚手架；惰性 import 避免与 react_core 循环依赖，失败时回落单行化。
    """
    raw = str(task or "(未知)")
    try:
        from core.multi_agent_v2.agents.react_core import _continuation_task_label
        cleaned = _continuation_task_label(raw)
        if cleaned:
            return cleaned
    except Exception:
        pass
    return " ".join(raw.split())

# 摘要里回放的"摘要之后的新消息"上限（对齐 OpenCode 保留摘要点之后全部消息的
# 语义，但我们只保留最近 N 条 + 当前 user，避免把整段历史原样塞回）。
_SUMMARY_TAIL_MSGS = 6

# 摘要正文最大字符（与 OpenCode `summarizer.go` 的 max_tokens=300 对齐 — 防摘要
# 比原话还长）
_SUMMARY_MAX_CHARS = 600

# 2026-11-21 ex_a3b376c8 根因 D2: /switch 场景 chat 历史留存的「最近 2 条」是旧任务
# 全文（任务包可达 600+ 行）。折叠块尾部逐条 400 字重新注入 → 压缩白做。
# 过长的 user 消息降级成 40 字标签，全文留在会话账本（search_history 翻）。
_TAIL_DEMOTE_USER_CHARS = 200  # user 消息超过此长度视为「旧任务长文」降级；短句照旧

# 2026-11-21 ex_a3b376c8 根因 D1: react_core:6416 把**复合** task_description
# (折叠块 + <当前任务> 脚手架 + 尾部指令) 直接当 task 传给 save_turn_summary，旧
# `task[:40]` 取到的是折叠块头 → 后续便签「## 任务:」段把旧折叠块抄进新便签
# → 便签滚雪球，把本应压掉的上下文吞回来。入口归一：任务键/段去重只认
# <当前任务> 干净文本，LLM 侧复合行为不变。
_TASK_SCAFFOLD_RE = re.compile(r"(?m)^[ \t]*<当前任务>\s*(.*?)\s*</当前任务>", re.DOTALL)
_FOLD_BLOCK_RE = re.compile(r"<之前的对话[^>]*>.*?</之前的对话>", re.DOTALL)
_FOLD_TAIL_INSTR_RE = re.compile(r"（以上 <之前的对话>.*?）", re.DOTALL)
_TAIL_NEWMARK_RE = re.compile(r"<摘要点之后的新消息>.*?</摘要点之后的新消息>", re.DOTALL)
_FOLD_HEADER_MARKERS = ("<之前的对话（已折叠", "<之前的对话>", "# 本回合摘要")


def _normalize_task_key(task: Any) -> str:
    """复合任务串归一成 <当前任务> 干净文本（≤200 字）。

    ① 含 <当前任务> 脚手架 → 取其内容；
    ② 无脚手架但串以折叠块/摘要头开头（防御旧脏数据/其它路径）→ 剥掉折叠块、
       新消息块与尾部指令；剥完若还残留「行首独立」脚手架（旧指令里内嵌字面
       标签会打断首次匹配）再取一次，仍无则留干净尾段；剥完为空则 "(未知)"；
    ③ 普通任务文本 → 原样。
    只用于 task 键/段去重与 json task 字段，不改 LLM 侧的复合串。
    """
    t = str(task or "").strip()
    if not t:
        return "(未知)"
    m = _TASK_SCAFFOLD_RE.search(t)
    if m:
        inner = m.group(1).strip()
        if inner:
            return inner[:200]
    if any(t.startswith(p) for p in _FOLD_HEADER_MARKERS):
        rem = _TAIL_NEWMARK_RE.sub("", t)
        rem = _FOLD_BLOCK_RE.sub("", rem)
        rem = _FOLD_TAIL_INSTR_RE.sub("", rem)
        # 2026-11-21: 旧指令内嵌字面 <当前任务> 会打断 ① 的首次匹配（非贪婪
        # 先吃到指令里那个），剥完残留再按行首锚取一次脚手架
        m2 = _TASK_SCAFFOLD_RE.search(rem)
        if m2:
            inner = m2.group(1).strip()
            if inner:
                return inner[:200]
        rem = rem.strip()
        if not rem:
            return "(未知)"
        t = rem
    return t[:200]


def _todos_outstanding(todos: Any) -> tuple:
    """(完成数, 未完成 todo 内容列表) — 便签进度地图单一口径 (2026-11-30 P0-2)。

    10e5011d 现场: 7 todo 完成 3 个却判"已完成"且便签正文不列 todo →
    下一 run 开场没有地图。未完成项就是"接下来该干什么"，必须写进便签。
    """
    _items = [t for t in (todos or []) if isinstance(t, dict)]
    _done = 0
    _out: List[str] = []
    for _t in _items:
        _st = str(_t.get("status", "pending") or "pending").strip().lower()
        if _st in ("completed", "done"):
            _done += 1
        else:
            _c = str(_t.get("content", "") or "").strip()
            if _c:
                _out.append(_c)
    return _done, _out


def _facts_projection(ledger: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """客观账本 → 任务段 facts 投影字段 (2026-12-17 checkpoint-truth)。

    只保留渲染/判定需要的小字段，避免把整本账本塞进便签 json 滚雪球。
    """
    if not isinstance(ledger, dict):
        return {}
    files = ledger.get("files") or {}
    tests = ledger.get("tests") or {}
    tools = ledger.get("tools") or {}
    progress = ledger.get("progress") or {}
    verdict = ledger.get("verdict") or {}
    return {
        "files_n": len(files.get("written") or []) + len(files.get("git_changed") or []),
        "git_changed_n": len(files.get("git_changed") or []),
        "tests_verdict": str(tests.get("verdict") or "unknown"),
        "pass_after_write": bool(tests.get("pass_after_last_write", False)),
        "tools_ok": int(tools.get("ok", 0) or 0),
        "tools_fail": int(tools.get("fail", 0) or 0),
        "progress_done": int(progress.get("done", 0) or 0),
        "progress_total": int(progress.get("total", 0) or 0),
        "by_facts": bool(verdict.get("by_facts", False)),
        "mismatch": bool(verdict.get("mismatch", False)),
    }


def _facts_truth_on() -> bool:
    """开关：XIAOLEI_CHECKPOINT_TRUTH 默认开（2026-12-18 P0-B，与 fact_ledger.enabled
    同口径单一语义）；显式设 0/off/false/no 回滚。"""
    return os.environ.get("XIAOLEI_CHECKPOINT_TRUTH", "1").strip().lower() in {
        "1", "on", "true", "yes",
    }


def _segment_done(seg: Dict[str, Any]) -> bool:
    """任务段是否真完成 — 事实投影优先, 退化为 completed + 无未完成 todo。

    开关开且段内有 facts 投影 → 以 `by_facts` (客观账本判定) 为准, agent 自述
    `completed` 降级为审计字段。否则保留 2026-12-17 的 todo 兜底: 只要还有
    pending 项就判未完成, 无 todo 的纯问答信原标记。历史脏数据无 facts 时
    走兜底, 不必重写 json。
    """
    if _facts_truth_on():
        facts = seg.get("facts")
        if isinstance(facts, dict) and "by_facts" in facts:
            return bool(facts["by_facts"])
    if not bool(seg.get("completed", False)):
        return False
    _todos = [t for t in (seg.get("todos") or []) if isinstance(t, dict)]
    if not _todos:
        return True
    return not bool(_todos_outstanding(_todos)[1])


def _render_segment(seg: Dict[str, Any]) -> List[str]:
    """任务段 → 便签正文行 (save/load 渲染单一来源, 2026-11-30 P0-2)。

    2026-11-13 之前每段只渲染 任务/状态/摘要 三行; 2026-11-15 todos 落盘了
    JSON 但正文仍不渲染 (P0-2 洞); 本轮补上两行:
      - 进度: N/M · 未完成: …  ← 续接地图, 下一 run 直接知道从哪接着干
      - 已改文件: …            ← 断点定位, 不用回翻日志
    缺 todos / 缺文件 → 对应行不出现 (旧数据回退不破既有守卫)。
    """
    _s_task = _clean_task_label_for_summary(seg.get("task"))
    _s_done = _segment_done(seg)
    _s_exit = str(seg.get("exit_reason", "") or "")
    _s_sum = str(seg.get("summary", "") or "")
    _facts = seg.get("facts") if _facts_truth_on() else None
    out: List[str] = []
    out.append(f"## 任务: {_s_task[:40]}")
    out.append("- 状态: " + ("✅ 已完成" if _s_done else "❌ 未完成")
               + (f" (exit={_s_exit})" if _s_exit else ""))
    if _s_sum:
        _sum_prefix = "（agent 自述·仅供参考）" if isinstance(_facts, dict) else ""
        out.append(f"- 摘要: {_sum_prefix}{_s_sum[:_SUMMARY_MAX_CHARS]}")
    _todos = seg.get("todos") or []
    if _todos:
        if isinstance(_facts, dict) and "progress_total" in _facts:
            _done_n = int(_facts.get("progress_done", 0))
            _total = int(_facts.get("progress_total", 0))
            _line = f"- 进度: {_done_n}/{_total}"
            _outstanding = [t.get("content", "") for t in _todos
                            if isinstance(t, dict) and str(t.get("status", "pending")).lower() not in ("completed", "done")]
        else:
            _done_n, _outstanding = _todos_outstanding(_todos)
            _line = f"- 进度: {_done_n}/{len([t for t in _todos if isinstance(t, dict)])}"
        if _outstanding:
            _line += " · 未完成: " + " / ".join(str(_c)[:24] for _c in _outstanding[:6])
        out.append(_line)
    _files = [str(_p) for _p in (seg.get("files_written") or []) if _p]
    if _files:
        out.append("- 已改文件: " + ", ".join(_files[:10]))
    # 客观事实行（开关开且有账本投影）：让状态/进度有可核对的依据。
    if isinstance(_facts, dict):
        out.append(
            "- 事实: 文件变更 {fn} / 测试 {tv} / 工具 成功{ok} 失败{fail}（客观账本）".format(
                fn=int(_facts.get("files_n", 0)),
                tv=_facts.get("tests_verdict", "unknown"),
                ok=int(_facts.get("tools_ok", 0)),
                fail=int(_facts.get("tools_fail", 0)),
            )
        )
        if _facts.get("mismatch"):
            out.append("- 核对: ⚠️ agent 声称的状态与客观事实不符（谎报拦截）")
    out.append("")
    return out


def _run_dir_complete(sid: str, meta: Dict[str, Any]) -> bool:
    """RUN 目录记录是否"足够完整"到可以当唯一历史源 (2026-11-30 ③ 二选一判定)。

    完整 = task.md (原任务锚) 存在, 且至少有一份进度痕迹
    (evidence.md 工具流水 / notes.md 进度快照 / 便签最后任务段有 todos 或文件)。
    不完整 → 调用方改指日志 (会话账本)。RUN 目录的边界: 详到"任务原文 + 工具
    流水 + 进度地图", 缺的是模型思考过程与工具输出原文 (那在会话账本/messages
    表) —— 所以完整时读 RUN, 不完整时读日志, 二者必居其一, 不许两边都翻。
    """
    try:
        from core.memory import run_state as _rs
        if not _rs.is_run_dir(sid):
            return False
        d = _rs.run_dir(sid)
        if not (d / "task.md").is_file():
            return False
        if (d / "evidence.md").is_file() or (d / "notes.md").is_file():
            return True
        _segs = [t for t in (meta.get("tasks") or []) if isinstance(t, dict)]
        if _segs:
            _last = _segs[-1]
            if _last.get("todos") or _last.get("files_written"):
                return True
        return False
    except Exception:
        return False


def _run_dir_hint(sid: str) -> str:
    """便签尾部指路用的 RUN 目录绝对路径 (走 run_state.runs_root 单一来源,
    测试 monkeypatch 后指到 tmp, 生产是 ~/.xiaolei/runs/<sid>)。"""
    try:
        from core.memory import run_state as _rs
        return str(_rs.runs_root() / str(sid))
    except Exception:
        return f"~/.xiaolei/runs/{sid}"


def _summary_dir(sid: str) -> Path:
    """`~/.xiaolei/runs/<sid>/turn_summary/`（不存在则建）"""
    from core.memory import run_state as _rs
    d = _rs.run_dir(sid) / "turn_summary"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _summary_md(sid: str) -> Path:
    return _summary_dir(sid) / "turn_summary.md"


def _summary_json(sid: str) -> Path:
    return _summary_dir(sid) / "turn_summary.json"


def save_turn_summary(
    sid: str,
    task: str,
    final_answer: str,
    exit_reason: str = "",
    completed: bool = False,
    todos: Optional[List[Dict[str, Any]]] = None,
    files_written: Optional[List[str]] = None,
    facts: Optional[Dict[str, Any]] = None,
) -> None:
    """轮末落盘：把「做了什么/正在做/改了哪些文件/接下来」写进摘要文件。

    对齐 OpenCode `summarizer.go` 的固定聚焦项。同步 IO，任何异常静默
    （不阻断 `_persist_run_state` 主路径）。

    `last_summary_index` 记的是**摘要点之前的消息数**（= 本次 run 开始时
    `ctx._turn_history_start`），回放时用它做 `msgs = msgs[idx:]` 折叠。

    2026-11-13: **任务边界分段** — 摘要正文按 task 去重累加（同任务更新、
    异任务新增段），不再覆盖。旧实现每次 save 把整份 md 重写，同会话多任务
    时八数码/围棋/01 题的摘要互相盖掉，或把"已交付 ✅"和"未能完成"并成一段
    平铺（896351f8 现场：八数码被 01 题失败摘要裹住，翻库看着像"又失败了"）。
    现在每段自带 `## 任务: <前 40 字>` 边界 + 状态，回放时一眼分清。

    2026-11-15: **todo 持久化** — 每个任务段新增 `todos` 字段，写入
    `ctx.active_todos`（`[{"content": ..., "status": ...}]`）的快照，供续接时
    恢复 todo 状态，供 TUI 显示和 agent 续写参考。`todos` 缺省为空列表，不
    影响既有调用方。

    2026-11-30 P0-2: **便签补地图** — 每个任务段新增 `files_written` 字段
    （与 run_state/goal 快照同源），正文渲染补「- 进度: N/M · 未完成: …」与
    「- 已改文件: …」两行 — 10e5011d 现场 todos 落盘了 JSON 但正文不渲染，
    下一 run 开场没有进度地图。缺省 None → 行不出现，旧数据回退不破。
    """
    if not sid:
        return
    try:
        from core.memory import run_state as _rs
        rd = _rs.run_dir(sid)
        rd.mkdir(parents=True, exist_ok=True)
        sd = rd / "turn_summary"
        sd.mkdir(parents=True, exist_ok=True)

        # 取上次 run 摘要点（= 本次 run 开始时 _load_session_history 记下的
        # _turn_history_start）。这里简化: 用 run_state 的 progress_note 行数
        # 近似 —— 实际用 `last_summary_index` 的单调递增值即可（回放时只看
        # "摘要点之后的新消息"有多少条，不需要精确到消息级）。
        prev_idx = 0
        jpath = sd / "turn_summary.json"
        if jpath.exists():
            try:
                prev = json.loads(jpath.read_text()) or {}
                prev_idx = int(prev.get("last_summary_index", 0) or 0)
            except Exception:
                prev_idx = 0

        # ── 任务边界分段（2026-11-13）────────────────────────────────────
        # 读回历史任务段（json 里的 tasks 列表），按 task 去重累加：
        # 同 task → 更新该段（状态/摘要刷新）；异 task → 追加新段。
        # 旧实现每次 save 重写整份 md → 同会话多任务的摘要互相盖掉。
        prev_tasks: List[Dict[str, Any]] = []
        if jpath.exists():
            try:
                _prev_all = json.loads(jpath.read_text()) or {}
                _pt = _prev_all.get("tasks") or []
                if isinstance(_pt, list):
                    prev_tasks = [t for t in _pt if isinstance(t, dict)]
            except Exception:
                prev_tasks = []

        fa = str(final_answer or "").strip()
        # 2026-11-21 D1: 复合任务（折叠块 + <当前任务>）先归一，否则任务键/段头
        # 会是折叠块头 → 旧便签全文被抄进新便签（ex_a3b376c8 现场）
        task_key = _normalize_task_key(task)
        # 同任务判定：task_key 前 40 字相同视为同一任务（防 task 文本微变
        # 造成重复段；40 字足够区分"01_sha-puzzle" vs "在桌面写一个围棋游戏"）。
        # 旧段也归一比对——已落盘的污染段（task=复合串）能原位更新而非重复追加
        _tk = task_key[:40]
        _found_idx = -1
        for _i, _pt in enumerate(prev_tasks):
            if _normalize_task_key(str(_pt.get("task", "")))[:40] == _tk:
                _found_idx = _i
                break
        # 2026-12-17 checkpoint-truth: 开关开且有客观账本 → completed 由账本覆盖,
        # agent 自述降级为 declared_by_agent 仅供审计。
        _facts_proj = _facts_projection(facts) if _facts_truth_on() else {}
        _completed_final = bool(_facts_proj["by_facts"]) if _facts_proj else bool(completed)
        _seg: Dict[str, Any] = {
            "task": task_key,
            "exit_reason": str(exit_reason or ""),
            "completed": _completed_final,
            "declared_by_agent": bool(completed),
            "summary": fa[:_SUMMARY_MAX_CHARS],
            "facts": _facts_proj,
            # 2026-11-15: todo 持久化 — 各任务段的 todo 快照，续接时恢复
            "todos": [
                {
                    "content": str(_t.get("content", "") or "").strip(),
                    "status": str(_t.get("status", "pending") or "pending"),
                }
                for _t in (todos or [])
                if isinstance(_t, dict)
            ],
            # 2026-11-30 P0-2: 断点定位 — 与 run_state/goal 快照同源的
            # "真实写过的文件" (TaskProgress file_written capabilities),
            # 去重保序 + 截断, 避免便签正文滚雪球。
            "files_written": list(dict.fromkeys(
                str(_p).strip() for _p in (files_written or []) if str(_p or "").strip()
            ))[:20],
        }
        if _found_idx >= 0:
            prev_tasks[_found_idx] = _seg
        else:
            prev_tasks.append(_seg)

        # 正文：每个任务段自带边界头，回放时模型能分清"哪个任务什么状态"
        # 2026-11-30 P0-2: 渲染走 _render_segment 单一来源 (含 进度/已改文件 两行),
        # save 与 load 两侧同构, 不再各写一份 (旧两份 2026-11-13 起分叉过)。
        lines = ["# 本回合摘要（turn_summary）", ""]
        for _seg_d in prev_tasks:
            if not isinstance(_seg_d, dict):
                continue
            lines.extend(_render_segment(_seg_d))

        body = "\n".join(lines)

        # Scheme A: ⚠️ 前置任务历史 — 当存在多个任务段时，除当前（最后一段）外
        # 的全部历史任务作为前置历史，按时间顺序列出（任务/状态/原因），避免
        # 新 run 误把旧失败当成当前任务要求。
        _non_current = [s for s in prev_tasks[:-1] if isinstance(s, dict)]
        if _non_current:
            _hist_lines = ["", "## ⚠️ 前置任务历史", ""]
            for _hs in _non_current:
                _ht = _clean_task_label_for_summary(_hs.get("task"))[:40]
                _hd = "✅ 已完成" if _segment_done(_hs) else "❌ 未完成"
                _he = str(_hs.get("exit_reason", "") or "")
                _hist_lines.append(f"- [{_hd}] {_ht}" + (f" — {_he}" if _he else ""))
            _hist_lines.append("")
            body = "\n".join(_hist_lines) + body

        (sd / "turn_summary.md").write_text(body, encoding="utf-8")
        (sd / "turn_summary.json").write_text(
            json.dumps({
                "last_summary_index": prev_idx,  # 摘要点 = 本次 run 的起始历史边界
                "task": task_key,
                "exit_reason": str(exit_reason or ""),
                "completed": bool(completed),
                # 2026-11-13: 任务边界分段 — 回放时按段渲染
                "tasks": prev_tasks,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.debug("turn_summary 已落盘: %s (任务段数=%d)", jpath, len(prev_tasks))
    except Exception as e:
        # 红线: 摘要落盘失败绝不阻断主流程
        logger.debug("turn_summary 落盘失败(静默): %s", e)


def load_turn_summary(sid: str) -> Optional[Dict[str, Any]]:
    """读回摘要。找不到 → None（调用方回退到旧 `build_prior_block`）。

    2026-11-13: 若 json 里有 `tasks` 列表（任务边界分段），**按段重新渲染
    body**（md 里存的是落盘时刻的快照，回放时以 json 的 tasks 为准）——
    保证后续 run 更新某段状态后，回放看到最新分段。无 `tasks` 键（旧数据
    / 首 run）→ 直接用 md body（向后兼容，不破既有守卫）。
    """
    if not sid:
        return None
    try:
        from core.memory import run_state as _rs
        sd = _rs.run_dir(sid) / "turn_summary"
        md = sd / "turn_summary.md"
        js = sd / "turn_summary.json"
        if not md.exists():
            return None
        body = md.read_text(encoding="utf-8")
        meta: Dict[str, Any] = {}
        if js.exists():
            meta = json.loads(js.read_text()) or {}
        # 有 tasks 分段 → 按段重渲染（每段自带 ## 任务 边界头；2026-11-30 P0-2
        # 起与 save 侧共用 _render_segment, 进度/已改文件 两行两侧一致）
        tasks = meta.get("tasks")
        if isinstance(tasks, list) and tasks:
            lines = ["# 本回合摘要（turn_summary）", ""]
            for _seg_d in tasks:
                if not isinstance(_seg_d, dict):
                    continue
                lines.extend(_render_segment(_seg_d))
            body = "\n".join(lines)
            # Scheme A: ⚠️ 前置任务历史 — 与 save 侧同构，除当前（最后一段）外
            # 的全部历史任务作为前置历史。
            _non_current = [s for s in tasks[:-1] if isinstance(s, dict)]
            if _non_current:
                _hist_lines = ["", "## ⚠️ 前置任务历史", ""]
                for _hs in _non_current:
                    _ht = _clean_task_label_for_summary(_hs.get("task"))[:40]
                    _hd = "✅ 已完成" if _segment_done(_hs) else "❌ 未完成"
                    _he = str(_hs.get("exit_reason", "") or "")
                    _hist_lines.append(f"- [{_hd}] {_ht}" + (f" — {_he}" if _he else ""))
                _hist_lines.append("")
                body = "\n".join(_hist_lines) + body
        return {"body": body, "meta": meta}
    except Exception as e:
        logger.debug("load_turn_summary 失败(静默): %s", e)
        return None


def build_summary_fold_block(
    sid: str,
    hist: List[Dict[str, Any]],
    task: str,
) -> Optional[str]:
    """构造「摘要折叠」块。

    对齐 OpenCode `msgs[summaryInex:]` 语义：
      - 取摘要点之前的消息（`hist[:idx]`）**整段丢弃**；
      - 用摘要（转 user 角色）替代原话回放；
      - 摘要点之后的新消息 + 当前 user 照旧保留。

    无摘要 → 返回 None（调用方回退 `build_prior_block`）。
    """
    s = load_turn_summary(sid)
    if not s:
        return None
    idx = int((s.get("meta") or {}).get("last_summary_index", 0) or 0)
    tail = hist[idx:] if 0 < idx <= len(hist) else hist
    # 摘要点之后的新消息里, 只保留真实 user/assistant 人话（工具行/脚手架丢）
    from .turn_context import sanitize_prior_turns
    kept = sanitize_prior_turns(tail, limit=_SUMMARY_TAIL_MSGS)
    lines: List[str] = []
    lines.append("<之前的对话（已折叠，旧任务降级为事实描述）>")
    if _facts_truth_on():
        lines.append(
            "【事实账本权威】以下 ✅/❌/进度/事实行来自客观事实账本"
            "（工具回执 + git 变更 + 验证结果），非 agent 自述；"
            "摘要里的「agent 自述·仅供参考」不作完成依据。标 ✅ 才表示事实已核实。"
        )
    lines.append(s["body"].strip())
    lines.append("</之前的对话>")
    if kept:
        lines.append("")
        lines.append("<摘要点之后的新消息>")
        for m in kept:
            who = "你" if m["role"] == "user" else "助手"
            content = str(m.get("content") or "").strip()
            if who == "你" and len(content) > _TAIL_DEMOTE_USER_CHARS:
                # 2026-11-21 D2: 旧任务全文（user 长消息）只降级成 40 字标签，
                # 不再把全文重新灌回上下文；全文留在会话账本
                _label = " ".join(content.split())[:40]
                lines.append(
                    f"{who}: {_label}…（长消息已降级为标签，全文见会话账本，"
                    f"用 search_history 查）"
                )
            else:
                lines.append(f"{who}: {content[:400]}")
        lines.append("</摘要点之后的新消息>")
    lines.append("")
    lines.append(
        "（以上 <之前的对话> 已按摘要点折叠：摘要点之前的旧任务已降级为事实描述，"
        "不再作为可执行指令；**当前任务以下方「当前任务」块为准**，"
        "指代宾语**绑定摘要点之后的最近一次活跃项目**，不得挪用更早的已完成项目。）"
    )
    # 2026-11-30 10e5011d ③: 便签末尾强制二选一 — 开工前必须去看历史,
    # 且只走一条路: RUN 目录记录完整 → 读 RUN 目录; 不完整 → 读日志(会话账本)。
    # 判定发生在生成时 (代码判, 不靠模型自己掂量), 两条指令互斥。
    _meta = s.get("meta") or {}
    if _run_dir_complete(sid, _meta):
        _rd = _run_dir_hint(sid)
        lines.append(
            f"**开工前强制: 先看本会话的历史记录, 只走下面这一条路 (不要两边都翻, 也不要跳过):** "
            f"RUN 目录 `{_rd}/` 记录完整 — 依次读 `{_rd}/task.md` (原任务) 、"
            f"`{_rd}/evidence.md` (工具流水)、`{_rd}/turn_summary/turn_summary.json` "
            f"(进度 todo/已改文件), 从断点接着做; 只有标 ✅ 的项禁止重做, 标 ❌ 的项必须续做, 禁止从头重读全部源码。"
        )
    else:
        lines.append(
            f"**开工前强制: 先看本会话的历史记录, 只走下面这一条路 (不要两边都翻, 也不要跳过):** "
            f"RUN 目录记录不完整 — 用 `search_history` (action=recent, 只翻本会话账本) "
            f"找断点: 做到哪一步、改过哪些文件、哪些 todo 没做完, 然后从断点接着做; "
            f"只有标 ✅ 的项禁止重做, 标 ❌ 的项必须续做, 禁止从头重读全部源码。"
        )
    if _facts_truth_on():
        _rd2 = _run_dir_hint(sid)
        lines.append(
            f"**完成判定以客观事实为准**: 续接前先读 `{_rd2}/facts.json` "
            f"(事实账本: 文件变更/测试结论/工具回执/事实判定 by_facts)。"
            f"便签里 agent 自述的「已完成」不算数, 只看 by_facts 与事实行。"
        )
    return "\n".join(lines)
