"""
Workflow 产物命名契约 — LLM 生成 JS Workflow 脚本的唯一硬门禁

事故 2026-09-20（"GitHub 热门项目深度分析"任务）：
  LLM 生成的 workflow 有 8 个 agent 并行在桌面同一目录写文件，零协调：
  - 产物文件名（github-hot-analysis.md / analysis_report_*.html）与任何 agent 无关，
    无法追溯"谁写的、谁覆盖了谁"
  - "热门 Topics" agent 21:10 填好的报告卡片，21:13 被 "Star 增速" 分支的子代理
    顺手写的"报告"整体覆盖，内容丢失
  - "生成报告" agent 交接只拿到文本指针（"✅ 已生成 xxx"），上游真实数据全部丢失

设计取舍（用户确认的折中方案）：
  * 不强制 workflow 结构 — 阶段数 / parallel / DAG / 报告形式由 LLM 自由发挥，
    模板只作参考（见 WORKFLOW_CONTRACT_GUIDE，语气为"结构自由 + 命名红线"）
  * 唯一硬门禁：每个 agent() 调用的产物文件路径（.html/.htm/.md）文件名必须
    包含本脚本中某个 agent 的 label（去空格/下划线归一后子串匹配）
    → 自己写的产物用自己的 label 前缀；引用上游产物用上游的 label 名
  * 产物引用的本地资源（src=/href=/require 引的 .js/.css/图片等）必须由本脚本
    某个 agent 写出或宿主已存在（2026-10-18 补, 规则 c — 国际象棋事故:
    chess_final_game.html 引用没人会写的 engine/pieces 模块, 产物打不开。
    注: 只挡"静态可判定"的缺口; "脚本里有声明但 agent 运行时被杀"属于
    P0 循环误杀的下游, 归 DAG 级汇总核验, 不在本门禁职责内）
  * .json/.py 等不硬查（GUIDE 里软性建议带 label）
  * URL 与含 ${} 的动态路径不查（静态判定不可靠，宁缺勿误杀）

拒绝路径：chat_handler._llm_write_workflow 生成后 lint → 违规则带反馈重生成 1 次
→ 仍违规则回退固定单 agent 模板。用户手写的 .js 不走此门禁（保持自由）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from typing import List, Optional, Tuple

__all__ = [
    "WORKFLOW_CONTRACT_GUIDE",
    "normalize_label",
    "lint_workflow_script",
    "violations_to_feedback",
    "js_syntax_error",
    "extract_communicates_with",
]

# 硬查的产物扩展名（文档/报告/代码类事故面）；.json/.py 等仅软建议。
# 2026-10-28: 补 js/mjs —— 贪吃蛇事故 run 1793149936：整合节点把完整 HTML
# 写成 integrated_game_snake_game.js，.js 不在列 → _artifact_paths 过滤掉，
# 门禁根本看不见该产物，"后缀/内容不一致"无人拦。
_ARTIFACT_EXTS_RE = r"\.(?:html|htm|md|markdown|js|mjs)"
WORKFLOW_CONTRACT_GUIDE = """
【Workflow 生成契约（结构自由 + 命名红线）】
workflow 结构（阶段数、parallel/DAG/pipeline 组合、agent 数量、报告形式）由你按任务复杂度自由决定，
上方模板仅作参考，不要求逐字套用。
但以下红线必须满足，否则脚本会被机器校验拒绝：
  1. 每个 agent() 调用必须带 label（单个词、不含空格，如 "trending_top"、"report_final"）。
  2. 文档/报告类产物（.md/.markdown，以及非入口页的 .html）文件名必须包含某个 agent 的 label，
     例如 label "trending_top" → 写 ~/Desktop/trending_top_周榜.html。
     **豁免（不必带 label，直接用标准名）**：
       · 代码模块 .js/.mjs（engine.js、collision.js、renderer.js 这类名字是常规写法）；
       · 网页入口 index.html / index.htm（整个脚本里只能有一个 agent 写它）。
  3. 下游 agent 引用上游产物时，直接用带该上游 label 的文件名（并行 agent 之间靠文件名区分归属，
     同名或无主文件名会被互相覆盖）。
  4. 交付物要「浏览器双击打开」就必须是 .html/.htm，不能是 .js（浏览器会把 .js 当纯文本显示）。
  5. 每个 agent() 的 prompt 都要写明**产物文件路径**，包括分析/评估/审查这类"只出结论"的节点
     （例如 /tmp/agent_run/analysis.md）。子代理的完成门只认 write_file 落盘记录：
     只在答复里给结论会被判 missing_deliverable，整个节点失败、下游拿不到东西
     （2026-10-28 真机 ⑧ run 1793187877: 分析节点写"生成结构化分析"没给文件 →
      子代理自称"上轮已完整交付" → 完成门驳回 → 整条 Tournament 在第 1 个节点断掉）。
     例外：prompt 里明确写「不要写文件 / 只输出文本」的节点不受此限。
  6. `$dag` 的 `depends` 只能写**同一 `$dag({...})` 对象里的节点名（key）**，不能写 agent 的 label
     （label 只是调试展示名）。下游取上游结果同样用节点名：节点 `架构设计:` →
     `depends: ["架构设计"]`、`${ctx["架构设计"]}`；写成 `depends: ["arch_design"]`
     会被机器拒收。字段名要拼全 `depends`（不是 `deps`）——写成 `deps` 依赖边会被
     静默忽略，节点拿不到任何上游结果，同样会被机器拒收。
   说明：label 仅作展示/调试用途。下游取上游结果应以节点 key 为准（`ctx["<节点 key>"]`）；
   虽然运行期对 `ctx["<label>"]` 做了别名兜底，但别依赖它——把 label 写进 `ctx[...]` 的
   脚本会被门禁打回重生成。

【合规示例（照此结构写；文件名用具体名，绝不要 xxx / TODO / placeholder）】
```
export const meta = { name: "示例", phases: [{ title: "执行" }] }
export default async function () {
  phase("执行")
  // 每个 agent 带 label；.md/.html 产物名带自己的 label 前缀；显式给 timeout。
  const plan = await agent(
    "输出方案到 ~/Desktop/designer_plan.md，用 write_file 落盘。",
    { label: "designer", timeout: 300 }
  )
  // 下游引用上游"写出"的真实文件（engineer_chess.js 由下面的 agent 写出）。
  const game = await agent(
    "用 write_file 写出 ~/Desktop/engineer_chess.js（国际象棋逻辑），" +
    "再写 ~/Desktop/engineer_index.html 引用 ./engineer_chess.js，浏览器可直接打开。",
    { label: "engineer", timeout: 600 }
  )
  return await agent(
    "复核交付物并把结论写到 ~/Desktop/reviewer_report.md，用 write_file 落盘。",
    { label: "reviewer", timeout: 300, isFinal: true }
  )
}
```
要点：① 每个 agent() 都带 label 和显式 timeout；② 文档/报告类产物文件名带自己 label 前缀；
③ 被引用的本地文件（engineer_chess.js）必须由脚本里某个 agent 写出，或改用 CDN / 内联；
④ 浏览器双击交付必须是 .html，不能是 .js；⑤ 末节点 isFinal: true。
强烈建议（非强制）：
  • 收集类 agent 额外把结构化数据写入 .json 数据文件（文件名同样带 label 前缀），
    下游分析/报告阶段读数据文件，而不是依赖上游 agent 的散文摘要。
  • 每个 agent() 给合理 timeout；最后一个 agent 传 isFinal: true。
  • 节点若要与**特定**节点对齐接口/文件名，可在 $dag 节点 spec 里加可选字段
    `communicates_with: ["<节点名或 agent label>", ...]`（例：
    `ui: { task: ..., depends: ["engine"], communicates_with: ["engine"] }`）。
    编排起跑该节点时会把这几方的操作账本切片（已写了哪些文件、暴露了哪些接口）
    注入它的 prompt，减少"各写各的、接口零交集"。**不写 = 不报错**，落回全局花名册；
    这不是硬门禁，不影响产物命名校验。

【脚本里可用的 API（白名单，只有这些）】
  phase(title)                      → 阶段分隔
  log(msg)                          → 打日志
  agent(prompt, opts)               → 派一个子代理；opts: {label, isFinal, timeout, agentType}
  batchAgents(specs, timeout)       → 批量派发
  parallel([() => agent(...), ...]) → 并行（每个元素是函数，不是已发起的 Promise）
  $dag({节点名: {task: () => ..., depends: [...]}}) → 声明式 DAG
     · depends 只能写**同一 $dag({...}) 对象里的节点名（key）**，不是 agent 的 label
     · 取上游结果同样用节点名：节点 `架构设计:` → `depends: ["架构设计"]` / `${ctx["架构设计"]}`
     · 可选 communicates_with: ["节点名", ...] —— 声明"本节点要跟谁对齐接口"，
       编排会把这些节点的操作账本切片注入 prompt（不写不影响执行）
  pipeline(items, ...stages)        → 流水线
  workflow(nameOrRef, args)         → 嵌套子 workflow
  args / budget                     → 入参 / 预算
  ⚠️ 没有 write / read / fs / require / import('fs') 这类文件 I/O 全局（2026-10-28 ⑦ 事故:
     `await write(path, content)` → ReferenceError → 整条编排崩掉、已跑完的 agent 全丢）。
     要落盘就把「写文件」写进 agent 的 prompt 里，由 agent 自己调 write_file 工具完成；
     脚本只负责编排，不碰文件系统。
"""

_LABEL_RE = re.compile(
    r"""(?<![\w])label\s*:\s*(?:"([^"]*)"|'([^']*)'|`([^`]*)`|([A-Za-z_$][\w$]*))"""
)
# 路径 token: 目录形式 (~/ / ./) 与裸文件名都收; 末尾必须是产物扩展名才查
_PATH_TOKEN_RE = re.compile(
    r"(?:~/|/|\./)?[A-Za-z0-9_\u4e00-\u9fff][A-Za-z0-9_\-.\u4e00-\u9fff/]*"
)
_URL_RE = re.compile(r"https?://[^\s`\"'<>]+")
_AGENT_CALL_RE = re.compile(r"(?<![A-Za-z0-9_$])agent\(")
# 被引用的本地资源扩展名（HTML 产物 src/href 与 require()/import() 引用的事故面）
_ASSET_EXT_RE = re.compile(
    r"\.(?:js|mjs|cjs|css|json|py|png|jpe?g|gif|svg|webp|avif|woff2?|ttf|otf)\b", re.I)
# 引用形态: src="x" / href='x' / require("x") / import('x') — 纯散文里提库名不算;
# 值定界符容忍反斜杠转义 (LLM 常在双引号串里写 src=\"x.js\")
_ASSET_REF_RE = re.compile(
    r"""(?:\b(?:src|href)\s*=\s*\\?|require\s*\(\s*\\?|import\s*\(\s*\\?)["'`]([^"'`\s\\]+?)\\?["'`]""",
    re.I)
# 写出的文件扩展名（判"本脚本有没有 agent 会写出该资源"用, 比 _ARTIFACT_EXTS_RE 宽）
_WRITTEN_EXTS_RE = (
    r"\.(?:html|htm|md|markdown|js|mjs|cjs|css|json|py|png|jpe?g|gif|svg|webp|avif|woff2?|ttf|otf)$"
)


def js_syntax_error(script: str, *, timeout: float = 20.0) -> str:
    """用 `node --check` 校验脚本的 ESM 语法。返回错误摘要（空串 = 通过/无法校验）。

    2026-10-28 真机（run 1793179124，P6 迭代循环）：LLM 写的脚本模板串少一个收尾
    反引号 —— `lint_workflow_script` 是**文本/正则**检查（label / 后缀 / 跨引用），
    看不见模板串是否闭合；`_validate_workflow_script` 是语义检查。于是脚本原样交给
    Node：

        [JS!] SyntaxError: missing ) after argument list
        编排完成但无结果: SyntaxError: missing ) after argument list

    结果 **0 个 agent 跑起来**，整条编排零产出，用户只看到一段 Node 栈；而且不像
    lint 拒收那样会降级到固定模板（那条路径根本没触发）。

    Node 本来就是 workflow 的运行时，所以直接用它的 parser 校验（不引第三方依赖）。
    无 node / 校验超时 / 其它异常 → 返回空串（fail-open：校验器自身的问题绝不拦住
    执行，与"宁缺勿误杀"一致）。
    """
    text = str(script or "")
    if not text.strip():
        return ""
    node = shutil.which("node")
    if not node:
        return ""
    tmpdir = None
    try:
        tmpdir = tempfile.mkdtemp(prefix="wf_syntax_")
        path = os.path.join(tmpdir, "check.mjs")  # .mjs → 按 ESM 解析
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        proc = subprocess.run(
            [node, "--check", path],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode == 0:
            return ""
        raw = (proc.stderr or proc.stdout or "").strip()
        if not raw:
            return "JS 语法校验失败（node --check 非零退出，无 stderr）"
        # 去掉临时路径，只留可读的错误行
        lines = [
            ln.replace(path, "workflow.mjs").strip()
            for ln in raw.splitlines()
            if ln.strip()
        ]
        keep = [ln for ln in lines if "SyntaxError" in ln or "workflow.mjs:" in ln]
        msg = " | ".join(keep or lines[:2])
        return msg[:300]
    except Exception:
        return ""
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)


def normalize_label(s: str) -> str:
    """label / 文件名归一：去空格/下划线/连字符 + casefold（中文不受影响）"""
    return re.sub(r"[\s_\-]+", "", s or "").casefold()


def _labels_in_args(args: str) -> List[str]:
    """提取调用参数里的静态 label 字面量（变量 label 不算）"""
    out: List[str] = []
    for m in _LABEL_RE.finditer(args):
        out.append(m.group(1) or m.group(2) or m.group(3) or "")
    return out


def _extract_call_args(script: str, open_paren_idx: int) -> Optional[str]:
    """从 '(' 位置做引号感知（含反引号 ${} 嵌套）的配平扫描，返回参数文本；解析失败返回 None"""
    j = open_paren_idx + 1
    n = len(script)
    depth = 1
    quote: Optional[str] = None
    bt_stack: List[int] = []  # 反引号 ${} 代码段的花括号深度
    while j < n and depth > 0:
        ch = script[j]
        if quote:
            if ch == "\\":
                j += 2
                continue
            if quote == "`" and ch == "$" and j + 1 < n and script[j + 1] == "{":
                # 帧起值必须 0（本函数弹帧条件是 < 0）：${IDENT} 无嵌套花括号时，
                # 闭 } 把 0→-1 落帧回反引号模式。若起值 1，闭 } 只到 0 不落帧，
                # 扫描器永久卡在代码模式 → 后续 agent() 调用参数串味、
                # _index_producers 误计 → index.html 唯一产出者豁免失效 → 合规
                # $dag 脚本报 9 条假违规被整条打回（2026-11-03 手写 5 节点 DAG 实测定）。
                bt_stack.append(0)
                quote = None
                j += 2
                continue
            if ch == quote:
                quote = None
            j += 1
            continue
        # 代码模式
        if ch in "\"'`":
            quote = ch
            j += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return script[open_paren_idx + 1 : j]
            j += 1
            continue
        elif ch == "{" and bt_stack:
            bt_stack[-1] += 1
        elif ch == "}" and bt_stack:
            bt_stack[-1] -= 1
            if bt_stack[-1] < 0:
                bt_stack.pop()
                quote = "`"  # 回到反引号模板文本模式
        j += 1
    return None


def _artifact_paths(args: str) -> List[Tuple[str, int]]:
    """提取调用参数文本里的产物路径 token。

    跳过三类 (静态不可判定, 宁缺勿误杀):
      - URL 内的路径 (https://... 整段是引用不是产物)
      - 紧跟 ${...} 模板插值的动态文件名
    """
    url_spans = [m.span() for m in _URL_RE.finditer(args)]
    out: List[Tuple[str, int]] = []
    for m in _PATH_TOKEN_RE.finditer(args):
        token = m.group(0)
        start, end = m.span()
        if not re.search(_ARTIFACT_EXTS_RE + "$", token, re.I):
            continue
        if any(s <= start < e for s, e in url_spans):
            continue
        ctx = args[max(0, start - 40) : start]
        if re.search(r"\$\{[^{}]*\}[_\-]*$", ctx):
            continue  # ${Date.now()}_xxx.html 类动态名, 静态查不了
        out.append((token, start))
    return out

def _find_agent_calls(script: str) -> List[Tuple[int, str]]:
    calls: List[Tuple[int, str]] = []
    for m in _AGENT_CALL_RE.finditer(script):
        open_idx = m.end() - 1
        args = _extract_call_args(script, open_idx)
        if args is not None:
            calls.append((m.start(), args))
    return calls


# ════════════════════════════════════════════════════════════════════
# 规则 f: $dag 的 depends 必须是节点 key（不是 agent label）
# ════════════════════════════════════════════════════════════════════

_DAG_DEPENDS_RE = re.compile(r"\bdepends\s*:\s*(\[[^\]]*\]|\"[^\"]*\"|'[^']*')")
# deps 是 LLM 高频笔误（2026-10-31 真机 Super Mario run 1793454431: 全部节点写
# `deps: ["arch_design"]` 而 $dag 只认 `depends` → 依赖边整段静默失效、ctx 全空）。
# 注意：depends 里不含子串 "deps"（d-e-p-s vs d-e-p-s-e-n-ds），\bdeps\b 不会误匹配。
_DAG_DEPS_TYPO_RE = re.compile(r"\bdeps\s*:\s*(\[[^\]]*\]|\"[^\"]*\"|'[^']*')")
# 模板串整段摘掉（prompt 里可能提到 "depends: ..." 的说明文字；那不算代码）
_TEMPLATE_LITERAL_RE = re.compile(r"`(?:\\[\s\S]|[^`\\])*`")


def _extract_object_body(script: str, open_idx: int) -> Optional[str]:
    """从 '{' 位置做引号感知（含反引号 ${} 嵌套）的配平扫描，返回对象体文本。

    与 `_extract_call_args` 同一套状态机：`${...}` 里的代码段单独计花括号深度，
    返引号后回到模板文本模式。解析失败（未闭合）返回 None —— 调用方 fail-open。
    """
    j = open_idx + 1
    n = len(script)
    depth = 1
    quote: Optional[str] = None
    bt_stack: List[int] = []
    while j < n and depth > 0:
        ch = script[j]
        if quote:
            if ch == "\\":
                j += 2
                continue
            if quote == "`" and ch == "$" and j + 1 < n and script[j + 1] == "{":
                bt_stack.append(1)
                quote = None
                j += 2
                continue
            if ch == quote:
                quote = None
            j += 1
            continue
        if ch in "\"'`":
            quote = ch
            j += 1
            continue
        if ch == "/" and j + 1 < n and script[j + 1] == "/":
            k = script.find("\n", j)
            j = n if k < 0 else k
            continue
        if ch == "/" and j + 1 < n and script[j + 1] == "*":
            k = script.find("*/", j + 2)
            j = n if k < 0 else k + 2
            continue
        if ch == "{":
            if bt_stack:
                bt_stack[-1] += 1
            else:
                depth += 1
        elif ch == "}":
            if bt_stack:
                bt_stack[-1] -= 1
                if bt_stack[-1] <= 0:
                    bt_stack.pop()
                    quote = "`"  # 回到反引号模板文本模式
            else:
                depth -= 1
                if depth == 0:
                    return script[open_idx + 1 : j]
        j += 1
    return None


def _top_level_comma_spans(body: str) -> List[int]:
    """对象体里**顶层**逗号的位置（引号/模板串/注释/括号内的逗号不算）。"""
    spans: List[int] = []
    i, n = 0, len(body)
    depth = 0
    quote: Optional[str] = None
    bt_stack: List[int] = []
    while i < n:
        ch = body[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if quote == "`" and ch == "$" and i + 1 < n and body[i + 1] == "{":
                bt_stack.append(1)
                quote = None
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'`":
            quote = ch
            i += 1
            continue
        if ch == "/" and i + 1 < n and body[i + 1] == "/":
            k = body.find("\n", i)
            i = n if k < 0 else k
            continue
        if ch == "/" and i + 1 < n and body[i + 1] == "*":
            k = body.find("*/", i + 2)
            i = n if k < 0 else k + 2
            continue
        if ch in "([{":
            if bt_stack:
                bt_stack[-1] += 1
            else:
                depth += 1
        elif ch in ")]}":
            if bt_stack:
                bt_stack[-1] -= 1
                if bt_stack[-1] <= 0:
                    bt_stack.pop()
                    quote = "`"
            else:
                depth -= 1
        elif ch == "," and depth == 0 and not bt_stack:
            spans.append(i)
        i += 1
    return spans


def _strip_leading_comments(seg: str) -> str:
    """去掉片段开头的空白与 //、/* */ 注释（DAG 节点之间常有说明注释）。"""
    seg = seg.lstrip()
    while seg.startswith("//") or seg.startswith("/*"):
        if seg.startswith("//"):
            nl = seg.find("\n")
            seg = "" if nl < 0 else seg[nl + 1:].lstrip()
        else:
            endc = seg.find("*/")
            seg = "" if endc < 0 else seg[endc + 2:].lstrip()
    return seg


def _split_dag_props(body: str) -> List[Tuple[str, str]]:
    """把 `$dag({...})` 的对象体拆成 (节点名, 节点值文本)；解析不出的片段跳过。"""
    props: List[Tuple[str, str]] = []
    start = 0
    for sp in _top_level_comma_spans(body) + [len(body)]:
        seg = body[start:sp]
        start = sp + 1
        seg = _strip_leading_comments(seg)
        m = re.match(
            r"""\s*(?:"([^"\n]*)"|'([^'\n]*)'|([A-Za-z_$\w][\w$]*))\s*:\s*""",
            seg,
            re.S,
        )
        if not m:
            continue
        key = m.group(1) or m.group(2) or m.group(3) or ""
        if key:
            props.append((key, seg[m.end():]))
    return props


def _iter_dag_object_bodies(script: str) -> List[str]:
    """扫出脚本里每个 `$dag({ ... })` 的对象体文本 (数组形态 `$dag([...])` 不算)。

    解析失败 (对象体不闭合) 直接停止 —— 交给 node --check / 运行期, 别误判。
    """
    bodies: List[str] = []
    i = 0
    while True:
        j = script.find("$dag", i)
        if j < 0:
            break
        k = j + 4
        while k < len(script) and script[k] in " \t\r\n":
            k += 1
        if k < len(script) and script[k] == "(":
            k += 1
            while k < len(script) and script[k] in " \t\r\n":
                k += 1
            if k < len(script) and script[k] == "{":
                body = _extract_object_body(script, k)
                if body is None:
                    break
                bodies.append(body)
                i = k + 1 + len(body) + 1  # 跳过配对 '}'
                continue
        i = j + 4
    return bodies


# B4 (2026-11-05): 可选字段 communicates_with: ["节点名"/"agent label", ...]
# 只允许、不强制 —— 它不是门禁, 解析结果给 orchestrator 做 targeted 账本切片。
# 模板串里的同名字样不算 (那可能是 prompt 正文在教 LLM 怎么写), 与 depends 检查同口径。
_COMM_FIELD_RE = re.compile(
    r"""\bcommunicates_with\s*:\s*(\[[^\]]*\]|"[^"\n]*"|'[^'\n]*')"""
)


def extract_communicates_with(script: str) -> dict:
    """B4: 解析脚本 `$dag({...})` 节点里声明的 `communicates_with`。

    Returns:
        {节点 key: [目标 label, ...]} (只含**显式声明且非空**的节点; 未声明 → {})。

    约束: 字段完全可选 —— 脚本不写返回 {}, 不是违规, 不影响产物文件名 label 门禁。
    自指目标 (节点声明自己) 被剔除; 重复目标保序去重。
    """
    out: dict = {}
    if not isinstance(script, str) or not script:
        return out
    for body in _iter_dag_object_bodies(script):
        for node, value in _split_dag_props(body):
            code = _TEMPLATE_LITERAL_RE.sub("``", value)
            m = _COMM_FIELD_RE.search(code)
            if not m:
                continue
            raw = m.group(1).strip()
            if raw.startswith("["):
                labels = re.findall(r"""["'`]([^"'`]+)["'`]""", raw)
            else:
                single = re.match(r"""["']([^"']+)["']""", raw)
                labels = [single.group(1)] if single else []
            picked: List[str] = []
            for lb in labels:
                lb = str(lb).strip()
                if lb and lb != node and lb not in picked:
                    picked.append(lb)
            if picked:
                out[node] = picked
    return out


def _dag_dep_label_confusion(script: str) -> List[str]:
    """规则 f: `$dag` 的 depends 写成 agent label（而不是节点 key）→ 违规。

    2026-10-31 真机 `/orchestrate 在桌面写一个超级马里奥游戏`（run 1793450788）:
    LLM 照 ⑩ 模板生成 DAG，却把 agent 的 label 改成英文（arch_design / game_engine …），
    而节点 key 仍是中文（架构设计 / 游戏引擎 …），`depends` 与 `ctx[...]` 全引用 label：
    Node 里 `$dag` 建图阶段抛 `unknown dependency "arch_design"`，**0 个 agent 跑起来**，
    整条编排 0.17s 归零、只剩一句"编排完成但无结果"。
    生成期静态打回比等 Node 炸掉便宜得多（还能把违规原因喂给 LLM 重写）。

    只报**高置信混淆**：dep 不在节点 key 里、但确实是本脚本某个 `label: "..."` 的字面量。
    其它未知 dep（引用外部/动态节点）不报 —— 交给 `$dag` 运行期的明确报错，宁缺勿误杀。
    """
    bodies = _iter_dag_object_bodies(script)
    if not bodies:
        return []

    labels = {lab for lab in _labels_in_args(script) if lab.strip()}
    if not labels:
        return []

    violations: List[str] = []
    seen = set()
    for body in bodies:
        props = _split_dag_props(body)
        keys = [k for k, _ in props]
        if not keys:
            continue
        for node, value in props:
            # 只查节点值里的 depends/deps（模板串摘掉，避免 prompt 正文误命中）
            code = _TEMPLATE_LITERAL_RE.sub("``", value)
            m = _DAG_DEPENDS_RE.search(code)
            if m:
                deps = re.findall(r"""["'`]([^"'`]+)["'`]""", m.group(1))
                for dep in deps:
                    if dep in keys or dep not in labels:
                        continue
                    sig = (node, dep)
                    if sig in seen:
                        continue
                    seen.add(sig)
                    violations.append(
                        f'$dag 节点 "{node}" 的 depends 写成了 "{dep}" —— 这是 agent 的 label，'
                        f"不是 DAG 节点名。depends 与 ctx[...] 必须写同一 $dag({{...}}) 里的"
                        f"节点 key（本 DAG 现有节点: {', '.join(keys[:8])}）。"
                        f"例如节点 `{keys[0]}:` → depends: [\"{keys[0]}\"]、"
                        f'${{ctx["{keys[0]}"]}}。'
                    )
                    if len(violations) >= 3:
                        return violations
            else:
                # 没有合法的 depends —— 查是否误写成 deps（$dag 只认 depends，
                # deps 会被静默忽略 → 依赖边失效、ctx 拿不到上游结果）。
                typo = _DAG_DEPS_TYPO_RE.search(code)
                if typo:
                    sig = (node, "deps-typo")
                    if sig in seen:
                        continue
                    seen.add(sig)
                    violations.append(
                        f'$dag 节点 "{node}" 用了 `deps:` —— $dag 只认 `depends:`（多个字母 s），'
                        f"`deps` 被静默忽略，该节点拿不到任何上游结果（ctx 全空）。"
                        f"请把 `deps` 全部改成 `depends`。"
                    )
                    if len(violations) >= 3:
                        return violations
    return violations



def _write_span_urls(args: str) -> List[Tuple[int, int]]:
    """URL span 工具（复用 _URL_RE），供多处跳过判定"""
    return [m.span() for m in _URL_RE.finditer(args)]


def _asset_refs(args: str) -> List[str]:
    """提取 args 里"引用本地资源"的目标 basename（归一后）。

    只查静态可判定的本地相对引用 — URL（http/data/blob/javascript/mailto）、
    绝对路径（/ 开头）、${} 动态名、带 query/hash 的引用一律跳过
    （宁缺勿误杀，与 _artifact_paths 同一哲学）。
    """
    out: List[str] = []
    for m in _ASSET_REF_RE.finditer(args):
        ref = m.group(1)
        if not _ASSET_EXT_RE.search(ref):
            continue
        low = ref.lower()
        if low.startswith(("http://", "https://", "data:", "blob:", "javascript:", "mailto:")):
            continue
        if "${" in ref or ref.startswith("/"):
            continue
        base = ref.rsplit("/", 1)[-1].split("?")[0].split("#")[0]
        if base:
            out.append(base)
    return out


def _written_basenames(script: str, calls: List[Tuple[int, str]]) -> set:
    """全脚本 agent() 调用参数里"写出的文件" basename 集合（排除引用 span 内的 token）。

    引用 span（src=/href=/require()/import() 的值）不算"写出"——
    HTML 模板里 `src="engine.js"` 出现不等于有人会写出 engine.js。
    """
    ref_spans: List[Tuple[int, int]] = []
    for _, args in calls:
        for m in _ASSET_REF_RE.finditer(args):
            ref_spans.append(m.span(1))
    out: set = set()
    for _, args in calls:
        url_spans = _write_span_urls(args)
        for m in _PATH_TOKEN_RE.finditer(args):
            token = m.group(0)
            start, end = m.span()
            if not re.search(_WRITTEN_EXTS_RE, token, re.I):
                continue
            if any(s <= start < e for s, e in url_spans):
                continue
            if any(s <= start < e for s, e in ref_spans):
                continue
            ctx = args[max(0, start - 40): start]
            if re.search(r"\$\{[^{}]*\}[_\-]*$", ctx):
                continue  # ${Date.now()}_xxx 类动态名, 静态判不了
            out.add(token.rsplit("/", 1)[-1].casefold())
    return out


def _asset_exists_locally(basename: str, roots: List[str]) -> bool:
    """basename 是否在某个根目录的直接层已存在（cwd / ~ / ~/Desktop / 写出目录）"""
    for r in roots:
        try:
            if os.path.isfile(os.path.join(r, basename)):
                return True
        except OSError:
            continue
    return False


# 2026-10-28: 产物 .js/.mjs + 以下任一"浏览器直接打开/HTML 交付"语境 → 违规
# （贪吃蛇事故：整合节点把完整 HTML 写成 .js 后缀，双击打不开）。
# 纯 JS 模块（engine.js，prompt 不提浏览器/HTML/双击）不命中，不误杀。
_JS_BROWSABLE_CTX_RE = re.compile(
    r"浏览器直接打开|浏览器直接|双击即可|双击.{0,6}运行|双击.{0,6}打开"
    r"|可直接在浏览器|在浏览器.{0,4}运行|在浏览器.{0,4}打开|自包含.{0,12}(html|HTML)"
    r"|内联.{0,8}(html|HTML)|html\s+文件",
    re.I,
)


def _js_browsable_mismatch(paths: List[str], args: str) -> Optional[str]:
    """规则 d：.js/.mjs 产物路径 + prompt 语境要求浏览器直接打开 → 违规文本；否则 None。

    paths: 本次调用提取到的产物路径（已含 .js/.mjs，因 _ARTIFACT_EXTS_RE 已扩展）。
    只对 .js/.mjs 结尾的产物做语境判定；HTML 产物不受影响。
    """
    js_paths = [p for p in paths if re.search(r"\.(?:js|mjs)$", p, re.I)]
    if not js_paths:
        return None
    # 2026-10-28 真机 ⑩ 误杀（run pat10_run2）：整合节点的 prompt 点名输入模块
    # `src/engine.js, src/blocks.js, src/renderer.js` + "整合成可双击打开的
    # index.html"，整条调用被判"后缀与内容类型不一致" → 多 agent 脚本被拒 →
    # 静默降级单 agent。同一次调用已产出 .html 时，.js 只可能是输入/伴生模块，
    # 不是交付物 → 规则 d 不适用。
    if any(re.search(r"\.(?:html|htm)$", p, re.I) for p in paths):
        return None
    # 语境必须贴着 .js 路径本身（±80 字符），不能是 prompt 里对别的文件的描述
    # （"最后整合成可双击打开的 index.html" 距离 src/*.js 很远，不该命中）。
    hit_paths = []
    for _p in js_paths:
        for _m in re.finditer(re.escape(_p), args):
            _win = args[max(0, _m.start() - 80): _m.end() + 80]
            if _JS_BROWSABLE_CTX_RE.search(_win):
                hit_paths.append(_p)
                break
    if not hit_paths:
        return None
    return (
        f"agent() 产物 {', '.join(hit_paths)} 是 .js/.mjs 后缀，但 prompt 语境要求"
        "「浏览器直接打开 / 双击运行 / HTML 交付」—— 后缀与内容类型不一致，"
        "浏览器双击 .js 会按纯文本渲染。请改用 .html 扩展名（如 game.html）。"
    )


def _line_of(script: str, pos: int) -> int:
    """字符偏移 → 1-based 行号（给打回反馈定位用，让 LLM 知道改哪一处）。"""
    return script.count("\n", 0, max(pos, 0)) + 1


# 未替换占位符：LLM 不确定该写什么时常塞 xxx / TODO 之类指望后面补，结果直接交卷。
# 词边界 + 忽略大小写；中文占位词一并收。
_PLACEHOLDER_RE = re.compile(
    r"(?<![\w])("
    r"x{2,}|todo|tbd|placeholder|fixme|待填|占位|待补|your[_-]?(?:name|file|path|value)"
    r")(?![\w])",
    re.I,
)


def _mask_dynamic_and_comments(script: str) -> str:
    """把字符串外的 `${...}` 插值与 `//` 行注释放成空格（保留长度/换行），避免占位符扫描误杀。

    - `${Date.now()}_xxx`、`${ctx["x"]}` 是运行期动态名，含 xxx 也合法；
    - `// TODO: 以后优化` 是注释，不是交付内容。
    - 字符串字面量内的 `https://…`、`"xxx.md"` 等保持原样（文件名/路径正是要查的对象）；
      `//` 只在字符串外才算注释起点。
    三者都不该触发占位符门禁误杀。
    """
    out = list(script)
    n = len(script)
    i = 0
    quote = ""  # 当前所在的字符串定界符（' " `），空表示在代码区
    while i < n:
        ch = script[i]
        # 字符串区：只处理转义、闭合与 ${...} 插值（仅反引号模板串内）
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
                i += 1
                continue
            if quote == "`" and ch == "$" and i + 1 < n and script[i + 1] == "{":
                depth = 0
                j = i + 1
                while j < n:
                    c = script[j]
                    if c == "{":
                        depth += 1
                        out[j] = " "
                    elif c == "}":
                        depth -= 1
                        out[j] = " "
                        if depth == 0:
                            j += 1
                            break
                    else:
                        out[j] = "\n" if c == "\n" else " "
                    j += 1
                out[i] = " "
                i = j
                continue
            # 字符串内容原样保留（含 //、xxx 等，正是要扫的目标）
            i += 1
            continue
        # 代码区
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "/" and i + 1 < n and script[i + 1] == "/":
            j = i
            while j < n and script[j] != "\n":
                out[j] = " "
                j += 1
            i = j
            continue
        i += 1
    return "".join(out)


def lint_workflow_script(script: str) -> List[str]:
    """静态校验 LLM 生成的 workflow 脚本。返回违规描述列表（空 = 通过）。

    规则（唯一的硬门禁）：
      a) 某 agent() 调用出现产物路径（.html/.htm/.md/.js/.mjs）但没有 label 字面量 → 违规
      b) 产物路径文件名（归一后）不包含本脚本任何一个 agent 的 label → 违规
      c) 产物引用的本地资源（src=/href=/require()/import() 的 .js/.css/图片等）
         必须由本脚本某个 agent 写出、或宿主上已存在 → 否则违规
         （2026-10-17 国际象棋事故: chess_final_game.html 引用 chess_engine_core.js /
          chess_pieces_logic.js，但这两个 agent 被旧版循环检测杀死没写出 →
          产物打不开。"名字含 label" 档不住"引用了没人写出的模块"）
      d) 产物路径是 .js/.mjs 且 prompt 语境要求浏览器直接打开/HTML/双击运行
         → 违规"后缀与内容类型不一致"（2026-10-28 贪吃蛇事故 run 1793149936：
         整合节点把完整 HTML 写成 integrated_game_snake_game.js，双击打不开）
         纯 JS 模块（engine.js，语境不提浏览器/HTML）不误杀。
       e) 脚本代码调用了桥接层不存在的 I/O 全局（write/read/fs.*/require…）
          → 违规"幻觉 API"（2026-10-28 run 1793180894 ⑦：`await write(path, x)`
          → Node `ReferenceError: write is not defined`，整条 workflow 崩掉，
          已跑完的 agent 结果全丢）。字符串/模板串里的同名文本不算（那是 prompt）。
    无 agent() 调用的脚本（纯 phase/log）直接通过。
    """
    if not script or "agent(" not in script:
        return []
    calls = _find_agent_calls(script)
    if not calls:
        return []
    all_norm_labels = [
        normalize_label(lab)
        for _, args in calls
        for lab in _labels_in_args(args)
        if lab.strip()
    ]
    violations: List[str] = []
    # ── 规则 b 预计算: index.html 产出者数量 ──
    # index.html / index.htm 是 Web 交付的标准入口名（⑤/③/⑩ 都会写它），
    # 唯一产出者时豁免 label 校验；两个节点都写（并行互相覆盖）仍拒收。
    # 按"调用"去重计数：同一节点 prompt 里 index.html 出现两次（"整合成
    # index.html，写到 /tmp/pat10/index.html"）仍是一个产出者 —— 2026-10-28 真机 ⑩
    # 就是这么被数成 2 个 → 豁免失效 → 整条多 agent 脚本拒收降级单 agent。
    _index_producers = len({
        _i
        for _i, (_, _a) in enumerate(calls)
        if any(
            _p.rsplit("/", 1)[-1].lower() in ("index.html", "index.htm")
            for _p, _ in _artifact_paths(_a)
        )
    })
    # ── 规则 c 预计算: 引用资源必须有产出者 ──
    _written = _written_basenames(script, calls)
    _roots = [os.getcwd(), os.path.expanduser("~"), os.path.expanduser("~/Desktop")]
    for _, args in calls:
        for m in _PATH_TOKEN_RE.finditer(args):
            token = m.group(0)
            if re.search(_WRITTEN_EXTS_RE, token, re.I):
                _exp_dir = os.path.dirname(os.path.expanduser(token))
                if _exp_dir and _exp_dir not in _roots:
                    _roots.append(_exp_dir)
    for idx, (pos, args) in enumerate(calls, 1):
        _ln = _line_of(script, pos)  # 调用所在行号（打回时告诉 LLM 改哪一处）
        own = _labels_in_args(args)
        paths = [t for t, _ in _artifact_paths(args)]
        if not paths:
            continue
        if not own:
            violations.append(
                f"第 {_ln} 行 agent() 调用 #{idx} 有产物路径 ({', '.join(paths[:3])}) "
                f"但没有 label — label 必须为字符串字面量"
            )
            continue
        if not all_norm_labels:
            continue
        for p in paths:
            base = p.rsplit("/", 1)[-1]
            # 2026-10-28: 代码交付物（.js/.mjs）豁免规则 b 的 label 校验 ——
            # 游戏任务（重定向到 ③ DAG）里模块名（collision.js / renderer.js）是 LLM 自由命名空间，
            # 不含 label 前缀是合法写法；对 .js 过严会把 DAG 拒收降级单 agent
            # （run 1793155838 回归现场：collision.js/renderer.js 被判"未含 label"）。
            # .js 的事故面（HTML 内容写成 .js）交给规则 d 的后缀/内容一致性兜底。
            # .html 保留 label 红线（2026-09-20 互写桌面 .html 报告事故面）+
            # 规则 c 的跨引用一致性（下游引用的上游 .html 必须有产出者）。
            # 例外: index.html/index.htm 是标准 Web 入口名，唯一产出者豁免
            # （run 1793163541 ③ 计算器: 整合节点写 index.html 被拒收 → 降级单 agent）。
            if re.search(r"\.(?:js|mjs)$", p, re.I):
                continue
            if _index_producers == 1 and base.lower() in ("index.html", "index.htm"):
                continue
            if not any(nl and nl in normalize_label(base) for nl in all_norm_labels):
                # 2026-11-03: 给出具体改名示例（label 拼进去），LLM 才改得动。
                _fname = p.rsplit("/", 1)[-1]
                _ext = _fname.rsplit(".", 1)[-1] if "." in _fname else ""
                _suggested = f"{own[0]}_{_fname}" if not _ext else f"{own[0]}_{_fname.rsplit('.', 1)[0]}.{_ext}"
                violations.append(
                    f"第 {_ln} 行 agent() 调用 #{idx} (label='{own[0]}') 的产物文件名未包含任何 agent 的 label: {p} — "
                    f"请改名为 `{_suggested}`（即 `{own[0]}` 作为前缀拼到文件名前面）"
                )
        # ── 规则 d: .js 产物 + 浏览器语境 → 后缀/内容不一致 ──
        mismatch = _js_browsable_mismatch(paths, args)
        if mismatch:
            violations.append(f"第 {_ln} 行 agent() 调用 #{idx}: {mismatch}")
        # ── 规则 c: 引用的本地资源必须有人写出来 ──
        for ref_base in _asset_refs(args):
            if ref_base.casefold() in _written:
                continue
            if _asset_exists_locally(ref_base, _roots):
                continue
            violations.append(
                f"第 {_ln} 行 agent() 调用 #{idx} 的产物引用了本地文件 {ref_base}，"
                f"但本脚本没有任何 agent 写出它、宿主上也不存在 — "
                f"修复二选一：① 让某个 agent 先写出 {ref_base}（文件名带该 agent 的 label，"
                f"如 engineer_{ref_base}），并保证它在该调用之前执行；"
                f"② 把该资源改成 CDN 链接 (https://…) 或把内容直接内联进 HTML。"
            )
    # ── 规则 e: 幻觉 API（脚本里根本不存在 write/read/fs 这类 I/O 全局） ──
    # 2026-10-28 真机 run 1793180894（⑦ 产出→验证）: LLM 在脚本里写
    #   `await write("/tmp/pat7/sec_final_login_plan.md", revised)`
    # 桥接层只注入 phase/log/agent/batchAgents/parallel/$dag/pipeline/workflow/args/budget,
    # 没有 write → Node 运行到第 40 行 `ReferenceError: write is not defined`
    # → 整个 workflow 崩掉，前面已跑完的 agent 结果全丢（839s / 2 agent 白烧）。
    # 落盘只能交给 agent()（agent 内部才有 write_file 工具），所以这类调用是纯幻觉，
    # 必须在生成期打回，而不是等 Node 跑到一半才炸。
    halluc = _hallucinated_io_calls(script)
    if halluc:
        violations.append(
            "脚本调用了不存在的全局函数: "
            + ", ".join(halluc[:4])
            + " —— workflow 脚本里没有 write/read/fs 这类文件 I/O 全局，"
            "桥接层只提供 phase/log/agent/batchAgents/parallel/$dag/pipeline/workflow/args/budget。"
            "所有文件落盘必须写进某个 agent() 的 prompt 里（由 agent 自己调 write_file），"
            "脚本本身只负责编排。"
        )
    # ── 规则 f: $dag 的 depends 误用 agent label（不是节点 key） ──
    violations.extend(_dag_dep_label_confusion(script))
    # ── 规则 g: 未替换占位符（2026-11-21 国际象棋事故: agent() #5 引用 xxx.js） ──
    # LLM 不确定该写什么时塞 xxx/TODO 指望后面补, 结果直接交卷 → 产物/引用是无效占位。
    # 屏蔽 ${...} 动态名与 // 注释后再查, 避免误杀合法动态路径与注释。
    _masked = _mask_dynamic_and_comments(script)
    _placeholders = []
    for m in _PLACEHOLDER_RE.finditer(_masked):
        tok = m.group(0)
        if tok not in _placeholders:
            _placeholders.append(tok)
    if _placeholders:
        _ln0 = _line_of(_masked, _PLACEHOLDER_RE.search(_masked).start())
        violations.append(
            f"第 {_ln0} 行起脚本残留未替换的占位符 {', '.join(_placeholders[:5])} — "
            f"必须换成具体的文件名/路径/内容后再交付（占位符会把无效引用带进产物）。"
        )
    return violations


# 幻觉 I/O 全局（桥接层没注入、Node 里也不存在）—— 见规则 e。
# write_file/read_file 是 agent 侧的工具名，被当成 JS 函数调用同样是幻觉。
_HALLUCINATED_IO_RE = re.compile(
    r"(?<![\w.$])(?:await\s+)?"
    r"(write|read|write_file|read_file|writeFile|readFile|appendFile|mkdir|existsSync|readdir|require)"
    r"\s*\("
)


def _strip_string_literals(script: str) -> str:
    """把字符串/模板串内容抹成空格（保留换行与位置），用于"只查代码不查 prompt 文本"。

    必要：agent 的 prompt 里出现 "用 write_file 工具写文件" 是正常的，
    真正的违规是脚本**代码**里调用了 write(...)。模板串里的 ${} 不做递归解析
    （对"找幻觉调用"这个用途足够，且宁缺勿误杀）。
    """
    out = []
    i = 0
    n = len(script)
    quote = ""
    while i < n:
        ch = script[i]
        if quote:
            if ch == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            if ch == quote:
                quote = ""
                out.append(ch)
            else:
                out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _hallucinated_io_calls(script: str) -> List[str]:
    """返回脚本代码里对不存在全局的调用名（去重、保序）。"""
    code = _strip_string_literals(script)
    found: List[str] = []
    for m in _HALLUCINATED_IO_RE.finditer(code):
        name = m.group(1)
        if name not in found:
            found.append(name)
    # fs.xxx：只有脚本自己 import 了 fs 才算合法（ESM 可以真 import node:fs）
    if re.search(r"(?<![\w.$])fs\s*\.", code) and not re.search(
        r"import[^;\n]*\b(?:node:)?fs\b", script
    ):
        found.append("fs.*")
    return found


def violations_to_feedback(violations: List[str]) -> str:
    """把违规列表拼成 LLM 打回重生成的反馈文本"""
    lines = "\n".join(f"- {v}" for v in violations[:10])
    return (
        "\n【产物命名 / $dag 节点名红线未达标，脚本被拒（必须修复后重新生成）】\n"
        "请逐条按下面标注的行号定位到上一版脚本的对应 agent() 调用，"
        "照每条给出的具体改法修复，其余结构保持不变：\n"
        + lines
        + "\n请重新输出完整 workflow 脚本：结构仍由你自由决定，"
        "但每个 agent() 必须带 label，产物文件路径（.html/.md/.js/.mjs）文件名必须包含对应 label，"
        "且产物里引用的本地资源文件（src=/href=/require 引的 .js/.css/图片等）"
        "必须由本脚本某个 agent 写出、或宿主上已存在——"
        "引用没人写的模块会产出打不开的文件，同样被拒。"
        "\n⚠️ 占位符红线：脚本里绝不能残留 xxx / TODO / TBD / placeholder / 待填 这类未替换的占位符，"
        "所有文件名、路径、内容都必须是具体到可直接交付的真实值。"
        "\n⚠️ $dag 红线：depends / ctx[...] 只能写同一 $dag({...}) 里的**节点名（key）**，"
        "不能写 agent 的 label（label 只是调试展示名）。"
        "\n⚠️ 额外红线（2026-10-28 贪吃蛇事故）：如果产物是「浏览器直接打开 / 双击运行 / HTML 交付」，"
        "扩展名必须是 .html，绝不能写 .js/.mjs——浏览器双击 .js 会按纯文本渲染，游戏/页面打不开。"
    )
