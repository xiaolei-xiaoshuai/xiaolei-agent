"""spec_reconcile 结构化证据对账层（2026-12-07，93b6da8e 的验证阶段换血）。

旧路径：从用户任意文本里抠关键词 → 拿关键词当文件名去搜 → 搜不到就 FAIL。
本模块是「证据面」——Agent 本会话实际跑了什么、改了什么、产出了什么
（tool_results / written_paths / git diff，全是结构化记录）的对账层：

  SpecEvidence   本会话证据面快照（build_spec_evidence 从 ctx 取，git 惰性算一次）
  spec_verify    验收准则（P1：items 证据面升级；P2：LLM kind 化准则）vs 证据面

判定纪律（三态 found，贯穿所有 kind）：
  True   证据面齐备且一致（写过了 / 跑绿了 / 在盘上）
  False  证据面齐备且**矛盾**（命令跑了但失败、文件三处皆无）
  None   证据面整体缺席（压缩吞了早期 tool_results / git 不可用 / 从没跑过
         验证器）→ **None 永不 FAIL、不进 streak，弹窗标「未验证」。宁漏勿误杀。**

导入图约束：本模块是叶子（顶层只 import middleware + stdlib）；verify_claim /
completion_contract / llm_backend 一律函数体内局部 import。middleware.py 顶层
**不** import 本模块（防环）—— spec_reconcile / spec_progress 在调用点局部 import。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

SPEC_CAT_PRESENT = "present"
SPEC_CAT_CROSS_REPO = "cross_repo"
SPEC_CAT_NOT_FOUND = "not_found"
SPEC_CAT_REGEX_GARBAGE = "regex_garbage"
SPEC_CAT_SUB_PATH = "sub_path"
# ⑬ 规格交叉核验 (2026-12-12): origin=task 的 command/test 准则零执行证据 →
# 任务书点名的必做项缺席（found 保持 None 诚实表示「没跑到」，但语义上是缺项）
SPEC_CAT_MANDATORY_MISSING = "mandatory_missing"
SPEC_CAT_SYSTEM_SELF_REF = "system_self_ref"


def _file_exists(token: str, repo_root: Optional[str] = None) -> bool:
    """磁盘上是否存在 token 指向的文件或目录（本仓或 repo_root 子目录递归搜同名）。

    仅供 spec_evidence 内部 criteria 路径使用（file / dir kind 降级兜底）。
    legacy items 路径已随 build_spec_snapshot 一起移出 middleware。
    """
    if not token:
        return False
    candidates = [token]
    if repo_root:
        candidates.append(os.path.join(repo_root, token))
        # 递归搜同名 basename（仅 repo_root 内，不跨盘）
        name = os.path.basename(token.rstrip("/\\"))
        try:
            for root, _dirs, files in os.walk(repo_root):
                if name in files or name in _dirs:
                    return True
        except Exception:
            pass
    for c in candidates:
        if os.path.isfile(c) or os.path.isdir(c):
            return True
    return False


_SPEC_SYMBOL_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]{4,}$")

# 代码文件遍历的剪枝目录（_symbol_implemented 用 rglob 会把 node_modules 等拖慢）
_SYMBOL_PRUNE_DIRS = {
    "node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build",
    ".next", ".nuxt", "target", "out",
}


def _symbol_implemented(token: str, repo_root: Optional[str]) -> bool:
    """代码文件里是否定义了 token 作为独立符号（带词边界，函数/类/变量）。

    仅供 spec_evidence 内部 criteria 路径使用（symbol kind 降级兜底）。
    legacy items 路径已随 build_spec_snapshot 一起移出 middleware。
    """
    if not token or not repo_root or not os.path.isdir(repo_root):
        return False
    if not _SPEC_SYMBOL_RE.match(token):
        return False
    try:
        import subprocess

        # -w 全词匹配，re.escape 做固定字符串；避免 plan_bot_replies 被 plan_bot_replies_v2 溢出
        result = subprocess.run(
            [
                "grep", "-RIlw", "--include=*.py", "--include=*.js",
                "--include=*.ts", "--include=*.tsx", "--include=*.jsx",
                "--exclude-dir=node_modules", "--exclude-dir=.git",
                "--exclude-dir=__pycache__", "--exclude-dir=.venv",
                re.escape(token), repo_root,
            ],
            capture_output=True, text=True, timeout=10,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except Exception:
        return False


def _flag_implemented(token: str, repo_root: Optional[str]) -> bool:
    """代码文件里是否出现了 flag（--xxx 去掉前缀后的子串命中）。

    仅供 spec_evidence 内部 criteria 路径使用（flag kind 降级兜底）。
    legacy items 路径已随 build_spec_snapshot 一起移出 middleware。
    """
    if not token or not repo_root or not os.path.isdir(repo_root):
        return False
    name = token.lstrip("-")
    if not name:
        return False
    try:
        import subprocess

        result = subprocess.run(
            [
                "grep", "-RIl", "--include=*.py", "--include=*.js",
                "--include=*.ts", "--include=*.tsx", "--include=*.jsx",
                "--exclude-dir=node_modules", "--exclude-dir=.git",
                "--exclude-dir=__pycache__", "--exclude-dir=.venv",
                name, repo_root,
            ],
            capture_output=True, text=True, timeout=10,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except Exception:
        return False


# env：auto（默认，证据面生效）| off（所有调用点退回 evidence=None = 93b6da8e 形态）
SPEC_EVIDENCE_ENV = "XIAOLEI_SPEC_EVIDENCE"

# 壳类工具名：命令文本从这里抠（execute_python 用 code 字段）
_SHELL_TOOL_NAMES = ("execute_shell", "execute_python")


def spec_evidence_enabled() -> bool:
    """XIAOLEI_SPEC_EVIDENCE = auto(默认)|off。off → build_spec_evidence 返回 None。"""
    v = str(os.environ.get(SPEC_EVIDENCE_ENV, "auto")).strip().lower()
    return v not in ("off", "0", "false", "no")


# ⑬ 规格交叉核验 (2026-12-12)：任务书点名的 command/test 准则零执行证据时
# 判「必做项缺席」（mandatory_missing → verdict FAIL）而非 None 静默放过。
# off → 全量回滚到修复前 P2/P3 语义（found=None 只进 unverifiable）。
SPEC_CROSSCHECK_ENV = "XIAOLEI_SPEC_CROSSCHECK"


def spec_crosscheck_on() -> bool:
    """XIAOLEI_SPEC_CROSSCHECK = auto(默认,开)|off(回滚)。工具面与完成门共用本开关。"""
    v = str(os.environ.get(SPEC_CROSSCHECK_ENV, "auto")).strip().lower()
    return v not in ("off", "0", "false", "no")


@dataclass
class SpecEvidence:
    """本会话证据面。build_spec_evidence 产出；也可在测试里手搓。

    tool_results:    ctx.tool_results 原引用（容忍压缩后的 summary-note 条目）
    written_paths:   ctx._written_file_paths 拷贝（abspath，react_core L7029 口径）
    git_changed:     相对 repo root 的变更文件集合；None = git 不可用（各 kind 自退化）
    repo_root:       代码搜索根（_file_exists / _symbol_implemented / _flag_implemented）
    """

    tool_results: List[Dict[str, Any]] = field(default_factory=list)
    written_paths: Set[str] = field(default_factory=set)
    git_changed: Optional[Set[str]] = None
    repo_root: Optional[str] = None


def build_spec_evidence(ctx: Any, repo_root: Optional[str] = None) -> Optional[SpecEvidence]:
    """从 RunContext 取证据面。env off → 返回 None（调用点 evidence=None，纯旧行为）。

    纯同步、零 LLM；git 三命令并集惰性算一次（不可用 → None，不抛）。
    ctx=None（独立调用）→ 空证据面（只有 git_changed），行为退化不误杀。
    """
    if not spec_evidence_enabled():
        return None
    tool_results: List[Dict[str, Any]] = []
    if ctx is not None:
        for r in (getattr(ctx, "tool_results", None) or []):
            if isinstance(r, dict):
                tool_results.append(r)
    written: Set[str] = set()
    if ctx is not None:
        for p in (getattr(ctx, "_written_file_paths", None) or ()):
            written.add(str(p))
    git = git_changed_files(repo_root) if repo_root else None
    return SpecEvidence(
        tool_results=tool_results,
        written_paths=written,
        git_changed=git,
        repo_root=repo_root,
    )


def git_changed_files(repo_root: str) -> Optional[Set[str]]:
    """工作区 + 暂存区 + 未跟踪的变更文件（相对 repo root，POSIX 路径）。

    三命令并集，逻辑同 react_core._git_changed_files（L4524），但显式接
    repo_root 参数（原件保留不动，_plan_git_diff_gate 继续用它）。
    git 不可用 / 非仓库 → None（调用方自退化，绝不抛）。
    """
    if not repo_root or not os.path.isdir(repo_root):
        return None
    try:
        import subprocess

        files: Set[str] = set()
        for args in (
            ["git", "diff", "--name-only", "HEAD"],
            ["git", "diff", "--cached", "--name-only"],
            ["git", "ls-files", "--others", "--exclude-standard"],
        ):
            try:
                result = subprocess.run(
                    args, capture_output=True, text=True, timeout=10, cwd=repo_root,
                )
                if result.returncode != 0:
                    continue
                for line in result.stdout.splitlines():
                    line = line.strip()
                    if line:
                        files.add(line)
            except Exception:
                continue
        return files
    except Exception:
        return None


# ── 路径匹配（react_core._file_in_diff L4592 口径：精确或尾缀/前缀包含）─────────


def _posix_parts(p: Any) -> List[str]:
    return [x for x in str(p or "").replace("\\", "/").split("/") if x]


def _path_hit(rel: str, token: str) -> bool:
    """双向包含：token 是 rel 的尾缀（repo 子目录下的文件），或 rel 是 token 尾缀。"""
    rel_p = _posix_parts(rel)
    tok_p = _posix_parts(token)
    if not rel_p or not tok_p:
        return False
    r = "/".join(rel_p)
    t = "/".join(tok_p)
    return r == t or r.endswith("/" + t) or t.endswith("/" + r)


def _dir_hit(rel: str, token: str) -> bool:
    """目录语义：rel 在 token 目录**之下**（token 去尾部 / 后前缀匹配）。"""
    t = str(token or "").strip().rstrip("/\\")
    r = str(rel or "").replace("\\", "/")
    if not t or not r:
        return False
    return r == t or r.startswith(t + "/")


def path_in_evidence(value: str, evidence: Optional[SpecEvidence]) -> bool:
    """written_paths ∪ git_changed 里有没有 value 指向的产物（文件/目录都认）。"""
    if evidence is None:
        return False
    v = str(value or "").strip()
    if not v:
        return False
    base = os.path.basename(v.rstrip("/\\"))
    for p in evidence.written_paths:
        if _path_hit(p, v) or _dir_hit(p, v) or (base and base == os.path.basename(p)):
            return True
    for g in (evidence.git_changed or ()):
        if _path_hit(g, v) or _dir_hit(g, v):
            return True
    return False


def _command_text_of(entry: Dict[str, Any]) -> str:
    """一条 tool_results 的命令文本（completion_contract._command_text 口径：
    arguments 容忍非 dict / 压缩 note → 空串，不抛）。"""
    try:
        from .completion_contract import _command_text

        return _command_text(entry)
    except Exception:
        tc = entry.get("tool_call") or {}
        args = tc.get("arguments") if isinstance(tc, dict) else None
        args = args or {}
        if isinstance(args, str):
            return args
        if isinstance(args, dict):
            return str(args.get("command") or args.get("code") or "")
        return ""


def _cmd_tokens(text: str) -> Set[str]:
    return set(t for t in re.findall(r"[^\s;|&<>]+", str(text or "").lower()) if t)


def _command_references_path(value: str, evidence: SpecEvidence) -> bool:
    """检查工具执行记录中是否有命令文本包含了该路径/URL（子串匹配）。

    用于 file kind：即使文件未落盘，但若 agent 实际执行了 curl/wget 等命令
    访问了该 URL/路径，也应视为落地（不再强制要求文件在磁盘上落盘）。
    """
    v = str(value or "").strip()
    if not v:
        return False
    v_lower = v.lower()
    for r in evidence.tool_results:
        tc = r.get("tool_call") or {}
        if not isinstance(tc, dict) or tc.get("name") not in _SHELL_TOOL_NAMES:
            continue
        cmd = _command_text_of(r)
        if not cmd:
            continue
        if v_lower in cmd.lower() and r.get("success") is True:
            return True
    return False


def _find_criterion_kind(
    kind: str, value: str, evidence: SpecEvidence,
    deliverable_text: str, repo_root: Optional[str],
    origin: str = "task",
) -> Tuple[Optional[bool], bool]:
    """单条 kind 化准则 → (True / False / None, mandatory_missing)。

    ⑬ 规格交叉核验 (2026-12-12)：origin=task 且 XIAOLEI_SPEC_CROSSCHECK 开时，
    任务书点名的 command/test 准则**零执行证据** → 首值仍 None（诚实表示「没跑到」），
    次值 True（必做项缺席 → verdict FAIL 分子）；context 来源 / LLM 转述值 /
    开关 off 保持旧三态语义（宁漏勿误杀），次值 False。
    """
    v = str(value or "").strip()
    if not v:
        return None, False
    k = str(kind or "").lower()
    text_l = str(deliverable_text or "").lower()
    _mand = origin == "task" and spec_crosscheck_on()

    if k == "file":
        # ① written_paths ② git_changed ③ 磁盘 _file_exists —— 全落空 = 文件
        # 三处皆无，是矛盾证据 → False。（与 dir 的不对称写死在 docstring：
        # 文件“没写、没改、盘上也没”就是没做；目录“没动过”可能本来就该
        # 如此，只 None，不误杀。）
        if path_in_evidence(v, evidence):
            return True, False
        if _file_exists(v, repo_root):
            return True, False
        # ④ 工具执行记录：若 agent 实际执行了 curl/wget 等命令访问了该路径/URL，
        # 也视为落地（不再强制要求文件在磁盘上落盘）。
        if _command_references_path(v, evidence):
            return True, False
        return False, False

    if k == "dir":
        if path_in_evidence(v, evidence):
            return True, False
        p = v.rstrip("/\\")
        if os.path.isdir(v) or os.path.isdir(p):
            return True, False
        if repo_root and (
            os.path.isdir(os.path.join(repo_root, v))
            or os.path.isdir(os.path.join(repo_root, p))
        ):
            return True, False
        return None, False  # 目录没改到 ≠ 矛盾

    if k == "command":
        vtok = _cmd_tokens(v)
        if not vtok:
            return None, False  # 值无可匹配 token（畸形抽取）→ 无必做语义
        matched_success: List[bool] = []
        for r in evidence.tool_results:
            tc = r.get("tool_call") or {}
            if not isinstance(tc, dict) or tc.get("name") not in _SHELL_TOOL_NAMES:
                continue
            cmd = _command_text_of(r)
            if not cmd:
                continue
            if vtok <= _cmd_tokens(cmd):
                matched_success.append(r.get("success") is True)
        if not matched_success:
            # 任务书点名但零条执行记录 → 必做项缺席（⑬）；context/转述 → 旧 None
            if _mand:
                return None, True
            return None, False  # 证据面有命令记录，但无一条对应（LLM value 可能是转述）→ 宁漏勿误杀
        return any(matched_success), False

    if k == "test":
        # 复用验证器证据面：verification_runs 已按 fact_receipt 退出码优先级
        # 判出 pass/fail/unknown；value 点名目标时用 _command_matches_required
        # 做任务↔事实绑定（跑全量顶替点名文件 → 不算）
        try:
            from .verify_claim import verification_runs

            runs = verification_runs(evidence.tool_results)
        except Exception:
            runs = []
        if not runs:
            return (None, True) if _mand else (None, False)  # 零验证器 run：任务点名 → 必做缺席
        decided = [r for r in runs if r.get("verdict") in ("pass", "fail")]
        if not decided:
            return None, False  # 全是 unknown（跑过但判不出）→ 不误杀
        named_target = bool(
            re.search(r"(?:^|/|\\)(?:tests?|spec)(?:/|\\)|test_[\w.-]+\.\w{1,5}", v, re.I)
        ) or os.path.basename(v).startswith("test_")
        if named_target:
            try:
                from .completion_contract import _command_matches_required

                sub = [
                    r
                    for r in decided
                    if _command_matches_required(str(r.get("command") or ""), v)
                ]
            except Exception:
                sub = decided
            if not sub:
                # 点名目标从没跑过：任务点名 → 必做缺席（⑬）；context → 不可验证
                if _mand:
                    return None, True
                return None, False  # 点名目标的验证从没跑过 → 不可验证（不是失败）
            decided = sub
        return decided[-1].get("verdict") == "pass", False

    if k == "symbol":
        if repo_root and _symbol_implemented(v, repo_root):
            return True, False
        if v.lower() in text_l:
            return True, False
        return False, False  # 符号/中文需求在代码与交付物均未出现 → 明确缺席，硬块

    if k == "flag":
        if repo_root and _flag_implemented(v, repo_root):
            return True, False
        if v.lower() in text_l:
            return True, False
        return False, False  # flag 未在代码与交付物出现 → 明确缺席，硬块

    # requirement（「交互流畅」「文档完整」类语义要求）与未知 kind：不判，恒定 None
    return None, False


def spec_progress(
    spec_snapshot: Optional[Dict[str, Any]],
    deliverable_text: str,
    repo_root: Optional[str] = None,
    evidence: Optional[SpecEvidence] = None,
) -> Dict[str, Any]:
    """规格进展度（criteria-based；items-based 快照走 legacy 兜底）。

    返回 {done, total, ratio, missing}：
    - done: found=True 的条目数
    - total: 条目总数
    - ratio: done/total（无条目时 0.0）
    - missing: found 不是 True 的条目 value 列表
    """
    snap = spec_snapshot if isinstance(spec_snapshot, dict) else {}
    crit = snap.get("criteria") if isinstance(snap.get("criteria"), list) else []

    if crit:
        evaluated = _evaluate_criteria(snap, evidence or SpecEvidence(), deliverable_text, repo_root)
        done = sum(1 for e in evaluated if e["found"] is True)
        total = len(evaluated)
        ratio = done / total if total else 0.0
        missing = [e["token"] for e in evaluated if e["found"] is not True]
        return {"done": done, "total": total, "ratio": ratio, "missing": missing}

    # items-based fallback（legacy compat，build_spec_snapshot 产出）
    items = snap.get("items") or []
    if not items:
        return {"done": 0, "total": 0, "ratio": 0.0, "missing": []}

    done = 0
    missing: List[str] = []
    for item in items:
        if _spec_token_present(item, str(deliverable_text or ""), repo_root):
            done += 1
        else:
            missing.append(item)
    total = len(items)
    ratio = done / total if total else 0.0
    return {"done": done, "total": total, "ratio": ratio, "missing": missing}


def _criterion_id(kind: str, value: str) -> str:
    """稳定键：去重 / 跨轮 / streak 键都用它（f"{kind}:{value}".lower()）。"""
    return f"{str(kind or '').lower()}:{str(value or '').strip().lower()}"


def _evaluate_criteria(
    snapshot: Optional[Dict[str, Any]], evidence: SpecEvidence,
    deliverable_text: str, repo_root: Optional[str],
) -> List[Dict[str, Any]]:
    """对 snapshot['criteria']（P2 LLM 产出）逐条判定，附 found / token / category /
    mandatory_missing（⑬：origin=task 的 command/test 零执行证据）。"""
    crit = (snapshot or {}).get("criteria") if isinstance(snapshot, dict) else None
    out: List[Dict[str, Any]] = []
    for c in (crit or []):
        if not isinstance(c, dict):
            continue
        kind = c.get("kind")
        value = c.get("value")
        found, _mand = _find_criterion_kind(
            kind, value, evidence, deliverable_text, repo_root,
            origin=str(c.get("origin") or "task"),
        )
        entry = dict(c)
        entry["found"] = found
        entry["mandatory_missing"] = _mand
        entry["id"] = c.get("id") or _criterion_id(kind, value)
        entry["token"] = str(value)  # 弹窗链路（_attach_verification_blocked）只读 token
        if found is True:
            entry["category"] = SPEC_CAT_PRESENT
        elif _mand:
            entry["category"] = SPEC_CAT_MANDATORY_MISSING
        elif found is None:
            entry["category"] = "unverifiable"
        elif kind == "file":
            entry["category"] = SPEC_CAT_SUB_PATH
        else:
            entry["category"] = "missing"
        out.append(entry)
    return out


def spec_verify(
    snapshot: Optional[Dict[str, Any]], evidence: Optional[SpecEvidence],
    deliverable_text: str, repo_root: Optional[str] = None,
) -> Dict[str, Any]:
    """结构化证据对账核心（纯同步、无副作用，criteria-only）。

    legacy items 路径（build_spec_snapshot / _spec_token_present 等正则字符匹配）
    已随 2026-12-10 机制 3 移除。本函数仅评估 snapshot['criteria']（LLM 种子的
    kind 化验收准则），不再产出 items / implemented / missing_in_deliverable /
    classified 等 items-path 输出键。snapshot 中即使残留 legacy items 键，也被
    完全忽略。

    返回键：
      criteria / criteria_informational / criteria_unverifiable  —— 增量三键（恒有，缺省 []）
      verdict          —— 仅 criteria 被评估时输出：FAIL 仅当任一 origin=task
          准则 found is False 或 mandatory_missing（⑬ 必做项缺席）；context 缺项
          只进 informational、未核验 None 只进 unverifiable（都不进 FAIL 分子）
    evidence=None 时返回空增量。
    """
    snap = snapshot if isinstance(snapshot, dict) else {}
    out: Dict[str, Any] = {
        "criteria": [],
        "criteria_informational": [],
        "criteria_unverifiable": [],
    }
    if evidence is None:
        return out

    evaluated = _evaluate_criteria(snap, evidence, deliverable_text, repo_root)
    if evaluated:
        out["criteria"] = evaluated
        out["criteria_informational"] = [
            e for e in evaluated if e.get("origin") == "context" and e["found"] is False
        ]
        # mandatory_missing 的 found 也是 None，但语义是「必做缺席」不是「核验不了」，
        # 不进 unverifiable 列表。
        out["criteria_unverifiable"] = [
            e for e in evaluated
            if e["found"] is None and not e.get("mandatory_missing")
        ]
        task_fail = any(
            e for e in evaluated
            if e.get("origin", "task") == "task"
            and (e["found"] is False or e.get("mandatory_missing"))
        )
        out["verdict"] = "FAIL" if task_fail else "PASS"
    return out


def delivery_patrol_report(
    spec_snapshot: Optional[Dict[str, Any]],
    deliverable_text: str,
    repo_root: Optional[str] = None,
    evidence: Optional[SpecEvidence] = None,
    tool_results: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """交付后整体体检（巡检，2026-12-13）：所有途中门放行后的最后一遍整体回看。

    与三道途中考官的分工：
      - 途中门拦「做没做坏 / 该做的全做没做」，命中就催改或判死；
      - 本函数**不拦、不改 exit_reason**，只把「这一大坨交付物合在一起行不行」
        收成一份结构化体检报告，由收尾挂进返回值 + 账本，供外层/CLI/续接消费。
      这样"整体体检"看得见，又不会在定稿后凭空多一道能推翻前面裁决的硬门。

    返回：
      enabled        任务书逐项核对是否开启（XIAOLEI_SPEC_CROSSCHECK）
      verdict        PASS / WARN / FAIL（无实质检查仍返回 PASS + 空 checklist）
      checklist      逐条打勾：{id,value,kind,origin,state,ok,category,quote}
                     state ∈ done / missing / mandatory_missing / unverified
      done/total/ratio / hard_missing / unverified / informational
                     （硬缺项 / 未核验 / 上下文提示，三档分开）
      deliverables   {written, present, missing, empty} —— 本会话写过的文件路径健康
      verification   {runs, latest} —— 最后一次判定得出的验证器结论
      issues         人类可读问题列表
      summary        一行结论
    """
    enabled = spec_crosscheck_on()
    ev = evidence or SpecEvidence()
    evaluated = _evaluate_criteria(spec_snapshot, ev, deliverable_text, repo_root)

    checklist: List[Dict[str, Any]] = []
    hard_missing: List[str] = []
    unverified: List[str] = []
    informational: List[str] = []
    for e in evaluated:
        found = e.get("found")
        mand = bool(e.get("mandatory_missing"))
        if found is True:
            state, ok = "done", True
        elif found is False:
            state, ok = "missing", False
        elif mand:
            state, ok = "mandatory_missing", False
        else:
            state, ok = "unverified", False
        value = str(e.get("token") or e.get("value") or "")
        origin = str(e.get("origin") or "task")
        checklist.append({
            "id": e.get("id"),
            "value": value,
            "kind": e.get("kind"),
            "origin": origin,
            "state": state,
            "ok": ok,
            "category": e.get("category"),
            "quote": e.get("quote"),
        })
        if not ok:
            if origin == "task":
                (hard_missing if state != "unverified" else unverified).append(value)
            else:
                # 上下文顺带提过的条目：体检报告里提示，但不进 FAIL 分子（宁漏勿误杀）
                informational.append(value)

    total = len(checklist)
    done = sum(1 for c in checklist if c["ok"])

    # 交付物健康：本会话写过的文件在不在盘上、是不是空文件。
    written = sorted({str(p) for p in (ev.written_paths or set()) if p})
    present: List[str] = []
    missing: List[str] = []
    empty: List[str] = []
    for p in written:
        candidates = [p]
        if repo_root and not os.path.isabs(p):
            candidates.append(os.path.join(repo_root, p))
        hit = next((c for c in candidates if os.path.isfile(c)), None)
        if hit is None:
            missing.append(p)
            continue
        try:
            size = os.path.getsize(hit)
        except OSError:
            missing.append(p)
            continue
        (empty if size == 0 else present).append(p)

    # 验证票据：最后一次判定得出的结论（pass/fail），unknown 跳过。
    verification: Dict[str, Any] = {"runs": 0, "latest": None}
    try:
        from .verify_claim import verification_runs

        runs = verification_runs(list(tool_results or []))
        verification["runs"] = len(runs)
        for run in reversed(runs):
            if run.get("verdict") in ("pass", "fail"):
                verification["latest"] = run
                break
    except Exception:
        pass

    issues: List[str] = []
    if hard_missing:
        issues.append(f"任务书点名的 {len(hard_missing)} 项无证据：{'、'.join(hard_missing[:8])}")
    if unverified:
        issues.append(f"{len(unverified)} 项未核验：{'、'.join(unverified[:8])}")
    if informational:
        issues.append(f"另有 {len(informational)} 项上下文提及未做（不计硬缺项）：{'、'.join(informational[:8])}")
    if missing:
        issues.append(f"{len(missing)} 个交付物文件不在盘上：{'、'.join(missing[:5])}")
    if empty:
        issues.append(f"{len(empty)} 个交付物文件为零字节：{'、'.join(empty[:5])}")
    if not issues and (verification.get("latest") or {}).get("verdict") == "fail":
        issues.append("验证器最后一次判定为 fail")

    if hard_missing or missing or empty:
        verdict = "FAIL"
    elif issues:
        verdict = "WARN"
    else:
        verdict = "PASS"

    ratio = done / total if total else 0.0
    _spec_part = f"任务书打勾 {done}/{total}" if total else "无任务书准则"
    summary = f"{_spec_part}；交付物 {len(present)}/{len(written)} 在位"
    if issues:
        summary += f"；{issues[0]}"
    return {
        "enabled": enabled,
        "verdict": verdict,
        "checklist": checklist,
        "done": done,
        "total": total,
        "ratio": ratio,
        "hard_missing": hard_missing,
        "unverified": unverified,
        "informational": informational,
        "deliverables": {
            "written": written,
            "present": present,
            "missing": missing,
            "empty": empty,
        },
        "verification": verification,
        "issues": issues,
        "summary": summary,
    }


def spec_hash(snapshot: Optional[Dict[str, Any]]) -> str:
    """哈希快照的 criteria 内容，用于检测 spec 被篡改/砍掉。

    同一快照多次调用返回相同哈希；criteria 变更（增/删/改）导致哈希不同。
    无 criteria 时返回空快照哈希。
    """
    import hashlib

    snap = snapshot if isinstance(snapshot, dict) else {}
    crit = snap.get("criteria") if isinstance(snap.get("criteria"), list) else []
    stable = [
        {k: c.get(k) for k in ("kind", "value", "origin", "quote", "why")}
        for c in crit if isinstance(c, dict)
    ]
    raw = json.dumps(stable, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def spec_diff(
    prev: Optional[Dict[str, Any]], curr: Optional[Dict[str, Any]],
) -> Dict[str, List[str]]:
    """比较两轮 criteria 快照，返回 {added, removed, changed}。

    - added: curr 中有但 prev 中没有的 criteria id（按 kind:value）
    - removed: prev 中有但 curr 中没有的 criteria id
    - changed: 同 id 但 content 不同的 criteria id（比较 kind/value/origin/quote/why）

    prev=None（首次 run）→ removed/changed 为 []，added 为 curr 的全部 id。
    curr=None → added/changed 为 []，removed 为 prev 的全部 id。

    支持两种快照形态：criteria-based（spec_verify 路径）和 items-based（build_spec_snapshot
    直接产出，无 criteria 时降级，返回原始 item 值）。
    """
    _KIND_BY_SOURCE = {"flag": "flag", "path": "file", "code": "symbol", "feature": "symbol"}

    def _ids(snap):
        if not isinstance(snap, dict):
            return set()
        crit = snap.get("criteria")
        if isinstance(crit, list):
            return {
                c.get("id") or _criterion_id(c.get("kind", ""), c.get("value", ""))
                for c in crit if isinstance(c, dict)
            }
        # 降级：items-based 形态，返回原始 item 值
        return set(snap.get("items") or [])

    def _content(snap, cid):
        if not isinstance(snap, dict):
            return None
        crit = snap.get("criteria")
        if isinstance(crit, list):
            for c in crit:
                if not isinstance(c, dict):
                    continue
                if (c.get("id") or _criterion_id(c.get("kind", ""), c.get("value", ""))) == cid:
                    return {k: c.get(k) for k in ("kind", "value", "origin", "quote", "why")}
            return None
        # 降级：items-based 形态，cid 即原始 item 值
        items = snap.get("items") or []
        sources = snap.get("sources") or {}
        if cid in items:
            kind = _KIND_BY_SOURCE.get(sources.get(cid), "requirement")
            return {"kind": kind, "value": cid, "origin": "task", "quote": "", "why": ""}
        return None

    prev_ids = _ids(prev) if prev is not None else set()
    curr_ids = _ids(curr) if curr is not None else set()

    added = sorted(curr_ids - prev_ids)
    removed = sorted(prev_ids - curr_ids)
    changed = []
    for cid in sorted(prev_ids & curr_ids):
        if _content(prev, cid) != _content(curr, cid):
            changed.append(cid)

    # items-based 形态：还比较顶层 raw（raw 改变会导致 spec 语义变化，记为 spec_hash 条目）
    prev_has_crit = isinstance(prev, dict) and isinstance(prev.get("criteria"), list)
    curr_has_crit = isinstance(curr, dict) and isinstance(curr.get("criteria"), list)
    if prev is not None and curr is not None and not prev_has_crit and not curr_has_crit:
        if prev.get("raw") != curr.get("raw") and "spec_hash" not in changed:
            changed.append("spec_hash")

    return {"added": added, "removed": removed, "changed": changed}


# ── P2：LLM 语义验收准则抽取（XIAOLEI_SPEC_CRITERIA_LLM）──────────────────

# env：auto（默认，LLM 抽取生效）| off（零 LLM 调用，回退 P1 形态）
SPEC_CRITERIA_ENV = "XIAOLEI_SPEC_CRITERIA_LLM"
_SPEC_CRITERIA_TIMEOUT = 15.0
_SPEC_CRITERIA_MAX_TOKENS = 600
_SPEC_CRITERIA_MAX = 12
_SPEC_CRITERIA_LEAK_CHARS = 50


def spec_criteria_mode() -> str:
    """XIAOLEI_SPEC_CRITERIA_LLM = auto(默认)|off。off → 零 LLM 调用，回退 P1 形态。"""
    v = str(os.environ.get(SPEC_CRITERIA_ENV, "auto")).strip().lower()
    return "off" if v in ("off", "0", "false", "no") else "auto"


_SPEC_CRITERIA_PROMPT = """你是验收准则抽取器。从「原始任务」中抽出可结构化验证的验收准则。

kind 白名单：
- file：需创建/修改的文件路径（不含目录）
- dir：需创建/涉及的目录（以 / 结尾）
- command：需执行的命令（写命令原文）
- test：需跑过的测试（写命令原文，如 pytest xxx）
- symbol：代码中需定义的符号（函数/类/变量名）
- flag：代码/配置中需出现的标志（含 -- 的参数）
- requirement：无法确定性核对的语义要求（“交互流畅”“文档完整”等）

origin：
- task：任务书本身要求的验收项（驱动 FAIL）
- context：会话上下文里的前提/背景（仅展示，不驱动 FAIL）

quote：任务书原句（≤120 字）。why：为什么算验收项（≤80 字）。
value ≤120 字符。多条同 id 去重，最多 12 条。只输出一段 JSON，不要 Markdown 代码块。"""


def _validate_criteria(raw: Any, context_brief: str) -> Optional[List[Dict[str, Any]]]:
    """确定性校验 LLM 抽取的 criteria，返回 ≤_SPEC_CRITERIA_MAX 条列表；任一不符 → None。

    规则：
      - 必须是 dict 且含 "criteria" 键，值为 list
      - 每条：kind ∈ 白名单；value 去空白后非空且 ≤120 字符；origin ∈ {task, context}
      - quote/why 截断到 120/80
      - 同 id 去重（保留首条）
      - 封顶 _SPEC_CRITERIA_MAX
      - 泄漏红线：context_brief 非空时，输出整体命中任一 ≥50 字符的 context_brief
        逐字子串 → 整批 None（对齐 session_handler L438-447 滑窗法）
    """
    if not isinstance(raw, dict):
        return None
    crit = raw.get("criteria")
    if not isinstance(crit, list):
        return None
    KINDS = {"file", "dir", "command", "test", "symbol", "flag", "requirement"}
    out: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for c in crit:
        if not isinstance(c, dict):
            continue
        kind = str(c.get("kind", "")).strip().lower()
        value = str(c.get("value", "")).strip()
        origin = str(c.get("origin", "task")).strip().lower()
        if kind not in KINDS:
            continue
        if not value or len(value) > 120:
            continue
        if origin not in ("task", "context"):
            origin = "task"
        quote = str(c.get("quote", "") or "")[:120]
        why = str(c.get("why", "") or "")[:80]
        cid = f"{kind}:{value}".lower()
        if cid in seen:
            continue
        seen.add(cid)
        out.append({
            "id": cid,
            "kind": kind,
            "value": value,
            "origin": origin,
            "quote": quote,
            "why": why,
        })
        if len(out) >= _SPEC_CRITERIA_MAX:
            break
    # 泄漏红线：context_brief 非空时，输出里若逐字包含任一 ≥50 字符子串 → 整批 None
    if context_brief and out:
        cb = str(context_brief)
        dumped = json.dumps(out, ensure_ascii=False)
        if len(cb) >= _SPEC_CRITERIA_LEAK_CHARS:
            for i in range(0, len(cb) - _SPEC_CRITERIA_LEAK_CHARS + 1):
                if cb[i:i + _SPEC_CRITERIA_LEAK_CHARS] in dumped:
                    return None
        elif cb in dumped:
            return None
    return out if out else None


async def llm_extract_criteria(
    task_text: str,
    context_brief: str,
    *,
    timeout: float = _SPEC_CRITERIA_TIMEOUT,
    max_criteria: int = _SPEC_CRITERIA_MAX,
) -> Optional[List[Dict[str, Any]]]:
    """从用户原始任务文本 + 会话上下文，抽取 kind 化验收准则。

    完全复制 spawn._llm_handoff_v2 形状：
      局部 import get_llm_router → 判空/不可用 → None
      asyncio.wait_for(router.chat([user], temperature=0, max_tokens=600), 15)
      re.search(r"{.*}", raw, DOTALL) → json.loads → _validate_criteria
      任何失败 → None，永不抛，绝不阻断开工。
    """
    _task = (task_text or "").strip()
    if not _task:
        return None
    _brief = (context_brief or "").strip()
    _blocks = [_SPEC_CRITERIA_PROMPT, f"原始任务: {_task[:3000]}"]
    if _brief:
        _blocks.insert(1, f"会话上下文（前提，可能是污染，需辨别 task vs context）: {_brief[:2000]}")
    _blocks.append(
        "只输出 JSON：{\"criteria\":[{\"kind\":\"file|dir|command|test|symbol|flag|requirement\","
        "\"value\":\"...\",\"origin\":\"task|context\",\"quote\":\"≤120字原句\",\"why\":\"≤80字理由\"}]}"
    )
    try:
        from core.engine.llm_backend import get_llm_router

        router = get_llm_router()
        if not router or not router.is_available():
            return None
        resp = await asyncio.wait_for(
            router.chat(
                [{"role": "user", "content": "\n".join(_blocks)}],
                temperature=0,
                max_tokens=_SPEC_CRITERIA_MAX_TOKENS,
            ),
            timeout=timeout,
        )
        _raw = str(resp).strip() if resp else ""
        if not _raw:
            return None
        _m = re.search(r"\{.*\}", _raw, re.DOTALL)
        _data = json.loads(_m.group(0) if _m else _raw)
        return _validate_criteria(_data, _brief)
    except Exception:  # noqa: BLE001
        # 任何失败（网络、JSON、超时、解析）→ None，回退 items 兜底，绝不抛
        return None


# ── 与 legacy items-path 兼容的 utility 函数（2026-12-10 机制 3 迁移）────────

# 反引号抽取正则
_SPEC_BACKTICK_RE = re.compile(r"`([^`]+)`")

# flag 抽取正则（--xxx）
_SPEC_FLAG_RE = re.compile(r"--[A-Za-z][A-Za-z0-9_-]*")

# run <name> --xxx → 收敛为 --xxx
_SPEC_RUN_NAME_FLAG_RE = re.compile(r"run\s+<\w+>\s+(--\w+)")

# CJK 条件/叙述碎片（行首锚点，合理化信号）
_CJK_CONDITIONAL_RE = re.compile(r"^(?:（若已存在则|如果已存在则跳过|下执行|已在交付报告|结果为)")

# 多词命令（动词 + 至少一个参数，如 npm run build）
_EVIDENCE_COMMAND_RE = re.compile(r"^(?:npm|git|ls|cat|go|python|pip|docker|node|npx)\s+\S")

# 裸动词（过滤）
_EVIDENCE_BARE_VERBS = {"grep", "pytest", "cat", "ls", "git", "npm", "go", "python", "node", "npx"}

# 脚手架元数据 flag（过滤）
_SCAFFOLD_FLAGS = {"--oneline", "--show-current"}

# 绝对路径（多段，如 /Users/Admin/Desktop/vtr-class）
_ABS_PATH_RE = re.compile(r"^/[^/]+/.+")


def is_actionable_spec_token(token: str) -> bool:
    """判定一个 spec token 是否是可验证的功能项（非叙述/命令/脚手架元数据）。

    过滤：空串、scaffold flag、CJK 条件碎片、裸动词、多词命令、绝对路径、
    提交哈希、脚手架元数据（计划修订版本/agent:/feature/）。
    保留：flag (--xxx)、路径、代码符号、CJK 功能词、run <name> --xxx 模板。
    """
    if not token or not token.strip():
        return False
    t = token.strip()

    # 脚手架元数据 flag
    if t in _SCAFFOLD_FLAGS:
        return False

    # CJK 条件/叙述碎片（行首锚点）
    if _CJK_CONDITIONAL_RE.match(t):
        return False

    # 裸动词
    if t in _EVIDENCE_BARE_VERBS:
        return False

    # 脚手架元数据：计划修订版本 / agent: / feature/
    # （放在多词分支之前，否则 "计划修订版本: N" 含空格+中文会被 CJK 分支放行）
    if re.match(r"^(?:计划修订版本|agent:|feature/)", t):
        return False

    # 多词命令（含空格）
    if " " in t:
        # 含 <name> 模板的（run <name> --dry）是功能模板，保留
        if re.search(r"<\w+>", t):
            return True
        if _EVIDENCE_COMMAND_RE.match(t):
            return False
        # CJK 功能短语（如 "支持导出 PDF"）→ 功能项，保留
        if re.search(r"[一-鿿]", t):
            return True
        # 其它多词（不含模板）→ 命令形态，过滤
        return False

    # 绝对路径（多段）
    if _ABS_PATH_RE.match(t):
        return False

    # 提交哈希
    if re.match(r"^[a-f0-9]{7,}$", t):
        return False

    return True


def _extract_spec_tokens(task_text: str) -> List[str]:
    """从任务文本抽取候选 spec token：反引号段 + 独立 flag。

    反引号段里的 run <name> --xxx 收敛为 --xxx。去重、保序。
    """
    tokens: List[str] = []
    seen: Set[str] = set()

    # 1. 反引号段（先抽，再收敛 run <name> --xxx）
    flagged_spans: Set[Tuple[int, int]] = set()
    for m in _SPEC_BACKTICK_RE.finditer(task_text or ""):
        flagged_spans.add((m.start(), m.end()))
        tok = m.group(1).strip()
        run_m = _SPEC_RUN_NAME_FLAG_RE.search(tok)
        if run_m:
            tok = run_m.group(1)
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    # 2. 独立 flag（不在反引号段内的 --xxx）
    for m in _SPEC_FLAG_RE.finditer(task_text or ""):
        if any(s <= m.start() < e for s, e in flagged_spans):
            continue
        tok = m.group(0)
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    return tokens


def build_spec_snapshot(task_text: str) -> Dict[str, Any]:
    """冻结用户原始任务文本为 spec 快照。

    返回 {"raw", "items", "spec_hash", "version", "sources"}：
      - raw: 原始任务文本
      - items: 过滤后的 actionable spec token 列表（≤50）
      - spec_hash: sha256(items 内容)，同一快照多次调用相同
      - version: 快照格式版本
      - sources: 每条 item → 来源类型 (flag/path/code/feature)
    """
    task_text = str(task_text or "")
    raw_tokens = _extract_spec_tokens(task_text)
    items = [t for t in raw_tokens if is_actionable_spec_token(t)]
    # 去重（保留顺序）
    seen: Set[str] = set()
    deduped: List[str] = []
    for t in items:
        if t not in seen:
            seen.add(t)
            deduped.append(t)
    items = deduped[:50]

    sources = {t: _spec_token_source(t) for t in items}

    import hashlib

    spec_hash = hashlib.sha256(
        json.dumps(items, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()

    return {
        "raw": task_text,
        "items": items,
        "spec_hash": spec_hash,
        "version": "1.0",
        "sources": sources,
    }


def _spec_token_source(token: str) -> str:
    """把 token 分类为 flag / path / code / feature。"""
    t = str(token or "").strip()
    if t.startswith("--"):
        return "flag"
    if t.startswith("`") and t.endswith("`") and len(t) >= 2:
        return "code"
    if "/" in t or "\\" in t:
        return "path"
    return "feature"


def _spec_token_present(
    token: str, text: str, repo_root: Optional[str] = None
) -> bool:
    """单条 spec token 是否落地（实质检查）。

    判定优先级：
      1. 空 token → False
      2. flag (--xxx)：repo_root 时搜代码文件；否则文本子串匹配
      3. 路径（含 / 或 \\ 或绝对路径）：磁盘 exists（file 或 dir）
      4. 短词（≤4 字符，区分度太低）：不走符号搜索，退化文本匹配
      5. 其它（符号/feature）：repo_root 时代码词边界搜；否则文本子串匹配
    """
    if not token or not token.strip():
        return False
    t = token.strip()
    text_l = str(text or "").lower()

    # flag
    if t.startswith("--"):
        if repo_root and os.path.isdir(repo_root):
            return _flag_implemented(t, repo_root)
        return t.lower() in text_l

    # 路径（含 / 或 \\ 或绝对路径）
    if "/" in t or "\\" in t or os.path.isabs(t):
        if repo_root and os.path.isdir(repo_root):
            return _file_exists(t, repo_root)
        if os.path.isabs(t):
            return os.path.isfile(t) or os.path.isdir(t)
        return t.lower() in text_l

    # 短词：不走符号搜索
    if len(t) <= 4:
        return t.lower() in text_l

    # 符号/feature
    if repo_root and os.path.isdir(repo_root):
        if _symbol_implemented(t, repo_root):
            return True
    return t.lower() in text_l


def spec_trim_signal(
    snap: Optional[Dict[str, Any]],
    deliverable_text: str,
    repo_root: Optional[str] = None,
) -> str:
    """检测“自我合理化 + spec token 缺席” → 返回点名判词；否则返回 ""。

    只有在交付物里出现合理化措辞（先出基础版/以后再迭代/留待后续等）
    且 spec items 有缺项时才返判词，避免误杀正常表述。
    """
    if not snap or not isinstance(snap, dict):
        return ""
    items = snap.get("items") or []
    if not items:
        return ""

    text = str(deliverable_text or "")
    text_l = text.lower()

    # 合理化措辞
    rationalization = any(
        phrase in text_l
        for phrase in (
            "先出基础版",
            "以后再",
            "留待后续",
            "再迭代",
            "后续完善",
            "先出基础版再迭代",
            "放以后",
            "暂不实现",
        )
    )
    if not rationalization:
        return ""

    # 找缺项
    missing = []
    for item in items:
        if not _spec_token_present(item, text, repo_root):
            missing.append(item)

    if not missing:
        return ""

    return "规格缺项：" + "、".join(missing) + "（交付物自我合理化，但未落地上述规格点）"


def spec_reconcile(
    snap: Optional[Dict[str, Any]],
    deliverable_text: str,
    repo_root: Optional[str] = None,
    evidence: Optional[SpecEvidence] = None,
) -> Dict[str, Any]:
    """Legacy items-based spec 对账（兼容 wrapper，内部走 spec_verify criteria 路径）。

    返回 {"verdict", "implemented", "missing_in_deliverable", "tested", "classified"}。
    snap 为空或无 items → verdict=NO_SPEC，所有列表空。

    向后兼容：第4位置参数若传路径字符串（非 SpecEvidence），当 repo_root 为空时
    将其视为 repo_root，并置 evidence=None（兼容旧调用 convention
    spec_reconcile(snap, text, "", repo_path)）。
    """
    if isinstance(evidence, str) and not repo_root:
        repo_root = evidence
        evidence = None

    snap = snap if isinstance(snap, dict) else {}
    items = snap.get("items") or []
    sources = snap.get("sources") or {}

    if not items:
        return {
            "verdict": "NO_SPEC",
            "implemented": [],
            "missing_in_deliverable": [],
            "tested": [],
            "classified": [],
            "items": [],
        }

    # 过滤 garbage token（与 middleware 保持一致）
    filtered = [t for t in items if is_actionable_spec_token(t)]
    if not filtered:
        return {
            "verdict": "NO_SPEC",
            "implemented": [],
            "missing_in_deliverable": [],
            "tested": [],
            "classified": [],
            "items": [],
        }

    # 转为 criteria（source → kind 映射）
    _KIND_BY_SOURCE = {"flag": "flag", "path": "file", "code": "symbol", "feature": "symbol"}
    criteria = []
    for item in filtered:
        source = sources.get(item) or _spec_token_source(item)
        kind = _KIND_BY_SOURCE.get(source, "requirement")
        criteria.append({
            "id": f"{kind}:{item}".lower(),
            "kind": kind,
            "value": item,
            "origin": "task",
            "quote": "",
            "why": "",
        })

    # 有证据面时走 spec_verify；否则直接逐条 _spec_token_present 判定（文本/磁盘兜底）
    if evidence is not None:
        verify_snap = {
            "criteria": criteria,
            "raw": snap.get("raw", ""),
            "items": filtered,
            "sources": sources,
        }
        result = spec_verify(verify_snap, evidence, deliverable_text, repo_root)
        evaluated = result.get("criteria", [])
        verdict = result.get("verdict", "FAIL")
        # 给条目补上 source 字段（spec_verify 的条目不带 source）
        for e in evaluated:
            if "source" not in e:
                e["source"] = sources.get(e.get("token", ""), _spec_token_source(str(e.get("token", ""))))
    else:
        text = str(deliverable_text or "")
        evaluated = []
        for c in criteria:
            found = _spec_token_present(c["value"], text, repo_root)
            entry = dict(c)
            entry["found"] = found
            entry["token"] = c["value"]
            entry["source"] = c.get("source") or sources.get(c["value"], _spec_token_source(c["value"]))
            kind = c.get("kind", "requirement")
            if found is True:
                entry["category"] = SPEC_CAT_PRESENT
            elif found is None:
                entry["category"] = "unverifiable"
            elif kind == "file":
                entry["category"] = SPEC_CAT_SUB_PATH
            else:
                entry["category"] = SPEC_CAT_NOT_FOUND
            evaluated.append(entry)
        implemented_tmp = [e["token"] for e in evaluated if e["found"] is True]
        missing_tmp = [e["token"] for e in evaluated if e["found"] is False]
        verdict = "FAIL" if missing_tmp else "PASS"

    implemented = [e["token"] for e in evaluated if e["found"] is True]
    missing = [e["token"] for e in evaluated if e["found"] is False]
    tested = [e["token"] for e in evaluated if e["found"] is True]

    if evidence is None:
        verdict = "FAIL" if missing else "PASS"

    return {
        "verdict": verdict,
        "implemented": implemented,
        "missing_in_deliverable": missing,
        "tested": tested,
        "classified": evaluated,
        "items": filtered,
    }
