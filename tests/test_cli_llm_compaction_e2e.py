#!/usr/bin/env python3
"""
test_cli_llm_compaction_e2e.py — E2E: 锁定本地模型 + 小窗口触发 + 跑真实 CLI.py + 日志断言

验证 2026-10-07 响应性修复:
  context_budget.py L450-454 从 router.chat() (非流式+60s 总超时) 改为
  router.chat_structured_stream() (流式 + T4 看门狗 + 300s 保险丝)。

为什么要逼出真 LLM 分支 (2026-10-08 修正):
  LLM 摘要分支 (L804) 被 compacted_count>0 门槛守着, 而
  _select_entries_to_compact (L251) 要求 total tool_results > protected(2),
  即至少 3 条 tool_results 才会返回 >0。任务若只产生 1-2 条 shell 结果,
  分支静默 return, LLM 根本不跑 (第一轮 "ls -la" 就栽在这)。
  所以任务必须逼 agent 连跑 >=3 次 execute_shell。

marker 语义 (从 context_budget.py 精确抄录):
  L822 "LLM 上下文压缩"   ← LLM 分支真执行的唯一正向 marker (成功/回退都打)
  L462 "LLM 压缩超时"     ← 流式 300s 超时 → 回退模板
  L464 "LLM 压缩失败"     ← 流式异常 → 回退模板
  "使用模板摘要"          ← L462/L464 共享尾巴, 回退的判别子
  L756 "P1 滑窗裁剪后仍"  ← escalation 前置信号 (滑窗+V1 都没压到 85% 下)
  L784 "V1 8-layer压缩"   ← V1 救回, 可能早退, 不到 LLM

判定:
  PASS       : L822 出现 且 "使用模板摘要" 未出现  → 流式 LLM 真出摘要
  FALLBACK   : L822 出现 且 "使用模板摘要" 出现    → 流式仍失败, 回退模板
  NOT_REACHED: L822 未出现                        → 分支没跑 (结果<3 / V1早退)

用法:
  cd /Volumes/资料项目整理/小雷版agent
  .venv/bin/python tests/test_cli_llm_compaction_e2e.py
"""
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent.parent
PYTHON = PROJECT / ".venv" / "bin" / "python"
CLI = PROJECT / "CLI.py"
SELECTION = Path.home() / ".xiaolei" / "model_selection.json"

# ── 参数 ──
WINDOW_BUDGET = "200"   # threshold=170 tokens≈595chars; base 系统提示词 ~400tok, 必超
TASK = (
    "用 execute_shell 工具, 不要合并成一条, 分别执行下面 5 条命令, "
    "每条单独调用一次 execute_shell: "
    "① ls -la /tmp ② df -h ③ ps aux | head -n 40 "
    "④ printenv | sort | head -n 60 ⑤ whoami && id 。"
    "5 条都跑完后, 用一句话汇总这 5 个命令分别看到了什么。"
)
LLM_PORT = 1234
CLI_TIMEOUT = 900          # 本地 27B 思考型模型单步可 stall 数百秒; 给足跑完 5 命令的时间
MAX_ATTEMPTS = 3           # 单次 stall/被杀 不算修复失败 — 重试, 任一次到 LLM 分支即 PASS

# marker — 精确串, 不猜
M_TRIGGER   = "P1 压缩触发"
M_LLM_RUN   = "LLM 上下文压缩"        # L822, 分支执行的唯一正向 marker
M_TIMEOUT   = "LLM 压缩超时"          # L462
M_FAILURE   = "LLM 压缩失败"          # L464
M_FALLBACK  = "使用模板摘要"          # L462/464 共享, 回退判别子
M_ESCALATE  = "P1 滑窗裁剪后仍"       # L756 escalation 前置
M_V1        = "V1 8-layer压缩"        # L784, V1 救回早退

# 模板摘要的固定前缀 (session_memory_compaction.COMPACTION_HANDOFF_PREFIX)。
# 真 LLM 摘要不会有它; _llm_summarize L459-460 在 LLM 文本 ≤20 字时*静默*回退
# 模板且不打 "使用模板摘要" 日志 — 这是 "无回退日志" 唯一漏判的路径, 必须靠
# STM 里的实际摘要文本判别 (L611 写 "[上下文压缩摘要] {summary[:500]}")。
TEMPLATE_PREFIX = "[CONTEXT COMPACTION"
STM_DESC_OPEN   = "[上下文压缩摘要]"


def check_prereqs() -> bool:
    print("═" * 60)
    print("PRE-FLIGHT CHECKS")
    print("═" * 60)
    ok = True
    print(f"\n[1] model_selection: {SELECTION}")
    if SELECTION.exists():
        sel = json.loads(SELECTION.read_text())
        print(f"    model={sel.get('model','?')}  provider={sel.get('provider','?')}")
        m = str(sel.get("model", "")); p = str(sel.get("provider", ""))
        if "local" not in p.lower() and "bonsai" not in m.lower() and "prism" not in m.lower():
            print("    ⚠️  provider 非 local — 会走云 API!"); ok = False
    print(f"\n[2] Local LLM @ 127.0.0.1:{LLM_PORT}")
    try:
        r = urllib.request.urlopen(f"http://127.0.0.1:{LLM_PORT}/v1/models", timeout=5)
        models = [x.get("id") for x in json.loads(r.read()).get("data", [])]
        print(f"    ALIVE: {models}")
    except Exception as e:
        print(f"    DEAD: {e}"); ok = False
    print(f"\n[3] Python: {PYTHON} " + ("" if PYTHON.exists() else "⚠️ not found"))
    print(f"\nPRE-FLIGHT: {'PASS' if ok else 'FAIL'}")
    return ok


def run_cli(log_file: Path) -> int:
    env = os.environ.copy()
    env["XIAOLEI_WINDOW_TOKEN_BUDGET"] = WINDOW_BUDGET
    env["AGENT_LOG_FILE"] = str(log_file)          # 回归测试证实 _init_noninteractive_logging 尊重此 env
    env["AGENT_ENABLE_CONSOLE_LOG"] = "false"

    cmd = [str(PYTHON), str(CLI), TASK]
    print(f"\n{'═'*60}\nRUNNING CLI\n{'═'*60}")
    print(f"  task: {TASK[:60]!r}...")
    print(f"  window={WINDOW_BUDGET}  threshold≈{int(WINDOW_BUDGET)*0.85:.0f}tok  log={log_file}")
    t0 = time.time()
    try:
        r = subprocess.run(cmd, env=env, cwd=str(PROJECT),
                           capture_output=True, text=True, timeout=CLI_TIMEOUT)
        el = time.time() - t0
        print(f"\n  exit={r.returncode}  elapsed={el:.1f}s")
        if r.stdout: print(f"  stdout(tail400): {r.stdout[-400:]}")
        if r.stderr: print(f"  stderr(tail300): {r.stderr[-300:]}")
        return r.returncode
    except subprocess.TimeoutExpired:
        print(f"\n  ⚠️ CLI TIMEOUT {time.time()-t0:.1f}s")
        return -1


def analyze(log_file: Path) -> dict:
    text = log_file.read_text(encoding="utf-8", errors="replace") if log_file.exists() else ""
    r = {
        "bytes": len(text),
        "llm_run":      M_LLM_RUN in text,     # 分支执行
        "timeout":      M_TIMEOUT in text,
        "failure":      M_FAILURE in text,
        "fallback":     M_FALLBACK in text,
        "escalate":     M_ESCALATE in text,
        "v1_saved":     M_V1 in text,
        "trigger":      M_TRIGGER in text,
    }
    # verdict
    if r["llm_run"] and not r["fallback"]:
        r["verdict"] = "PASS"
    elif r["llm_run"] and r["fallback"]:
        r["verdict"] = "FALLBACK"
    else:
        r["verdict"] = "NOT_REACHED"
    # relevant lines
    r["lines"] = [ln for ln in text.splitlines()
                  if any(m in ln for m in
                         [M_LLM_RUN, M_TIMEOUT, M_FAILURE, M_FALLBACK,
                          M_ESCALATE, M_V1, M_TRIGGER])]
    # count tool_results accumulation (each 压缩触发 log ≈ one ReAct step)
    r["trigger_count"] = text.count(M_TRIGGER)
    return r


def resolve_memory_root() -> Path:
    """CLI 里 ContextBudget 压缩摘要落 STM 的目录 (core.paths.data_path("memory")).
    用项目 venv 现算, 避免写死路径; 失败则回退到已知位置。"""
    try:
        r = subprocess.run([str(PYTHON), "-c",
                            "from core.paths import data_path; print(data_path('memory'))"],
                           cwd=str(PROJECT), capture_output=True, text=True, timeout=30)
        p = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
        if p and Path(p).is_dir():
            return Path(p)
    except Exception:
        pass
    return Path.home() / ".小雷版小龙虾" / "memory"


def stm_newest_compression(run_start: float) -> dict:
    """扫描本次运行 (mtime>=run_start) 新写入的 [上下文压缩摘要] STM 条目。
    返回: found, genuine(有无不带模板前缀的), last_text, template_count。
    LLM 分支成功 → 摘要无 [CONTEXT COMPACTION 前缀 (seq 4305 型: 'Here's a thinking process...')。
    8-layer 模板 → 摘要带 [CONTEXT COMPACTION 前缀 (seq 4298-4300 型)。
    _llm_summarize L459-460 在 LLM 文本≤20字时*静默*回退模板且不打日志,
    所以 '无 使用模板摘要 日志' 不足为证 — 必须看 STM 实际文本。"""
    root = resolve_memory_root()
    out = {"root": str(root), "found": 0, "genuine": False,
           "template_count": 0, "last_text": "", "entries": []}
    if not root.exists():
        return out
    for p in sorted(root.glob("*/*_raw.md")):
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        if "上下文压缩摘要" not in txt:
            continue
        if os.path.getmtime(p) < run_start:
            continue
        is_tmpl = TEMPLATE_PREFIX in txt
        m = re.search(re.escape(STM_DESC_OPEN) + r"(.*?)(?=\n{2,}|\Z)", txt, re.S)
        body = (m.group(1).strip() if m else txt[:300])
        out["found"] += 1
        out["entries"].append((os.path.basename(p), is_tmpl, body))
        if is_tmpl:
            out["template_count"] += 1
        else:
            out["genuine"] = True
            out["last_text"] = body
    out["entries"].sort(key=lambda x: int(re.sub(r"\D", "", x[0]) or 0))
    return out


def main() -> int:
    if not check_prereqs():
        print("\nAborting: pre-flight failed."); return 2
    log_file = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        log_file = Path(tempfile.mkdtemp(prefix="compaction_e2e_")) / "agent.log"
        log_file.touch()
        run_start = time.time()
        rc = run_cli(log_file)
        r = analyze(log_file)
        stm = stm_newest_compression(run_start)
        if r["verdict"] != "NOT_REACHED" or attempt == MAX_ATTEMPTS:
            break
        print(f"\n  ↻ 第{attempt}次 LLM 分支未跑到 (本地模型 stall, P1触发×{r['trigger_count']}), 重试...")

    # 升级判定: PASS 需 (日志 L822 + 无回退日志) 且 STM 里本次写入的摘要有"不带模板前缀"的
    #   —— 真正堵住 _llm_summarize 静默回退(≤20字不打日志)的漏洞。
    if r["verdict"] == "PASS" and (stm["found"] == 0 or not stm["genuine"]):
        r["verdict"] = "SILENT_FALLBACK" if r["llm_run"] else "PASS"
        if r["llm_run"]:
            r["note"] = ("L822 有 + 无回退日志, 但本次 STM 写入的压缩摘要均带模板前缀 "
                         f"({stm['template_count']}/{stm['found']}) — LLM 可能静默回退(文本≤20字)")

    print(f"\n{'═'*60}\nRESULTS\n{'═'*60}")
    print(f"  CLI exit={rc}  log={r['bytes']}B  P1压缩触发×{r['trigger_count']}")
    print(f"  LLM分支执行(L822): {r['llm_run']}")
    print(f"  回退判别子(使用模板摘要): {r['fallback']}  超时:{r['timeout']}  异常:{r['failure']}")
    print(f"  escalation前置: {r['escalate']}  V1救回: {r['v1_saved']}")
    print(f"\n  ── STM 摘要文本核查 (root={stm['root']}) ──")
    print(f"  本次写入 [上下文压缩摘要] 条目: {stm['found']}  带模板前缀: {stm['template_count']}  "
          f"真LLM(无前缀): {'是' if stm['genuine'] else '否'}")
    for seq, is_t, body in stm["entries"][-5:]:
        tag = "模板" if is_t else "LLM"
        print(f"    [{tag}] seq={seq}: {body[:70]!r}")
    if "note" in r:
        print(f"\n  ⚠️ {r['note']}")

    print(f"\n  Verdict: {r['verdict']}")
    print(f"\n  相关日志行 ({len(r['lines'])}):")
    for ln in r["lines"][:25]:
        print(f"    {ln}")

    print(f"\n{'═'*60}\nVERDICT\n{'═'*60}")
    if r["verdict"] == "PASS":
        print("  ✅ PASS: 流式 LLM 压缩真出摘要 — L822 有 + 无回退日志 + STM 摘要不带模板前缀 (genuine LLM text)")
        print(f"     修复端到端验证通过 — 本地 Bonsai 流式路径工作正常。 Log: {log_file}")
        return 0
    elif r["verdict"] == "SILENT_FALLBACK":
        print(f"  ❌ SILENT_FALLBACK: LLM 分支跑了但 STM 摘要带模板前缀 — 流式可能静默回退(文本过短/异常未打日志)。")
        print(f"     需看 chat_structured_stream 实际返回。 Log: {log_file}  STM: {stm['root']}")
        return 1
    elif r["verdict"] == "FALLBACK":
        cause = "超时(300s)" if r["timeout"] else "流式异常" if r["failure"] else "回退"
        print(f"  ❌ FALLBACK: LLM 分支跑了但回退模板 ({cause}) — 流式修复未完全生效。")
        print(f"     Log: {log_file}")
        return 1
    else:
        print(f"  ⚠️ NOT_REACHED: L822 未出现 — LLM 分支没跑到。")
        print(f"     可能: tool_results<3 (任务没连跑够 shell) 或 V1 早退。 trigger×{r['trigger_count']} v1_saved={r['v1_saved']}")
        print(f"     Log: {log_file}")
        return 1


if __name__ == "__main__":
    sys.exit(main())


# ── pytest 可收集项 ─────────────────────────────────────────────
# 2026-10-08: 本文件是真实 LLM E2E 脚本 (需本地 27B @1234 + 跑真实 CLI, 单次可达 45min),
# 原本只有 main() 无 pytest item → scripts/run_tests.sh 对每个 test_*.py 跑 pytest
# 时 "0 items collected" (exit 5) 判 FAIL, 拉红全套件门。
# 根因修复: 包一层 real_llm 标记的 pytest item —
#   默认 (无 XIAOLEI_REAL_LLM=1) 经 conftest pytest_collection_modifyitems 自动 skip → exit 0;
#   opt-in 跑法不变: XIAOLEI_REAL_LLM=1 python -m pytest tests/test_cli_llm_compaction_e2e.py
#   (或沿用文档的直跑 .venv/bin/python tests/test_cli_llm_compaction_e2e.py)。

@pytest.mark.real_llm
def test_cli_llm_compaction_e2e():
    """真实 LLM 流式压缩 E2E — 默认 skip (XIAOLEI_REAL_LLM=1 才跑; 需本地 LLM @127.0.0.1:1234)"""
    assert main() == 0
