#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""防死循环「事实锚定」重构 — 确定性对比回放评估脚本 (2026-10-19)。

背景
────
小雷版原循环检测是「数次数」: 同文件读 5 次杀 / 同路径写 10 次杀 / 同目录 shell
探查 3 次拒。两次真实事故里因此**误杀合法进展**:
  · 事故1 (百度热搜): LLM 反复 write_file 改同一份 HTML (每次内容都在变 = 有进展)
    → 被 Layer 5「写 10 次」硬杀, 成稿被丢弃。
  · 事故2 (分析 claude-code 项目): LLM 读 README 多次 (多为工具返回 "[已读] 占位"
    的重复读, 且穿插读了别的文件) → 被 Layer 6a「读 5 次无写入」硬杀。

重构方向 (对齐 OpenCode): 信号锚定「事实/进展」而非「次数」——写同样内容才累计、
读返回占位才累计、shell 输出变化则清零。

本脚本做什么
───────────
不 mock 中间件: 构造两次事故的工具调用序列 (含对照变体), 真实驱动
`LoopDetectionMiddleware.on_plan_check(ctx)`, 记录**第几步硬杀 (jump_to="end")**、
第几步告警、全程是否被杀。再与 `git HEAD` 的旧实现跑同一脚本做对照。

两种跑法
───────
  # A. 单跑当前工作树 (人类可读表 + JSON)
  python tests/eval_loop_guard_fact_anchored.py

  # B. 与 HEAD (改前) 自动对照: 用 git worktree 建旧版树, 子进程方式跑同一脚本
  python tests/eval_loop_guard_fact_anchored.py --compare-vs-head

  # C. 机器可读, 供其它工具消费
  python tests/eval_loop_guard_fact_anchored.py --out /tmp/eval.json --quiet

  # D. pytest 化: from tests.eval_loop_guard_fact_anchored import run_all
  #    (新实现期望由 tests/regress/test_regress_loop_guard_eval_verdicts.py 钉住)

放在 tests/ 而非 scripts/ 的原因: 本仓 `.gitignore:105` 忽略整个 `scripts/`,
新增脚本会变成未跟踪文件 (回归守卫 import 不到)。放 tests/ 可被 git 跟踪,
且 `eval_*.py` 不匹配 pytest 的 `test_*.py` 收集规则, 不会被当测试执行。

约束 (硬性)
──────────
  · 不打外网 (Part A 纯内存; Part B monkeypatch 掉 SandboxExecutor, 不起子进程)
  · 不写生产目录 ~/.xiaolei (只在临时工作目录里造文件)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _ensure_repo_on_path(repo_root: Path) -> None:
    p = str(repo_root)
    if p not in sys.path:
        sys.path.insert(0, p)


# ══════════════════════════════════════════════════════════════════════════
# 场景模型
# ══════════════════════════════════════════════════════════════════════════
# 一个「步骤」= 一个 LLM 工具批次 (对齐 react_core 的真实循环):
#   1. LLM 生成工具调用 → ctx._pending_tool_calls  ← step["pending"]
#   2. chain.on_plan_check(ctx)                     ← 被评估的钩子
#   3. 未中断 → 执行工具 → 结果落 ctx.tool_results   ← step["results"]
# 所以 results 必须**在** on_plan_check 之后追加。

ToolCall = Dict[str, Any]


def fn(name: str, arguments: Dict[str, Any]) -> ToolCall:
    """构造 OpenAI 风格的 pending 工具调用。"""
    return {"function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def res(name: str, arguments: Dict[str, Any], success: bool, result: str) -> Dict[str, Any]:
    """构造 ctx.tool_results 落账条目 (与真实 tool_executor 落账同形)。"""
    return {
        "tool_call": {"name": name, "arguments": arguments},
        "success": success,
        "result": result,
    }


class Scenario:
    def __init__(self, name: str, group: str, expect: str, description: str,
                 steps: List[Dict[str, Any]]):
        self.name = name
        self.group = group          # 事故1 / 事故2 / 对照组
        self.expect = expect        # 人类预期 (不参与断言)
        self.description = description
        self.steps = steps


def _step(pending: List[ToolCall], results: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {"pending": pending, "results": results}


# ── Layer 5 / Layer 2: 写路径 ──────────────────────────────────────────────

def _accident1_write_steps(report: Path, *, vary_content: bool, n: int = 12,
                           with_fetch: bool = True) -> List[Dict[str, Any]]:
    steps = []
    for i in range(n):
        content = f"第{i}版百度热搜报告全文: " + ("新增内容段" * (i + 1)) if vary_content \
            else "同一坨报告内容 (一字未改)"
        pending = [fn("write_file", {"path": str(report), "content": content})]
        if with_fetch and i % 3 == 0:
            pending.append(fn("fetch_url", {"url": "https://www.baidu.com/s?wd=%E7%83%AD%E6%90%9C"}))
        if with_fetch and i % 4 == 1:
            pending.append(fn("web_search", {"query": "百度热搜 今日"}))
        if vary_content:
            # 写完内容变了 → 工具层返回"已写入 N 字符"
            results = [res("write_file", {"path": str(report), "content": content}, True,
                           f"✅ 已写入 {report} ({len(content)} 字符)")]
        else:
            # 内容一字未改 → 工具层返回占位 "文件内容相同，无需写入"
            results = [res("write_file", {"path": str(report), "content": content}, True,
                           f"✅ 文件内容相同，无需写入: {report.name}")]
        if with_fetch and i % 3 == 0:
            results.append(res("fetch_url", {"url": "https://www.baidu.com/s?wd=%E7%83%AD%E6%90%9C"},
                               True, "百度热搜榜: 1. XXX 2. YYY 3. ZZZ"))
        if with_fetch and i % 4 == 1:
            results.append(res("web_search", {"query": "百度热搜 今日"}, True,
                               "搜索结果: 共 10 条 …"))
        steps.append(_step(pending, results))
    return steps


def build_accident1_legit(wd: Path) -> Scenario:
    report = wd / "百度热搜分析报告.html"
    return Scenario(
        "accident1_legit_progress", "事故1",
        "不杀 (旧实现误杀: 每次内容都在变 = 有进展)",
        "同一路径 write_file 12 次, 每次内容都不同 (工具层返回'已写入 N 字符'), "
        "穿插 fetch_url 同一 URL + web_search (还原百度热搜事故) [12 步]",
        _accident1_write_steps(report, vary_content=True, n=12),
    )


def build_accident1_control_same_content(wd: Path) -> Scenario:
    report = wd / "stuck_report.html"
    return Scenario(
        "accident1_control_same_content", "对照组",
        "杀 (真死循环: 连续写同一坨内容)",
        "同一路径 write_file 12 次, 每次内容完全相同 (工具层返回'文件内容相同，无需写入') "
        "[12 步]",
        _accident1_write_steps(report, vary_content=False, n=12, with_fetch=False),
    )


# ── Layer 6a: 同文件读 ────────────────────────────────────────────────────

READ_PLACEHOLDER = "[已读] '{name}' 内容已在上下文中（已读 {n} 次）。利用已有信息继续。"


def build_accident2_legit_interleaved(wd: Path) -> Scenario:
    readme = wd / "README.md"
    other = wd / "package.json"
    readme.write_text("# claude-code\n项目说明…\n", encoding="utf-8")
    other.write_text('{"name": "claude-code"}\n', encoding="utf-8")
    steps = []
    for i in range(6):
        pending = [fn("read_file", {"path": str(readme)}), fn("read_file", {"path": str(other)})]
        results = [
            res("read_file", {"path": str(readme)}, True,
                READ_PLACEHOLDER.format(name="README.md", n=i + 2)),
            res("read_file", {"path": str(other)}, True,
                f'{{"name": "claude-code", "version": "0.{i}"}}\n真实内容'),
        ]
        steps.append(_step(pending, results))
    return Scenario(
        "accident2_legit_interleaved", "事故2",
        "不杀 (新口径: 穿插读别的文件 = 广度探索; 占位读需连续才累计)",
        "反复读 README.md (结果多为 '[已读]' 占位), 每步穿插读 package.json "
        "(真实内容) [6 步]",
        steps,
    )


def build_accident2_control_pure_placeholder(wd: Path) -> Scenario:
    readme = wd / "README_ONLY.md"
    readme.write_text("# readme\n", encoding="utf-8")
    steps = []
    for i in range(6):
        pending = [fn("read_file", {"path": str(readme)})]
        results = [res("read_file", {"path": str(readme)}, True,
                       READ_PLACEHOLDER.format(name="README_ONLY.md", n=i + 2))]
        steps.append(_step(pending, results))
    return Scenario(
        "accident2_control_pure_placeholder", "对照组",
        "杀 (真死循环: 连续读同一文件且每次都拿不到新信息)",
        "只读同一个 README_ONLY.md, 不穿插别的文件, 结果全是 '[已读]' 占位 [6 步]",
        steps,
    )


def build_accident2_control_real_content(wd: Path) -> Scenario:
    f = wd / "CHANGING.md"
    f.write_text("v0\n", encoding="utf-8")
    steps = []
    for i in range(6):
        pending = [fn("read_file", {"path": str(f)})]
        results = [res("read_file", {"path": str(f)}, True, f"# 真实内容 第 {i} 版\n" + "x" * (i + 1))]
        steps.append(_step(pending, results))
    return Scenario(
        "accident2_control_real_content", "对照组",
        "不杀 (新口径: 每次读到真实内容 = 有进展)",
        "只读同一个 CHANGING.md, 但每次结果都是真实内容 (旧实现不看内容 → 误杀) [6 步]",
        steps,
    )


# ── Layer 6b: 同目录 shell 探查 ────────────────────────────────────────────

def _dir_shell_steps(proj: Path, *, vary_output: bool, n: int = 7) -> List[Dict[str, Any]]:
    steps = []
    for i in range(n):
        target = proj / f"f{i}.py"
        target.write_text(f"# module {i}\n", encoding="utf-8")
        cmd = f"find {proj} -name '*.py'"
        out = (f"{proj}/f0.py\n{proj}/f1.py\n… 第 {i} 次探查 (文件有增减)\n" if vary_output
               else f"{proj}/f0.py\n{proj}/f1.py\n（与上次完全相同）\n")
        pending = [fn("execute_shell", {"command": cmd}), fn("read_file", {"path": str(target)})]
        results = [
            res("execute_shell", {"command": cmd}, True, out),
            res("read_file", {"path": str(target)}, True, f"# module {i}\n真实内容"),
        ]
        steps.append(_step(pending, results))
    return steps


def build_accident2_dir_shell_varying(wd: Path) -> Scenario:
    proj = wd / "proj_varying"
    proj.mkdir(parents=True, exist_ok=True)
    return Scenario(
        "accident2_dir_shell_varying", "事故2",
        "不告警 (新口径: 输出变化 = 有新信息 = 有进展)",
        "同一目录反复 find 探查 7 次, 每次输出都不同 (有新信息), 每步读该目录内一个文件 [7 步]",
        _dir_shell_steps(proj, vary_output=True),
    )


def build_accident2_dir_shell_identical(wd: Path) -> Scenario:
    proj = wd / "proj_identical"
    proj.mkdir(parents=True, exist_ok=True)
    return Scenario(
        "accident2_dir_shell_identical", "对照组",
        "告警 (真死循环: 输出一模一样, 世界没变)",
        "同一目录反复 find 探查 7 次, 每次输出完全相同, 每步读该目录内一个文件 [7 步]",
        _dir_shell_steps(proj, vary_output=False),
    )


def build_probe_alternating_placeholder(wd: Path) -> Scenario:
    """红线探针: 两文件交替读, 两边都是 '[已读]' 占位 (真·无进展循环)。

    2026-10-19 效果评估收窄修复: 上一轮把 distinct>=2 降级放开给所有 agent 后,
    该场景曾"全程不杀"(被如实标记为行为收窄/漏杀)。现 Layer 6a 要求"本批至少
    一次有进展读"才降级 → 全占位跨文件仍是世界没变 = 真死循环 → 两版（改前/改后）
    都应在第 3 步硬杀。
    """
    a = wd / "README.md"
    b = wd / "docs.md"
    a.write_text("# a\n", encoding="utf-8")
    b.write_text("# b\n", encoding="utf-8")
    steps = []
    for i in range(6):
        pending = [fn("read_file", {"path": str(a)}), fn("read_file", {"path": str(b)})]
        results = [
            res("read_file", {"path": str(a)}, True, READ_PLACEHOLDER.format(name="README.md", n=i + 2)),
            res("read_file", {"path": str(b)}, True, READ_PLACEHOLDER.format(name="docs.md", n=i + 2)),
        ]
        steps.append(_step(pending, results))
    return Scenario(
        "probe_alternating_two_file_placeholder", "红线探针",
        "两版均应硬杀 (全占位 = 世界没变, 不再被 distinct>=2 降级)",
        "两文件交替读, 两边结果全为 '[已读]' 占位 (世界没变), 无任何写入 [6 步]",
        steps,
    )


def build_probe_dir_identical_batched(wd: Path) -> Scenario:
    """红线探针: 同目录 shell 输出完全一样, 且 find+read 计数一次性跨过阈值。

    验证 Layer 6b 的硬杀红线在新口径下仍在 (输出相同 = 世界没变 → 累计 → 杀);
    注: 分步推进时硬杀分支 (在"已告警"之后) 结构上不可达, 两版一致 — 见报告。
    """
    proj = wd / "proj_batched"
    proj.mkdir(parents=True, exist_ok=True)
    files = []
    for i in range(3):
        f = proj / f"m{i}.py"
        f.write_text("# m\n", encoding="utf-8")
        files.append(f)
    cmd = f"find {proj} -name '*.py'"
    batched = [res("execute_shell", {"command": cmd}, True, "同样的输出\n") for _ in range(6)]
    batched += [res("read_file", {"path": str(f)}, True, "# m\n真实内容") for f in files]
    steps = [
        _step([fn("execute_shell", {"command": cmd})], batched),
        _step([], []),
    ]
    return Scenario(
        "probe_dir_identical_batched", "红线探针",
        "两版均应硬杀 (输出一模一样 → 累计跨过 6 次线)",
        "一次性落账 6 次同目录 find (输出完全相同) + 3 次该目录内 read [2 步]",
        steps,
    )


# ══════════════════════════════════════════════════════════════════════════
# 驱动: 真实调用 LoopDetectionMiddleware.on_plan_check
# ══════════════════════════════════════════════════════════════════════════

def _guess_layer(text: str) -> str:
    if not text:
        return ""
    if "语义循环" in text:
        return "Layer 6b 目录语义循环"
    if "已被读取" in text and "无写入" in text:
        return "Layer 6a 同文件读"
    if "write_file 写入" in text and "未变" in text:
        return "Layer 5 写路径(无进展)"
    if "已被写入" in text:
        return "Layer 5 写路径(旧:次数)"
    if "已调用" in text and "次（阈值" in text:
        return "Layer 2 工具频率"
    if "相同工具调用重复" in text:
        return "Layer 1 哈希"
    return "其它"


async def _run_scenario_async(sc: Scenario) -> Dict[str, Any]:
    from core.multi_agent_v2.agents.middleware import RunContext
    from core.multi_agent_v2.agents.middlewares import LoopDetectionMiddleware

    mw = LoopDetectionMiddleware()
    mw.reset_task_state()
    ctx = RunContext(f"eval::{sc.name}")
    ctx.tool_results = []
    ctx._pending_tool_calls = []
    ctx._is_subagent = False  # 主代理 (事故2 真实身份)

    trace: List[Dict[str, Any]] = []
    kill_step: Optional[int] = None
    warn_step: Optional[int] = None
    kill_layer: str = ""
    prev_warns = 0
    prev_forced = ""

    for idx, st in enumerate(sc.steps, start=1):
        ctx._pending_tool_calls = list(st["pending"])
        try:
            hook = await mw.on_plan_check(ctx)
        except Exception as exc:  # 中间件异常也算"没杀", 如实记录
            trace.append({"step": idx, "error": f"{type(exc).__name__}: {exc}"})
            break
        jump = getattr(hook, "jump_to", "continue") if hook is not None else "continue"
        forced = ctx.forced_instructions or ""
        rec = {
            "step": idx,
            "hook_jump_to": jump,
            "interrupted": bool(ctx.interrupted),
            "n_warnings": len(ctx.warnings),
            "new_warnings": [w[:90] for w in ctx.warnings[prev_warns:]],
            "forced_instructions": forced[:80],
            "exit_reason": ctx.exit_reason,
            "state": {
                # 新实现内部账本 (旧实现无 _write_no_progress → 空)
                "write_no_progress": dict(getattr(mw, "_write_no_progress", {}) or {}),
                "read_file_paths": dict(getattr(mw, "_read_file_paths", {}) or {}),
                "semantic": {
                    os.path.basename(d): {k: v for k, v in s.items() if k != "last_read_files"}
                    for d, s in (getattr(mw, "_semantic_loop_states", {}) or {}).items()
                },
                "tool_freq": {k: v for k, v in mw._tool_freq.items() if k.startswith("write:")},
            },
        }
        trace.append(rec)

        if warn_step is None and (len(ctx.warnings) > prev_warns or (forced and forced != prev_forced)):
            warn_step = idx
        prev_warns = len(ctx.warnings)
        prev_forced = forced

        if jump == "end" or ctx.interrupted:
            kill_step = idx
            kill_layer = _guess_layer(ctx.last_error or ctx.interrupted_reason or "")
            break

        # 未中断 → 执行工具, 结果落账 (与 react_core 同序)
        ctx.tool_results.extend(st["results"])
        ctx._pending_tool_calls = []

    return {
        "name": sc.name,
        "group": sc.group,
        "expect": sc.expect,
        "description": sc.description,
        "n_steps": len(sc.steps),
        "steps_run": len(trace),
        "kill_step": kill_step,
        "kill_layer": kill_layer,
        "warn_step": warn_step,
        "interrupted": bool(ctx.interrupted),
        "last_error": (ctx.last_error or "")[:200],
        "trace": trace,
    }


def run_all_middleware(workdir: Optional[Path] = None) -> Dict[str, Any]:
    """跑全部 Layer 5/6a/6b 场景 (纯内存, 文件只落在临时工作目录)。"""
    builders: List[Callable[[Path], Scenario]] = [
        build_accident1_legit,
        build_accident1_control_same_content,
        build_accident2_legit_interleaved,
        build_accident2_control_pure_placeholder,
        build_accident2_control_real_content,
        build_accident2_dir_shell_varying,
        build_accident2_dir_shell_identical,
        build_probe_alternating_placeholder,
        build_probe_dir_identical_batched,
    ]
    tmp_owned = None
    if workdir is None:
        tmp_owned = tempfile.mkdtemp(prefix="xiaolei-loopeval-")
        workdir = Path(tmp_owned)
    try:
        out: Dict[str, Any] = {}
        for b in builders:
            # 每个场景一个子目录, 避免文件互相污染
            sub = Path(workdir) / b.__name__
            sub.mkdir(parents=True, exist_ok=True)
            sc = b(sub)
            out[sc.name] = asyncio.run(_run_scenario_async(sc))
        return out
    finally:
        if tmp_owned:
            shutil.rmtree(tmp_owned, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════
# Part B: tool_registry execute_shell 探查去重 (事实锚定) 对照
# ══════════════════════════════════════════════════════════════════════════

def _install_fake_sandbox(outputs: List[str]):
    """把 SandboxExecutor.execute_shell 换成按序吐输出的替身 (不起真子进程)。"""
    from core.tools.sandbox_executor import ExecutionStatus, SandboxExecutor, SandboxResult

    original = SandboxExecutor.execute_shell
    cursor = {"i": 0}

    async def _fake(self, command, limits=None, session_id: str = "", background=False):
        i = min(cursor["i"], len(outputs) - 1)
        cursor["i"] += 1
        return SandboxResult(status=ExecutionStatus.COMPLETED, stdout=outputs[i], exit_code=0)

    SandboxExecutor.execute_shell = _fake
    return original


async def _run_shell_dedup_async(cases: List[Dict[str, Any]]) -> Dict[str, Any]:
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell

    out: Dict[str, Any] = {}
    for case in cases:
        _handle_execute_shell._cmd_count = {}
        original = _install_fake_sandbox(case["outputs"])
        try:
            verdicts = []
            for cmd in case["commands"]:
                r = await _handle_execute_shell(
                    {"command": cmd, "mode": "sandbox", "_session_id": "eval"})
                verdicts.append({
                    "command": cmd[:60],
                    "rejected": r.get("success") is False,
                })
            first_reject = next((i + 1 for i, v in enumerate(verdicts) if v["rejected"]), None)
            out[case["name"]] = {
                "name": case["name"],
                "group": case["group"],
                "expect": case["expect"],
                "n_calls": len(verdicts),
                "first_reject_call": first_reject,
                "verdicts": verdicts,
            }
        finally:
            _handle_execute_shell._cmd_count = {}
            from core.tools.sandbox_executor import SandboxExecutor
            SandboxExecutor.execute_shell = original
    return out


def run_all_shell_dedup() -> Dict[str, Any]:
    _LS = "ls /tmp"
    cases = [
        {
            "name": "shell_dedup_identical_output",
            "group": "对照组",
            "expect": "第3次拒 (真·无新信息)",
            "commands": [_LS, _LS, _LS],
            "outputs": ["same-payload"],
        },
        {
            "name": "shell_dedup_varying_output",
            "group": "事故1",
            "expect": "全程不拒 (旧实现第3次误拒)",
            "commands": [_LS, _LS, _LS, _LS, _LS, _LS],
            "outputs": [f"payload-{i}" for i in range(8)],
        },
        {
            "name": "shell_dedup_same_intent_varying_output",
            "group": "事故1",
            "expect": "全程不拒 (同意图换写法但拿到不同结果 = 有新信息)",
            "commands": ["ls /tmp | grep -i aaa", "ls /tmp | grep -i bbb",
                         "ls /tmp | grep -i ccc", "ls /tmp | grep -i ddd"],
            "outputs": [f"match-{i}" for i in range(8)],
        },
    ]
    return asyncio.run(_run_shell_dedup_async(cases))


# ══════════════════════════════════════════════════════════════════════════
# 元信息 / 报告
# ══════════════════════════════════════════════════════════════════════════

def _md5(p: Path) -> str:
    try:
        return hashlib.md5(p.read_bytes()).hexdigest()[:12]
    except OSError:
        return "N/A"


def collect_meta(repo_root: Path) -> Dict[str, Any]:
    def _git(args: List[str]) -> str:
        try:
            return subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True,
                                  text=True, check=False).stdout.strip()
        except OSError:
            return ""

    return {
        "repo_root": str(repo_root),
        "git_head": _git(["rev-parse", "HEAD"])[:12],
        "git_branch": _git(["rev-parse", "--abbrev-ref", "HEAD"]),
        "middlewares_md5": _md5(repo_root / "core/multi_agent_v2/agents/middlewares.py"),
        "tool_registry_md5": _md5(repo_root / "core/multi_agent_v2/tools/tool_registry.py"),
        "python": sys.version.split()[0],
    }


def evaluate(repo_root: Optional[Path] = None, *, with_shell_dedup: bool = True) -> Dict[str, Any]:
    repo_root = Path(repo_root) if repo_root else PROJECT_ROOT
    _ensure_repo_on_path(repo_root)
    result: Dict[str, Any] = {"meta": collect_meta(repo_root)}
    result["middleware_scenarios"] = run_all_middleware()
    if with_shell_dedup:
        try:
            result["shell_dedup_scenarios"] = run_all_shell_dedup()
        except Exception as exc:  # Part B 失败不得拖垮 Part A
            result["shell_dedup_scenarios"] = {"__error__": f"{type(exc).__name__}: {exc}"}
    return result


def run_all(**kw) -> Dict[str, Any]:
    """pytest 化入口。"""
    return evaluate(**kw)


def _fmt_kill(r: Dict[str, Any]) -> str:
    if r.get("kill_step"):
        return f"第 {r['kill_step']} 步 ({r.get('kill_layer') or '?'})"
    return "全程未杀"


def print_report(result: Dict[str, Any]) -> None:
    meta = result["meta"]
    print("=" * 96)
    print(f"repo={meta['repo_root']}")
    print(f"HEAD={meta['git_head']}  branch={meta['git_branch']}")
    print(f"middlewares.py md5={meta['middlewares_md5']}  "
          f"tool_registry.py md5={meta['tool_registry_md5']}")
    print("=" * 96)
    print("\n[Part A] LoopDetectionMiddleware.on_plan_check 回放\n")
    hdr = f"{'场景':<40}{'组':<8}{'杀于':<26}{'首告警步':<10}"
    print(hdr)
    print("-" * 96)
    for name, r in result.get("middleware_scenarios", {}).items():
        print(f"{name:<40}{r.get('group', ''):<8}{_fmt_kill(r):<26}"
              f"{str(r.get('warn_step') or '-'):<10}")
    print("\n  预期说明:")
    for name, r in result.get("middleware_scenarios", {}).items():
        print(f"   · {name}: {r.get('expect')}")

    shell = result.get("shell_dedup_scenarios", {})
    if shell and "__error__" not in shell:
        print("\n[Part B] execute_shell 探查去重 (tool_registry) 回放\n")
        print(f"{'场景':<44}{'组':<8}{'首次拒绝':<12}")
        print("-" * 96)
        for name, r in shell.items():
            fr = r.get("first_reject_call")
            print(f"{name:<44}{r.get('group', ''):<8}{(f'第 {fr} 次' if fr else '不拒'):<12}")
        print("\n  预期说明:")
        for name, r in shell.items():
            print(f"   · {name}: {r.get('expect')}")
    elif shell:
        print(f"\n[Part B] 失败 (跳过): {shell.get('__error__')}")


def print_comparison(old: Dict[str, Any], new: Dict[str, Any]) -> None:
    print("\n" + "=" * 96)
    print("改前 (HEAD) vs 改后 (工作树) 对照")
    print(f"  改前: HEAD={old['meta']['git_head']}  middlewares.md5={old['meta']['middlewares_md5']}"
          f"  tool_registry.md5={old['meta']['tool_registry_md5']}")
    print(f"  改后: HEAD={new['meta']['git_head']}  middlewares.md5={new['meta']['middlewares_md5']}"
          f"  tool_registry.md5={new['meta']['tool_registry_md5']}")
    print("=" * 96)

    def _cell(r: Optional[Dict[str, Any]]) -> str:
        if r is None:
            return "—"
        cell = f"第{r['kill_step']}步" if r.get("kill_step") else "不杀"
        return f"{cell}/告警{r.get('warn_step') or '-'}"

    print(f"\n{'场景':<40}{'改前 杀/告警':<18}{'改后 杀/告警':<18}{'结论'}")
    print("-" * 96)
    for name in new.get("middleware_scenarios", {}):
        o = old.get("middleware_scenarios", {}).get(name)
        n = new["middleware_scenarios"][name]
        if o is None:
            verdict = "旧数据缺失"
        elif bool(o.get("kill_step")) != bool(n.get("kill_step")):
            if o.get("kill_step") and not n.get("kill_step"):
                verdict = ("⚠️ 行为收窄: 无进展循环不再硬杀"
                           if n.get("group") == "漏杀探针" else "✅ 误杀已消除")
            else:
                verdict = "⚠️ 新增硬杀(漏杀?)"
        elif o.get("kill_step") and n.get("kill_step") and o["kill_step"] != n["kill_step"]:
            verdict = f"两者都杀 (步号 {o['kill_step']}→{n['kill_step']})"
        elif (o.get("warn_step") or 0) != (n.get("warn_step") or 0):
            verdict = f"均不杀; 告警步 {o.get('warn_step') or '-'}→{n.get('warn_step') or '-'}"
        else:
            verdict = "一致"
        print(f"{name:<40}{_cell(o):<18}{_cell(n):<18}{verdict}")

    os_ = old.get("shell_dedup_scenarios", {})
    ns_ = new.get("shell_dedup_scenarios", {})
    if os_ and ns_ and "__error__" not in os_ and "__error__" not in ns_:
        print(f"\n{'[Part B] shell 去重':<40}{'改前':<14}{'改后':<14}{'结论'}")
        print("-" * 96)
        for name in ns_:
            o = os_.get(name, {})
            n = ns_[name]
            of, nf = o.get("first_reject_call"), n.get("first_reject_call")

            def _c(x):
                return f"第{x}次" if x else "不拒"
            if bool(of) != bool(nf):
                verdict = "✅ 误拒已消除" if of and not nf else "⚠️ 新增拒绝"
            else:
                verdict = "一致"
            print(f"{name:<40}{_c(of):<14}{_c(nf):<14}{verdict}")


def _cleanup_worktree(path: Path, repo_root: Path) -> None:
    subprocess.run(["git", "worktree", "remove", "--force", str(path)],
                   cwd=str(repo_root), capture_output=True, text=True, check=False)
    subprocess.run(["git", "worktree", "prune"], cwd=str(repo_root),
                   capture_output=True, text=True, check=False)


def run_head_worktree_eval(repo_root: Path, tmp_root: Optional[Path] = None) -> Dict[str, Any]:
    """在 `git worktree add --detach HEAD` 的旧版树上, 子进程方式跑同一脚本。"""
    tmp_root = Path(tmp_root) if tmp_root else Path(tempfile.mkdtemp(prefix="xiaolei-oldtree-"))
    wt = tmp_root / "oldtree"
    out_json = tmp_root / "old_result.json"
    created = False
    try:
        subprocess.run(["git", "worktree", "add", "--detach", str(wt), "HEAD"],
                       cwd=str(repo_root), check=True, capture_output=True, text=True)
        created = True
        # 把本脚本拷进旧树 (旧树没有这个新增文件), 保证两棵树跑的是同一份脚本
        rel_dir = Path(__file__).resolve().parent.name  # "tests" (与仓库布局一致)
        (wt / rel_dir).mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(__file__), wt / rel_dir / Path(__file__).name)
        proc = subprocess.run(
            [sys.executable, str(wt / rel_dir / Path(__file__).name),
             "--out", str(out_json), "--quiet"],
            cwd=str(wt), capture_output=True, text=True, timeout=600, check=False,
        )
        if not out_json.exists():
            raise RuntimeError(
                f"旧树脚本未产出 JSON (rc={proc.returncode})\nSTDOUT:\n{proc.stdout[-2000:]}"
                f"\nSTDERR:\n{proc.stderr[-2000:]}")
        return json.loads(out_json.read_text(encoding="utf-8"))
    finally:
        if created:
            _cleanup_worktree(wt, repo_root)
        elif wt.exists():
            shutil.rmtree(wt, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════════

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo-root", default=str(PROJECT_ROOT),
                    help="要评估的仓库根 (默认取脚本所在仓库)")
    ap.add_argument("--out", help="把 JSON 结果写到该文件")
    ap.add_argument("--quiet", action="store_true", help="不打印人类可读表")
    ap.add_argument("--compare-vs-head", action="store_true",
                    help="用 git worktree 建 HEAD 旧版树, 自动跑改前/改后对照")
    ap.add_argument("--no-shell-dedup", action="store_true", help="跳过 Part B")
    args = ap.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    new = evaluate(repo_root, with_shell_dedup=not args.no_shell_dedup)

    if args.compare_vs_head:
        old = run_head_worktree_eval(repo_root)
        new["comparison"] = old
        if not args.quiet:
            print_report(new)
            print_comparison(old, new)

    if args.out:
        Path(args.out).write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.quiet and not args.out:
        print(json.dumps(new, ensure_ascii=False, indent=2))
    if not args.quiet and not args.compare_vs_head:
        print_report(new)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
