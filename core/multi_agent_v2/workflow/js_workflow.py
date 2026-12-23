"""
Claude Code 风格的 JavaScript Workflow 引擎

特点：
  - 真正的 Node.js 运行时
  - 完整的 agent(), parallel(), pipeline(), phase(), log(), budget
  - 双向 IPC 通信
  - 真实的 schema 验证
  - 完全的官方兼容
  - Resume 缓存（同会话内自动缓存 agent 调用）
  - workflow() 嵌套子 Workflow
  - 多模型路由 + Budget 按模型追踪
"""

import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path  # 2026-11-05: `_workflow_runs_dir() -> "Path"` 的注解要能解析
from typing import Any, Dict, List, Optional

from core.multi_agent_v2.orchestration import exec_context as _exec_ctx
from core.multi_agent_v2.orchestration.orchestrator import (
    agent as py_agent,
)
from core.multi_agent_v2.orchestration.orchestrator import (
    min_agent_timeout as _min_agent_timeout,
)
from core.multi_agent_v2.workflow.models import Meta, PhaseRecord, WorkflowResult

logger = logging.getLogger(__name__)


# <thinking> 剥离单一来源 (agents/text_utils.py): JS 阶段注入 + 主会话 final_answer 共用
from core.multi_agent_v2.agents.text_utils import (
    strip_thinking_blocks as _strip_thinking_blocks,
)

# 编排总超时的默认下限；`_effective_timeout` 用它区分"调用方显式设了值"和"默认值"。
_DEFAULT_WORKFLOW_TIMEOUT = 1200


def _upstream_sanitize_enabled() -> bool:
    """上游摘要净化开关（`XIAOLEI_WF_UPSTREAM_SANITIZE`，默认开，0/off 回滚旧行为）。

    见 `js_upstream.js` 头部长注释：$dag 把上游答复原文塞进下游 ctx，而答复常以
    「任务已完成，无需进一步操作 ✅」开头 → 下游模型当成自己的任务已完成。
    """
    raw = (os.environ.get("XIAOLEI_WF_UPSTREAM_SANITIZE") or "1").strip().lower()
    return raw not in ("0", "off", "false", "no", "disabled")


def _upstream_sanitize_js() -> str:
    """返回要注入桥的上游摘要净化片段（关闭时返回恒等函数）。

    读文件失败也返回恒等函数 —— 净化只是锦上添花，绝不能让整条桥生成失败。
    """
    identity = "globalThis._upstreamSummary = function (v) { return v; };"
    if not _upstream_sanitize_enabled():
        return identity
    try:
        _p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "js_upstream.js")
        with open(_p, "r", encoding="utf-8") as _f:
            _src = _f.read()
        return _src if _src.strip() else identity
    except Exception:
        logger.warning("上游摘要净化片段读取失败，降级为恒等函数", exc_info=True)
        return identity


def _timeout_ms_detect_enabled() -> bool:
    """timeout 毫秒自动识别开关（默认开，XIAOLEI_WF_TIMEOUT_MS=0 关闭回滚）。"""
    try:
        return os.environ.get("XIAOLEI_WF_TIMEOUT_MS", "1") != "0"
    except Exception:
        return True


def _normalize_agent_timeout(raw, default: float) -> float:
    """脚本里的 agent timeout 归一成**秒**（毫秒写法自动识别 + 下限钳制）。

    2026-11-02 现场（run 1793622187）：LLM 按毫秒思维写 `timeout: 120000` /
    `10000`，引擎按秒读且只有下限钳制 → 120000s ≈ 33 小时形同虚设。

    毫秒识别启发式：值 >= 10000 且能被 1000 整除 → 判为毫秒，除以 1000。
    （3600s 的合法 1 小时写法 3600 % 1000 != 0 不受影响；`XIAOLEI_WF_TIMEOUT_MS=0`
    关闭识别直接按秒。）毫秒/秒判不出来时按秒（既有语义，下限钳制兜底）。
    """
    try:
        _v = float(raw)
    except (TypeError, ValueError):
        _v = float(default)
    if _timeout_ms_detect_enabled() and _v >= 10000 and _v % 1000 == 0:
        logger.warning(
            "脚本 timeout=%s 按毫秒解读（LLM 习惯按 ms 写）→ 换算成 %.0fs",
            raw, _v / 1000,
        )
        _v = _v / 1000.0
    _min_to = _min_agent_timeout()
    if _v < _min_to:
        logger.warning(
            "脚本 timeout 低于下限 %.0fs (单次 LLM 调用实测 60-150s, 过小必死)"
            " → 已钳制 (原始值 raw=%s)", _min_to, raw,
        )
        _v = _min_to
    return _v


def _apply_agent_timeout(opts: Dict, default: float) -> None:
    """把 opts["timeout"] 归一成秒（缺省填 default）—— agent 消息处理的单一入口。"""
    opts.setdefault("timeout", default)
    opts["timeout"] = _normalize_agent_timeout(opts.get("timeout"), default)


def _dag_upstream_prompt_block(dag_upstream: Any) -> Optional[str]:
    """从 $dag 上游依赖产物构建 prompt 前置文本。

    入参为 JS 侧 agent() 透传的 _workflowContext.dagUpstream（dict:
    dep_name -> 上游摘要字符串 | {text, files}）。无数据或全空 → 返回 None，不改 prompt。
    纯文本条目截断至 600 字；结构化条目（有 files）列路径清单并附 ≤100 字摘要。
    块头提示下游「以文件为准，read_file 读取全量」。
    """
    if not dag_upstream or not isinstance(dag_upstream, dict):
        return None
    lines = ["【$dag 上游依赖产物（上游节点已交付，可直接引用）】"]
    for _dep_name, _entry in dag_upstream.items():
        if isinstance(_entry, dict):
            # 结构化条目：P0-1 文件制（2026-11-21）
            _files = _entry.get("files")
            _txt = _entry.get("text") or ""
            if _files:
                lines.append(
                    f"• {_dep_name}（写入了 {len(_files)} 个文件，请 read_file 读全量，"
                    "本摘要仅供参考）:"
                )
                for _f in (_files if isinstance(_files, list) else [_files]):
                    lines.append(f"  – {str(_f).strip()}")
                if _txt:
                    lines[-1] += f"\n  摘要: {_txt[:100]}"
            elif _txt:
                lines.append(f"• {_dep_name}: {_txt[:600]}")
            else:
                continue
        else:
            # 向后兼容：纯字符串旧条目，放宽到 600 字
            _txt = str(_entry or "").strip()
            if _txt:
                lines.append(f"• {_dep_name}: {_txt[:600]}")
            else:
                continue
    if len(lines) <= 1:
        return None
    return "\n".join(lines)

# ═══════════════════════════════════════════════════════════════════════
# B3 (2026-11-05): 静态 DAG 提取 + 花名册注册
#
# JS 脚本里 $dag({arch: {task, depends:["design"]}, ...}) 或
# $dag([{id:'arch', depends:[], task: archTask}, ...]) 建图是 Node 侧运行时
# 行为, Python 看不到。但「有哪些节点 + 依赖边」是**静态**可提的 — 正则把
# $dag( 调用里的节点 label/role/depends 抓出来, 给 B3 花名册当数据源。
# 提取失败 (脚本没有 $dag / 格式 LLM 自由发挥) → 返回 None, 花名册 no-op。
# 绝不阻断执行 — 花名册是锦上添花, 不是门禁。
#
# 支持两种 $dag 形态 (LLM 自由发挥, 两种都见过):
#   ① 对象形态:  $dag({ arch: { task, depends: [...] }, ... })
#   ② 数组形态:  $dag([{ id:'arch', depends: [], task: fn }, ...])
#      (dag_demo_arch_dev_test.mjs 用的就是这种: const nodes = [{id, depends, task}];
#       $dag(nodes); — 此时 $dag 的参数是变量名, 不是字面量, 正则抓不到。
#       本实现只提字面量 $dag( 调用, 变量引用形态退化为 None → 花名册 no-op,
#       不阻断执行, 安全。)
# ═══════════════════════════════════════════════════════════════════════

# 对象形态: $dag({ ... }) — 最外层参数是 { 起始
_DAG_OBJ_CALL_RE = re.compile(r"\$dag\(\s*\{", re.MULTILINE)
# 数组形态: $dag([ ... ]) — 最外层参数是 [ 起始
_DAG_ARR_CALL_RE = re.compile(r"\$dag\(\s*\[", re.MULTILINE)
# 对象条目: `key:` / `"key":` / `'key':` (顶层切分用, 走括号深度判定)
# 注意: 裸 key 用 \w (Unicode) 而不是 [A-Za-z_$] 起步 — LLM 写中文节点名时
# 用的是**裸中文标识符** (`架构设计: {...}`), 合法 JS 但 ASCII-only 首字符类匹配不上,
# 会让 _split_top_level_entries 在第一个条目就 break (宁缺勿错) → 0 节点 →
# 状态机空 DAG 转场, 监控页"暂无 DAG 数据" (2026-11-20 超级玛丽现场)。
_KEY_ENTRY_RE = re.compile(r"""\s*(?:["']([^"']+)["']|(\w[\w$]*))\s*:""")
# 节点体里出现的 label: "..." (agent({label}) 或节点 spec 的 label)
_ANY_LABEL_RE = re.compile(
    r"""\blabel\s*:\s*(?:"([^"]*)"|'([^']*)'|`([^`]*)`)"""
)


def _find_matching(text: str, start: int, open_ch: str, close_ch: str) -> int:
    """返回与 text[start] 处 open_ch 配对的 close_ch 下标; 找不到 → -1。

    **字符串感知**: 单/双引号与反引号里的括号不算 (LLM 常在 prompt 模板串里
    写 `{` `}` `[]`, 纯计数的配平扫描会被带偏, 截断/多吞节点)。
    """
    if start >= len(text) or text[start] != open_ch:
        return -1
    depth = 0
    quote = ""
    i = start
    n = len(text)
    while i < n:
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = ""
        elif c in "\"'`":
            quote = c
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_top_level_entries(body: str) -> List[tuple]:
    """把对象体切成顶层 `key: value` 条目 [(key, value_text), ...]。

    为什么不用行首 `ident:` 正则: LLM 生成的 $dag 几乎都是多行缩进写法
        $dag({
          design: {
            task: () => agent("…", { label: "design" }),
            depends: [],
          },
        })
    行首正则会把嵌套的 `task:` / `depends:` / `role:` 全当成节点 —— 编出假节点
    "task"/"depends", 真正的依赖边反而一条都抽不到 (花名册于是静默空转)。
    本函数按 **括号深度** 切上层条目, 并且识别字符串/转义, 不误伤模板串里的括号。
    """
    entries: List[tuple] = []
    i = 0
    n = len(body)
    while i < n:
        while i < n and body[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        m = _KEY_ENTRY_RE.match(body, i)
        if not m:
            break  # 不是 `key:` 形态 — 结构不认识, 停止解析 (宁缺勿错)
        key = m.group(1) if m.group(1) is not None else m.group(2)
        j = m.end()
        seg_start = j
        depth = 0
        quote = ""
        while j < n:
            c = body[j]
            if quote:
                if c == "\\":
                    j += 2
                    continue
                if c == quote:
                    quote = ""
            elif c in "\"'`":
                quote = c
            elif c in "{[(":
                depth += 1
            elif c in "}])":
                depth -= 1
                if depth < 0:
                    break
            elif c == "," and depth == 0:
                break
            j += 1
        entries.append((key, body[seg_start:j].strip()))
        i = j + 1
    return entries


def _as_str(text: str) -> str:
    """`"x"` / `'x'` / `` `x` `` → x; 非字面量 → ''。"""
    s = (text or "").strip()
    if len(s) >= 2 and s[0] in "\"'`" and s[-1] == s[0]:
        return s[1:-1].strip()
    return ""


def _as_str_list(text: str) -> List[str]:
    """`["a","b"]` / `"a"` → ["a","b"] / ["a"]; 非字面量 → []。"""
    s = (text or "").strip()
    if s.startswith("["):
        end = _find_matching(s, 0, "[", "]")
        inner = s[1:end] if end > 0 else s[1:]
        out: List[str] = []
        for tok in inner.split(","):
            tok = _as_str(tok)
            if tok:
                out.append(tok)
        return out
    single = _as_str(s)
    return [single] if single else []


def _node_meta(value: str) -> Dict[str, Any]:
    """节点定义片段 → {role, depends, aliases, communicates_with}。

    对象形态按顶层条目精确取值; 函数形态 / 结构不认识时退回正则 (best-effort,
    宁可少提也不编假节点)。
    """
    v = (value or "").strip()
    role = ""
    deps: List[str] = []
    comm: List[str] = []
    if v.startswith("{"):
        end = _find_matching(v, 0, "{", "}")
        inner = v[1:end] if end > 0 else v[1:]
        for k, val in _split_top_level_entries(inner):
            kl = k.lower()
            if kl == "role":
                role = _as_str(val)
            elif kl in ("depends", "deps"):
                deps = _as_str_list(val)
            elif kl in ("communicates_with", "communicateswith", "communicate_with"):
                comm = _as_str_list(val)
    else:
        # 函数形态: 依赖/角色只能正则兜底 (依赖边通常写在外层 spec, 不在这里)
        role_m = re.search(r"[\"']?role[\"']?\s*:\s*[\"']([^\"']+)[\"']", v)
        role = role_m.group(1) if role_m else ""
        dep_m = re.search(
            r"(?:depends|deps)\s*:\s*(\[[^\]]*\]|[\"'][^\"']+[\"'])", v
        )
        if dep_m:
            deps = _as_str_list(dep_m.group(1))
        comm_m = re.search(
            r"communicates_with\s*:\s*(\[[^\]]*\]|[\"'][^\"']+[\"'])", v
        )
        if comm_m:
            comm = _as_str_list(comm_m.group(1))
    # aliases: 节点体内出现的 label 字面量 (agent 的展示名, 与节点 key 常不同)
    aliases: List[str] = []
    for lm in _ANY_LABEL_RE.finditer(v):
        alias = next((g for g in lm.groups() if g is not None), "").strip()
        if alias and alias not in aliases:
            aliases.append(alias)
    # role 兜底: LLM 常把 role 写在 agent opts 里 (节点体顶层只有 task/depends),
    # 顶层没取到就全片段正则捞一个 (花名册要展示 role)。
    if not role:
        role_m = re.search(r"[\"']?role[\"']?\s*:\s*[\"']([^\"']+)[\"']", v)
        role = role_m.group(1) if role_m else ""
    return {
        "role": role,
        "depends": deps,
        "aliases": aliases,
        "communicates_with": comm,
    }


def _looks_like_node_value(value: str) -> bool:
    """对象形态里 `key: value` 的 value 是否是**节点定义** (spec 对象或函数)。

    为什么要判: `$dag({ nodes: [...], concurrency: 2 })` 这类壳里还有标量配置项,
    旧实现把它们也当节点 → 花名册里多出 `concurrency` 假节点 (还会因为它不
    依赖任何人而被判成别的节点的下游)。bridge 要求节点值可调用或含 task 对象,
    标量/字符串/数字都不可能是节点。
    """
    v = (value or "").strip()
    if not v:
        return False
    if v.startswith("{"):
        return True
    head = v[:80]
    return "=>" in head or head.startswith("async") or head.startswith("function")


def _strip_js_comments(text: str) -> str:
    """去掉 JS 注释 (`//…` / `/*…*/`), 字符串与模板串内的内容原样保留。

    为什么要先剥: 真机脚本的节点体里常有注释
        dev: {
          id: "dev",
          // 依赖 arch，审查实现细节
          depends: ["arch"],
        }
    注释落在条目之间时 `_split_top_level_entries` 会在 `/` 处停下 (它只认
    `key:` 起头), 后面的 depends 就抽不到 → 依赖边全丢, 花名册退化成「无对局」。
    """
    out: List[str] = []
    i = 0
    n = len(text)
    quote = ""
    while i < n:
        c = text[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c in "\"'`":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _extract_dag_static(script: str) -> Optional[Dict[str, Any]]:
    """从 workflow 脚本静态提取 DAG 定义 (nodes + edges), 供 B3 花名册。

    Returns:
        {"nodes": [{label, role, depends:[...], aliases:[...]}, ...],
         "edges": [{from, to}, ...]}
        提取不到任何节点 → None。
    """
    if not isinstance(script, str) or not script:
        return None
    script = _strip_js_comments(script)
    nodes_out: List[Dict[str, Any]] = []
    edges_out: List[Dict[str, str]] = []
    seen_labels = set()

    def _add_node(key: str, role: str, deps: List[str],
                  aliases: Optional[List[str]] = None,
                  communicates_with: Optional[List[str]] = None) -> None:
        if key not in seen_labels:
            seen_labels.add(key)
            node: Dict[str, Any] = {"label": key, "role": role, "depends": deps}
            _al = [a for a in (aliases or []) if a and a != key]
            if _al:
                node["aliases"] = _al
            # B4: 可选的逐步通信指令 (workflow_contract 允许但不强制; 未声明不写键)
            _cw = [c for c in (communicates_with or []) if c and c != key]
            if _cw:
                node["communicates_with"] = _cw
            nodes_out.append(node)
        for d in deps:
            if d != key and (d, key) not in [(e["from"], e["to"]) for e in edges_out]:
                edges_out.append({"from": d, "to": key})

    def _add_array_elements(block: str) -> None:
        """解析数组体里的元素对象 [{id:'x', depends:[...], task}, ...] → 节点。

        元素必须以 `{ id: "x" ... }` / `{ label: "x" ... }` 起头才认 (没 id 的
        对象不是节点, 宁缺勿错)。
        """
        i = 0
        n = len(block)
        while i < n:
            c = block[i]
            if c in "\"'`":
                q = c
                i += 1
                while i < n:
                    if block[i] == "\\":
                        i += 2
                        continue
                    if block[i] == q:
                        break
                    i += 1
                i += 1
                continue
            if c == "{":
                obj_end = _find_matching(block, i, "{", "}")
                if obj_end < 0:
                    return
                seg = block[i:obj_end + 1]
                id_m = re.match(
                    r"\{\s*(?:id|label)\s*:\s*[\"']([^\"']+)[\"']", seg
                )
                if id_m:
                    key = id_m.group(1)
                    meta = _node_meta(seg)
                    _add_node(key, meta["role"], meta["depends"], meta["aliases"],
                              meta.get("communicates_with"))
                i = obj_end + 1
                continue
            i += 1

    # ── 形态 ①: 对象 $dag({ key: {...}, ... }) ──
    for m in _DAG_OBJ_CALL_RE.finditer(script):
        start = m.end() - 1  # 指向最外层 '{'
        end = _find_matching(script, start, "{", "}")
        if end < 0:
            continue
        body = script[start + 1:end]
        for key, value in _split_top_level_entries(body):
            # 形态 ①b: $dag({ nodes: [ {...}, ... ], concurrency: 2 }) —
            # 数组值不是节点 (bridge 要求节点值可调用), 里面的元素才是节点。
            # 旧实现把 `nodes` 当节点名, 还从数组里的 depends 编出 arch→nodes
            # 的假边 (dag_demo_arch_dev_test.mjs 就是这种壳)。
            if value.startswith("["):
                _add_array_elements(value[1:-1] if value.endswith("]") else value[1:])
                continue
            if not _looks_like_node_value(value):
                continue  # 标量配置项 (concurrency: 2 / timeout: 120) 不是节点
            meta = _node_meta(value)
            _add_node(key, meta["role"], meta["depends"], meta["aliases"],
                      meta.get("communicates_with"))

    # ── 形态 ②: 数组 $dag([{ id:'x', ... }, ...]) ──
    for m in _DAG_ARR_CALL_RE.finditer(script):
        start = m.end() - 1  # 指向最外层 '['
        end = _find_matching(script, start, "[", "]")
        if end < 0:
            continue
        _add_array_elements(script[start + 1:end])

    if not nodes_out and not edges_out:
        return None
    return {"nodes": nodes_out, "edges": edges_out}


def _extract_agent_labels_static(script: str) -> List[str]:
    """从没有 $dag() 声明的脚本里提取 agent() 调用的 label 列表（去重保序）。

    兜底场景：LLM 生成的脚本 / 固定 fallback 模板直接调 agent() 而不用 $dag()
    包 → _extract_dag_static 返回 None → 状态机空节点 → 监控页「暂无 DAG 数据」。
    提取脚本里所有 agent(..., {label: "..."}) 的 label 值，让状态机能预声明节点。
    """
    if not isinstance(script, str) or not script:
        return []
    script = _strip_js_comments(script)
    labels: List[str] = []
    seen = set()
    # agent() 调用后跟 { label: "..." } 或 { label: '...' } 或 { label: `...` }
    for m in _ANY_LABEL_RE.finditer(script):
        val = m.group(1) or m.group(2) or m.group(3) or ""
        val = val.strip()
        if val and val not in seen:
            seen.add(val)
            labels.append(val)
    return labels


def _read_max_concurrent_agents() -> int:
    """从环境变量 XIAOLEI_MAX_CONCURRENT_AGENTS 读取最大并发 agent 数。

    解析失败或未设置时回退默认值 16，绝不向上抛异常。
    """
    try:
        val = os.environ.get("XIAOLEI_MAX_CONCURRENT_AGENTS")
        if val is None:
            return 16
        return int(val)
    except (TypeError, ValueError):
        return 16


@dataclass
class WorkflowConfig:
    node_path: str = "node"
    timeout: int = _DEFAULT_WORKFLOW_TIMEOUT  # ponytail: 大项目 LLM 慢，600→1200
    max_concurrent_agents: int = field(default_factory=_read_max_concurrent_agents)
    max_agents: int = 1000
    budget_total: int = 1_000_000
    resume_cache: bool = True
    agent_timeout: int = 600  # ponytail: LLM 慢时单 agent 可能需要 600s


class ClaudeCodeWorkflow:
    """完全官方兼容的 JavaScript Workflow 运行时"""

    def __init__(self, config: Optional[WorkflowConfig] = None):
        self.config = config or WorkflowConfig()
        self._depth = 0  # 嵌套工作流深度（子工作流递增，上限 5）
        self._phase_records: list = []
        self._current_phase: Optional[str] = None
        self._log_buffer: list = []
        self._agent_count: int = 0
        self._resume_cache: Dict[str, Any] = {}  # Resume 缓存
        self._cache_hits: int = 0
        self._cache_misses: int = 0
        self._model_records: Dict[str, int] = {}  # 按模型统计 agent 调用次数
        # ── 并发控制（修复 parallel 假并行） ──
        self._ipc_semaphore = asyncio.Semaphore(
            config.max_concurrent_agents if config else 16
        )
        self._ipc_tasks: set = set()

    # ═══════════════════════════════════════════════════════════════
    # Resume 缓存（同会话）
    # ═══════════════════════════════════════════════════════════════

    def _make_cache_key(self, prompt: str, opts: Dict) -> str:
        """生成缓存键 — 排除动态注入的 _workflowContext 等字段"""
        canonical: Dict[str, Any] = {"prompt": prompt}
        # 只保留影响输出的静态 opts 字段
        for key in ("label", "model", "schema", "agentType",
                     "timeout", "max_turns", "max_rounds",
                     "temperature", "personality", "role",
                     "stripSchema"):
            if key in opts:
                canonical[key] = opts[key]
        # 排除纯运行时标志（不影响内容输出）
        _ = opts.get("fullResult")
        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False)
        return hashlib.md5(raw.encode()).hexdigest()

    def clear_cache(self) -> None:
        """手动清除 Resume 缓存"""
        self._resume_cache.clear()
        self._cache_hits = 0
        self._cache_misses = 0

    def cache_stats(self) -> Dict[str, Any]:
        """缓存统计"""
        return {
            "size": len(self._resume_cache),
            "hits": self._cache_hits,
            "misses": self._cache_misses,
            "hit_rate": (
                round(self._cache_hits / (self._cache_hits + self._cache_misses), 3)
                if (self._cache_hits + self._cache_misses) > 0
                else 0.0
            ),
        }

    # ═══════════════════════════════════════════════════════════════
    # Workflow 名称解析（用于 workflow() 嵌套）
    # ═══════════════════════════════════════════════════════════════

    def _resolve_workflow_by_name(self, name: str) -> str:
        """按名称查找 workflow 脚本

        查找顺序（B2 2026-10-30 更新）：
          0. ~/.xiaolei/workflows/{bot_key}/<name>.js（bot 工作区, 懒读 XIAOLEI_SESSION_BOT env）
          1. {project_dir}/.claude/workflows/<name>.js
          2. {project_dir}/workflows/<name>.js
          3. ~/.claude/workflows/<name>.js
          4. 如果 name 包含 /，尝试作为相对路径读取

        Raises:
            FileNotFoundError: 找不到对应 workflow 文件
        """
        # 如果 name 本身就是文件路径
        if os.path.isfile(name):
            with open(name, "r", encoding="utf-8") as f:
                return f.read()

        # 带 .js 后缀的 name
        search_names = [
            name,
            name + ".js" if not name.endswith(".js") else name,
        ]

        # B2 2026-10-30: bot 工作区 ~/.xiaolei/workflows/{bot_key}/ 插在最前
        # （懒解析 env，勿 import 期固化；两个 bot 的 .js 源文件彻底不共写）
        # 回滚：XIAOLEI_WF_BOT_DIR=0 → 跳过 bot 目录，恢复旧搜索路径
        _bot_dir = _current_bot_workspace_dir()
        search_dirs = [
            *([_bot_dir] if _bot_dir else []),
            os.path.join(os.getcwd(), ".claude", "workflows"),
            os.path.join(os.getcwd(), "workflows"),
            os.path.join(os.path.expanduser("~"), ".claude", "workflows"),
        ]

        for search_dir in search_dirs:
            if not os.path.isdir(search_dir):
                continue
            # 精确匹配
            for sname in search_names:
                filepath = os.path.join(search_dir, sname)
                if os.path.isfile(filepath):
                    with open(filepath, "r", encoding="utf-8") as f:
                        return f.read()
            # 递归扫描（处理嵌套目录如 "review/code"）
            for root, _, files in os.walk(search_dir):
                for f in files:
                    if not (f.endswith(".js") or f.endswith(".mjs")):
                        continue
                    rel_path = os.path.relpath(os.path.join(root, f), search_dir)
                    stem = os.path.splitext(rel_path)[0]
                    if stem == name or stem.endswith(f"/{name}"):
                        with open(os.path.join(root, f), "r", encoding="utf-8") as fh:
                            return fh.read()

        raise FileNotFoundError(
            f"Workflow '{name}' not found in {search_dirs}"
        )

    # ═══════════════════════════════════════════════════════════════
    # 主入口：run()
    # ═══════════════════════════════════════════════════════════════

    async def _cancel_tasks_bounded(self, tasks, timeout: float = 10.0) -> None:
        """取消一批任务并**有界**等待，绝不让收尾路径无限挂住。

        2026-10-28 真机（⑧ run 1793193176）：总超时 1800s 准点触发
        （`error: Timeout after 1800s`），但 `elapsed` 是 **3050s** —— 多出来的
        ~21 分钟全耗在超时后的清理上：桥接层派出的子代理任务会吞掉 CancelledError
        （run_react 里为了"优雅停步"故意捕获），`await asyncio.gather(...)` 于是
        永远等不到它们结束。用户体感是"设了 30 分钟上限，实际等了 50 分钟"。
        这里改成 `asyncio.wait(timeout=...)`：到点就走，残留任务交给事件循环回收。
        """
        _ts = [t for t in tasks if t is not None]
        for t in _ts:
            try:
                t.cancel()
            except Exception:
                pass
        if not _ts:
            return
        try:
            await asyncio.wait(_ts, timeout=timeout)
        except Exception:
            pass

    def _effective_timeout(self, script: str) -> int:
        """编排总超时：跟着节点数走，不拿固定 1200s 砍死正常多节点编排。

        2026-10-28 真机（⑧ run 1793185796）：脚本生成成功、5 个节点真跑起来了，
        却在 `Timeout after 1200s` 处被砍 —— agent_graph 连已跑完节点的记录都没留下，
        `/tmp/pat8/` 一个产物都没有；外层还 failover 重派一次（双倍烧额度）。
        根因：`config.timeout` 硬编码 1200s，而 `agent_timeout` 是 600s/节点，
        5 个节点串行就可能超（本机 LLM 单次调用 80~140s，一个节点多轮 3~5 分钟）。

        规则：按脚本里 `agent(` 次数粗估节点数 n，一半并行是常见结构 →
        `max(config.timeout, agent_timeout * ceil(n/2))`，封顶 3600s；
        `XIAOLEI_WORKFLOW_TIMEOUT` 显式设值则直接用它（运维兜底）。
        """
        _env = (os.environ.get("XIAOLEI_WORKFLOW_TIMEOUT") or "").strip()
        if _env.isdigit() and int(_env) > 0:
            return int(_env)
        # 调用方显式给了非默认上限（测试用 timeout=2 验超时、或运维写死 2400）
        # → 尊重它，不要用"节点数伸缩"覆盖掉（否则 timeout=2 被抬到 600s，
        # tests/v2/test_real_scenarios.py::test_edge_workflow_timeout 直接挂）。
        if int(self.config.timeout) != _DEFAULT_WORKFLOW_TIMEOUT:
            return int(self.config.timeout)
        n = max(1, str(script or "").count("agent("))
        # 2026-10-28 修正: 原公式按"一半并行"估 (ceil(n/2))，但 ⑦ 是**串行流水线**
        # （设计→审查→修订→落盘），4 节点 × 5 分钟正好撞满 1200s 上限
        # （run 1793197028: `elapsed: 1200.0 | Timeout after 1200s`，只写出设计文档）。
        # 编排结构由 LLM 自由决定，静态分不清串行/并行 → 按**全串行**估（n × agent_timeout），
        # 再用 3600s 封顶兜住挂死场景。
        _per_node = int(self.config.agent_timeout)
        # 2026-11-02 修复 (第三道墙盲区): stallMs 看门狗开启时，单节点实际能跑多久
        # 是 stall cap（默认 3600s），不是 config.agent_timeout（600s）—— 后者只是
        # "没开 stall 时单节点墙"。总预算必须按实际单节点上限估，否则单节点大任务
        # 被外层总墙 1200s 砍死（现场事故：chess_rules_big 单节点任务持续干活，
        # 外层 Timeout after 1200s 整体砍掉；这是 orchestrator._execute_agent 内层
        # stallMs 看门狗的同款问题外层版，内层修了漏了外层这条路径）。
        try:
            from core.multi_agent_v2.orchestration.orchestrator import (
                agent_stall_cap,
                agent_stall_ms,
            )
            if agent_stall_ms() > 0:
                _per_node = max(_per_node, int(agent_stall_cap()))
        except Exception:
            pass
        scaled = _per_node * n
        return max(int(self.config.timeout), min(scaled, 3600))

    async def run(
        self,
        script: str,
        meta_overrides: Optional[Dict] = None,
        args: Any = None,
    ) -> WorkflowResult:
        """运行 JavaScript Workflow — 2026-11-20 (方案动作 2): 最外层 wrapper = run 边界。

        `AgentPool.on_run_start()/on_run_end()`（深度计数, 嵌套 workflow() 走
        同一实例的 self.run 再 +1/-1, 只有最外层回零才动作）:
          - run 期间 standby 架 TTL 免疫（gc_standby 不扫, 「任务结束过后才能死」）;
          - 最外层 run 结束 → 在架实例 expires_at 统一标 now + XIAOLEI_AGENT_STANDBY_RUN_GRACE
            （默认 300s）, 之后到期才回收。
        `_qc_failed_nodes` 懒初始化: 嵌套子 Workflow 的 QC 失败节点记进**同一份**列表,
        run 结束时随顶层一起被 sweep_run_end_qc_nodes 扫（sweep 只在
        run_claude_workflow 顶层接, 嵌套 self.run 不重扫 — 见动作 4 注释）。
        """
        from core.multi_agent_v2.orchestration.orchestrator import _agent_pool
        if not hasattr(self, "_qc_failed_nodes"):
            self._qc_failed_nodes = []
        _agent_pool.on_run_start()
        # 2026-11-29: 监控数据通道的**单一咽喉强开** DAG 状态机门控。
        # Phase 1 只在 cli/handlers/chat_handler.handle_orchestrate 强开
        # XIAOLEI_DAG_STATE_MACHINE=1 —— 那是 CLI /orchestrate 命令的**一个**入口;
        # 桌面 App / API / 其它直跑 run_claude_workflow 的入口全都不置位 → 门控关 →
        # build_and_arm 返 None → orchestrator 各落盘点「_sm is None」跳过 →
        # dag_sm.json 一份不写（run 目录都不建）→ 监控页 REST 全 404 + WS 桥无盘可推
        # → 执行中「节点: 0 / 未连接」。现挪到所有 JS 编排必过本 run() 咽喉:
        # 存原值 → 强置 "1" → finally 恢复（嵌套 self.run 看到已被强置的 "1",
        # 恢复回 "1", 语义不破; 显式 XIAOLEI_DAG_STATE_MACHINE=0 只约束非编排命令,
        # 编排 run 内监控通道必须活着, 与 chat_handler 的既有口径一致）。
        _dag_sm_was = os.environ.get("XIAOLEI_DAG_STATE_MACHINE", "")
        os.environ["XIAOLEI_DAG_STATE_MACHINE"] = "1"
        try:
            return await self._run_impl(script, meta_overrides=meta_overrides, args=args)
        finally:
            if _dag_sm_was:
                os.environ["XIAOLEI_DAG_STATE_MACHINE"] = _dag_sm_was
            else:
                os.environ.pop("XIAOLEI_DAG_STATE_MACHINE", None)
            _agent_pool.on_run_end()

    async def _run_impl(
        self,
        script: str,
        meta_overrides: Optional[Dict] = None,
        args: Any = None,
    ) -> WorkflowResult:
        """运行 JavaScript Workflow 脚本（原 run 实现, 2026-11-20 改名 _run_impl）。

        Args:
            script: JS 脚本字符串（export const meta + export default async function 或 export async function run）
            meta_overrides: 可选的 meta 字段覆盖
            args: 传入子 Workflow 的参数（对 workflow() 嵌套生效，JS 侧通过全局 args 访问）

        Returns:
            WorkflowResult
        """
        start_time = time.time()
        self._phase_records = []
        self._current_phase = None
        self._log_buffer = []
        self._agent_count = 0
        self._model_records = {}  # 每次 run 重置模型统计
        self._last_script = script  # B3: IPC 侧静态提取 DAG 用
        # 2026-11-16: 本 run 的稳定 id（时间戳 + 脚本 md5）, 供 DAG 状态机快照 save/load 定位。
        # 同脚本不同时刻 run → 不同 id（不撞）；崩溃重启用相同脚本会生成新 id → 需外部续跑时
        # 显式传 run_id, 这里只给"本次执行"一个唯一标识。
        _run_id = f"{int(start_time)}_{hashlib.md5(script.encode('utf-8')).hexdigest()[:8]}"
        self._run_id = _run_id
        _exec_ctx.set_run_id(_run_id)
        # 修⑥ (2026-11-04, P1-3): 每次 run 入口重置 agent 总量闸 + 预算
        # 对齐 Claude Code WorkflowAgentCapError 语义 — 超总量帽报错教用户
        # 给循环加硬迭代上限; 预算耗尽停发新调用, 在飞节点放行跑完保留结果。
        _exec_ctx.reset_budget(_exec_ctx.agent_budget())

        # 2026-11-24: 提前落盘初始快照（节点 PENDING/READY），让监控页打开后立即可见节点，
        # 不必等首个 agent() IPC 到达才建机。用 DAGStateMachine 直接构建（不 arm），
        # 避免覆盖 IPC 侧 build_and_arm 的完整 DAG。门控关时跳过。
        if os.environ.get("XIAOLEI_DAG_STATE_MACHINE", "") in ("1", "true", "on", "yes"):
            try:
                from core.multi_agent_v2.orchestration.state_machine import DAGStateMachine
                from core.multi_agent_v2.orchestration import state_machine_snapshot as _snap_early
                _labels_early = _extract_agent_labels_static(script)
                if _labels_early:
                    _dag_early = {
                        "nodes": [{"label": lb, "role": "executor"} for lb in _labels_early],
                        "edges": [],
                    }
                    _sm_early = DAGStateMachine(_dag_early)
                    _snap_early.save(_sm_early, _run_id)
            except Exception:
                pass

        # B3 (2026-11-05): 开局花名册 — 本次 run 的 DAG 定义注册给 orchestrator。
        # 节点起跑 (orchestrator._execute_agent) 经 get_active_dag() 读到它, 用
        # roster_slice 注入邻接切片 (token 有界)。DAG 的 nodes/edges 在 Node 桥里
        # 才真正建起来 (JS 脚本运行时才知道), 因此 run() 入口先注册一个空骨架
        # (None), 让 orchestrator 的注入在「还没建图」阶段安全 no-op; 建图后由
        # 下方 agent() IPC 处理补 set_active_dag (见 _handle_ipc 的 agent 分支)。
        from core.multi_agent_v2.orchestration.roster import (
            set_active_dag as _roster_set,
        )
        _roster_set(None)  # run 入口先清, 节点起跑前会被 IPC 侧 set 成真实 DAG

        # 0. 执行期语法门（防御纵深）: 用户直接粘贴 / 加载 .js 文件的路径绕过了
        # 生成期的 lint+语法门（2026-10-28 真机 run 1793179124: 模板串少一个反引号
        # → Node 报 `SyntaxError: missing ) after argument list` → 0 个 agent 跑起来，
        # 用户只看到一段 Node 栈）。这里提前用 node --check 给出干净错误。
        _syntax_err = ""
        try:
            from core.multi_agent_v2.workflow.workflow_contract import js_syntax_error
            _syntax_err = js_syntax_error(script)
        except Exception as _e:  # 校验器自身异常绝不拦执行
            logger.debug(f"JS 语法预检跳过: {_e}")
        if _syntax_err:
            logger.warning(f"workflow 脚本 JS 语法错误，拒绝执行: {_syntax_err[:200]}")
            return WorkflowResult(
                success=False,
                error=(
                    "workflow 脚本 JS 语法错误，Node 无法加载（未启动任何 agent）: "
                    + _syntax_err
                ),
                elapsed=time.time() - start_time,
                label="JS Workflow",
            )

        # 序列化 args 供桥接脚本注入
        args_json = json.dumps(args, ensure_ascii=False) if args is not None else "undefined"

        # 总超时按节点数伸缩（见 _effective_timeout 的事故说明）
        _total_timeout = self._effective_timeout(script)

        with tempfile.TemporaryDirectory() as temp_dir:
            # 1. 准备脚本文件
            script_path = os.path.join(temp_dir, "workflow.js")
            with open(script_path, "w", encoding="utf-8") as f:
                f.write(script)

            # 2. 准备 Node.js 桥接脚本
            bridge_path = os.path.join(temp_dir, "bridge.mjs")
            with open(bridge_path, "w", encoding="utf-8") as f:
                f.write(self._generate_node_bridge(
                    temp_dir,
                    budget_total=self.config.budget_total,
                    args_json=args_json,
                ))

            # 3. 启动进程
            process = await asyncio.create_subprocess_exec(
                self.config.node_path,
                bridge_path,
                script_path,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            # 4. 处理 IPC
            stdin_queue = asyncio.Queue()
            output_queue = asyncio.Queue()

            async def read_stdout():
                try:
                    while True:
                        line = await process.stdout.readline()
                        if not line:
                            break
                        line_str = line.decode("utf-8").rstrip()
                        if line_str.startswith("__IPC__:"):
                            try:
                                msg = json.loads(line_str[8:])
                                await output_queue.put(msg)
                            except Exception as e:
                                print(f"[JS] Bad IPC: {e}")
                        else:
                            print(f"[JS] {line_str}")
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            async def read_stderr():
                try:
                    while True:
                        line = await process.stderr.readline()
                        if not line:
                            break
                        line_str = line.decode("utf-8").rstrip()
                        print(f"[JS!] {line_str}")
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            async def write_stdin():
                try:
                    while True:
                        msg = await stdin_queue.get()
                        try:
                            line = (
                                "__IPC__:" + json.dumps(msg, ensure_ascii=False) + "\n"
                            )
                            process.stdin.write(line.encode("utf-8"))
                            await process.stdin.drain()
                        except Exception as e:
                            print(f"[Write Error] {e}")
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            async def ipc_handler():
                try:
                    while True:
                        msg = await output_queue.get()
                        # ⭐ 用 create_task 代替 await：多个 agent 同时执行
                        #    之前是 await，导致 parallel 假并行
                        task = asyncio.create_task(
                            self._ipc_handle_with_sem(msg, stdin_queue)
                        )
                        self._ipc_tasks.add(task)
                        task.add_done_callback(self._ipc_tasks.discard)
                except asyncio.CancelledError:
                    pass
                except Exception:
                    pass

            stdout_task = asyncio.create_task(read_stdout())
            stderr_task = asyncio.create_task(read_stderr())
            stdin_task = asyncio.create_task(write_stdin())
            ipc_task = asyncio.create_task(ipc_handler())

            # 5. 等待结束
            try:
                await asyncio.wait_for(
                    process.wait(),
                    timeout=_total_timeout,
                )
            except asyncio.TimeoutError:
                process.kill()
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except (asyncio.TimeoutError, ProcessLookupError):
                    pass
                await self._cancel_tasks_bounded(
                    [stdout_task, stderr_task, stdin_task, ipc_task], timeout=10
                )
                await self._cancel_tasks_bounded(list(self._ipc_tasks), timeout=15)
                self._ipc_tasks.clear()
                return WorkflowResult(
                    success=False,
                    error=f"Timeout after {_total_timeout}s",
                    elapsed=time.time() - start_time,
                    label="JS Workflow",
                )

            for task in [stdout_task, stderr_task, stdin_task, ipc_task]:
                task.cancel()
            await asyncio.gather(
                stdout_task, stderr_task, stdin_task, ipc_task,
                return_exceptions=True,
            )

            # 取消还在跑的 IPC 任务（create_task 产生的）
            # ponytail: Python 3.14 Task.cancel() 递归 bug，防止嵌套 workflow 时 RecursionError
            try:
                for t in list(self._ipc_tasks):
                    t.cancel()
                if self._ipc_tasks:
                    await asyncio.gather(*self._ipc_tasks, return_exceptions=True)
            except RecursionError:
                pass
            self._ipc_tasks.clear()

            if process.stdin:
                process.stdin.close()
                await process.stdin.wait_closed()

            # 6. 读取结果
            result_file = os.path.join(temp_dir, "result.json")
            if os.path.exists(result_file):
                with open(result_file, "r", encoding="utf-8") as f:
                    result_data = json.load(f)
                    return self._build_workflow_result(
                        result_data, start_time, time.time(), meta_overrides,
                    )

            return WorkflowResult(
                success=False,
                error="No result file",
                elapsed=time.time() - start_time,
                label="JS Workflow",
            )

    # ═══════════════════════════════════════════════════════════════
    # IPC 处理
    # ═══════════════════════════════════════════════════════════════

    async def _ipc_handle_with_sem(self, msg: Dict[str, Any], stdin_queue):
        """带并发限制的 IPC 处理（最多 max_concurrent_agents 个同时运行）"""
        async with self._ipc_semaphore:
            await self._handle_ipc(msg, stdin_queue)

    async def _handle_ipc(self, msg: Dict[str, Any], stdin_queue):
        """处理来自 JS 的 IPC 消息

        支持的消息类型：
          - agent:    调用子 Agent（支持 Resume 缓存、多模型追踪）
          - workflow: 嵌套执行子 Workflow
          - phase:    标记阶段进度
          - log:      输出日志
          - budget:   汇报 token 消耗
        """
        msg_type = msg.get("type")
        msg_id = msg.get("id")

        try:
            # ── agent: 调用子 Agent ──────────────────────────────
            if msg_type == "agent":
                prompt = msg.get("data", {}).get("prompt", "")
                opts = msg.get("data", {}).get("opts", {})

                label = opts.get("label", prompt[:40])
                model = opts.get("model", "default")

                # B3 (2026-11-05): 节点起跑前注册本次 run 的 DAG (静态提取一次,
                # orchestrator._execute_agent 经 get_active_dag() 读 → 注入邻接切片)。
                # 提取不到 (无 $dag / 自由脚本) → None, 花名册 no-op 不刷 token。
                try:
                    from core.multi_agent_v2.orchestration.roster import (
                        get_active_dag as _roster_get,
                    )
                    from core.multi_agent_v2.orchestration.roster import (
                        set_active_dag as _roster_set,
                    )
                    if _roster_get() is None:
                        # 只提取一次 (同一 run 内所有节点共享同一份 DAG)
                        _script = getattr(self, "_last_script", "") or ""
                        _dag = _extract_dag_static(_script)
                        _roster_set(_dag)
                except Exception:
                    pass  # 花名册注册失败不得阻断节点起跑

                # B7 (2026-11-05): 状态机通电 — 从同一次静态提取的 DAG 建
                # DAGStateMachine 并登记为活动实例 (orchestrator 钩子据此喂事件迁移)。
                # 幂等: 只有活动实例还没建时才建 (同一 run 建一次); env 门控
                # (XIAOLEI_DAG_STATE_MACHINE 默认关) 由 build_and_arm 内部把守,
                # 关时返回 None 不登记 → orchestrator 走老路径, 行为零变化。
                try:
                    from core.multi_agent_v2.orchestration import state_machine as _sm
                    if _sm.get_dag_state_machine() is None:
                        # 2026-11-16: 崩溃恢复优先 —— XIAOLEI_DAG_SM_SNAPSHOT 开时先试
                        # 从磁盘 load 本 run 快照；损坏/缺失返回 None → 回落正常建机。
                        _restored = None
                        if os.environ.get("XIAOLEI_DAG_SM_SNAPSHOT", "") in ("1", "true", "on", "yes"):
                            from core.multi_agent_v2.orchestration import (
                                state_machine_snapshot as _snap,
                            )
                            _restored = _snap.load(getattr(self, "_run_id", ""))
                        if _restored is not None:
                            _sm.set_dag_state_machine(_restored)  # 必须先登记, 否则 hook 取不到
                        else:
                            # 2026-11-16 功能②: 把 roster 节点的职能 role 映射成协作角色。
                            # chair/coordinator → 协调者, 其余(architect/coder/qa...) → 执行者。
                            _script_for_dag = getattr(self, "_last_script", "") or ""
                            _dag = _roster_get() or _extract_dag_static(_script_for_dag)
                            if _dag is None:
                                # 兜底：脚本没有 $dag() 声明但有 agent() 调用 →
                                # 提取 label 预声明节点，监控页初始快照不再为空
                                # （2026-11-24 DAG 监控空→跳变现场）。
                                _labels = _extract_agent_labels_static(_script_for_dag)
                                if _labels:
                                    _dag = {
                                        "nodes": [{"label": lb, "role": "executor"} for lb in _labels],
                                        "edges": [],
                                    }
                                else:
                                    _dag = {"nodes": [], "edges": []}
                            _roles = {}
                            for _n in (_dag.get("nodes") or []) if isinstance(_dag, dict) else []:
                                if not isinstance(_n, dict):
                                    continue
                                _lb = str(_n.get("label") or _n.get("id") or _n.get("name") or "").strip()
                                _fn = str(_n.get("role") or "").strip().lower()
                                if _lb:
                                    _roles[_lb] = (_sm.ROLE_COORDINATOR
                                                   if _fn in ("chair", "coordinator", "chairman")
                                                   else _sm.ROLE_EXECUTOR)
                            _sm_built = _sm.build_and_arm(_dag, roles=_roles)
                            # 状态机已建机，立即保存初始快照（所有节点 PENDING），
                            # 确保监控网页打开后能从磁盘读到完整的 DAG 拓扑和节点状态，
                            # 而不必等到首个节点完成才落盘。
                            try:
                                from core.multi_agent_v2.orchestration import (
                                    state_machine_snapshot as _snap,
                                )
                                _sm_now = _sm_built or _sm.get_dag_state_machine()
                                if _sm_now is not None and getattr(self, "_run_id", ""):
                                    _snap.save(_sm_now, getattr(self, "_run_id", ""))
                            except Exception:
                                pass
                            # 状态机已建机，立即打开 DAG 监控网页（供用户实时查看，
                            # 而不必等到编排全部结束）。
                            try:
                                from core.multi_agent_v2.orchestration.exec_context import (
                                    print_dag_monitor_url as _print_dag_url,
                                )
                                _print_dag_url()
                            except Exception:
                                pass
                except Exception:
                    pass  # 状态机通电/恢复失败不得阻断节点起跑

                # 修⑥ (2026-11-04, P1-3): agent 总量闸 + 预算消费
                # 对齐 Claude Code WorkflowAgentCapError: 超总量帽直接报错教用户
                # 给循环加硬迭代上限, 不静默砍; 预算耗尽时停发新调用, 在飞放行。
                try:
                    _exec_ctx.check_agent_cap()
                except _exec_ctx.WorkflowAgentCapError as _cap_err:
                    await stdin_queue.put({
                        "id": msg_id,
                        "error": str(_cap_err),
                        "exit_reason": "agent_cap_exceeded",
                    })
                    return
                # 预算耗尽 (>0 且有剩余计数) → 停发新调用, 在飞节点照常跑完保留结果
                # 2026-11-05: 用 budget_exhausted() 而不是 budget_remaining()==0 ——
                # 后者把「本次没启用预算」也当 0, 会把没走 run() 入口的 IPC 调用
                # 误判成耗尽 (现场: 单测直驱 _handle_ipc 全被拦)。
                if _exec_ctx.agent_budget() > 0 and _exec_ctx.budget_exhausted():
                    logger.warning(
                        "Agent [%s] 预算耗尽 (XIAOLEI_WF_AGENT_BUDGET) → 停发新调用",
                        label,
                    )
                    # 第三期⑦: 预算耗尽把该节点挡在起跑线（QUEUED 旁路记账 + 同步预算视图）。
                    # 门控 XIAOLEI_DAG_STATE_MACHINE 关 / 无机 → 返回 False, 零副作用。
                    try:
                        from core.multi_agent_v2.orchestration import (
                            state_machine as _sm_budget,
                        )
                        _sm_budget.hook_budget_block(label, {
                            "budget_total": _exec_ctx.agent_budget(),
                            "budget_remaining": _exec_ctx.budget_remaining(),
                            "in_flight": _exec_ctx.in_flight(),
                            "blocked_label": label,
                        })
                    except Exception:
                        pass  # 预算记账失败不得改变「停发新调用」语义
                    await stdin_queue.put({
                        "id": msg_id,
                        "error": "Workflow agent budget exhausted; new calls stopped, in-flight kept.",
                        "exit_reason": "agent_budget_exhausted",
                        "success": False,
                        "output": "",
                    })
                    return
                _exec_ctx.budget_consume()

                # ── Resume 缓存命中检查 ──
                cache_key = None
                if self.config.resume_cache:
                    cache_key = self._make_cache_key(prompt, opts)
                    if cache_key in self._resume_cache:
                        self._cache_hits += 1
                        cached = self._resume_cache[cache_key]
                        print(f"    \033[36m♻️  {label} (缓存命中, model={model})\033[0m")
                        response = {
                            "id": msg_id,
                            "result": cached,
                        }
                        await stdin_queue.put(response)
                        return
                    self._cache_misses += 1

                _exec_ctx.budget_consume()

                # ponytail: 用 WorkflowConfig.agent_timeout 作为默认超时
                # P4 (2026-10-27 真机根因): LLM 生成的脚本会给 agent 写 `timeout: 30`
                # 这种拍脑袋值 → 硬下限钳制 (钳制时打 WARNING)。
                # 2026-11-02: LLM 也会按**毫秒**思维写 `timeout: 120000`（现场
                # run 1793622187），引擎按秒读 → 33 小时形同虚设。_apply_agent_timeout
                # 单一来源：毫秒识别 + 下限钳制。
                _apply_agent_timeout(opts, self.config.agent_timeout)
                
                # ── 提取并注入工作流上下文 ──
                wf_ctx = opts.pop("_workflowContext", {})
                if wf_ctx:
                    context_parts = []

                    global_task = wf_ctx.get("globalTask", "")
                    if global_task:
                        context_parts.append("## 全局任务\n" + global_task)

                    current_phase = wf_ctx.get("currentPhase", "")
                    if current_phase:
                        context_parts.append("## 当前阶段\n" + current_phase)

                    prev_results = wf_ctx.get("previousPhaseResults", {})
                    if prev_results and isinstance(prev_results, dict):
                        phase_parts = []
                        for phase_name, output in prev_results.items():
                            # 2026-09-20 审计: 前序阶段输出可能带未闭合的 <thinking> 碎片
                            # (LLM 截断残留), 原样注入会把思考块泄漏成下一阶段的"任务数据"
                            # (实测: GitHub 分析 workflow 的"Star增速"阶段输入被 thinking 污染)。
                            output_str = _strip_thinking_blocks(str(output))[:3000] if output else "(无输出)"
                            phase_parts.append(f"### {phase_name}\n{output_str}")
                        if phase_parts:
                            context_parts.append(
                                "## 前序阶段结果\n" + "\n\n".join(phase_parts)
                            )

                    agent_idx = wf_ctx.get("agentIndex", 0)
                    if agent_idx:
                        context_parts.append(
                            f"## Agent 角色\n你是本次多Agent协作中的第 {agent_idx} 个子任务。"
                        )

                    if context_parts:
                        context_header = (
                            "\n\n<workflow_context>\n"
                            + "\n\n".join(context_parts)
                            + "\n</workflow_context>"
                        )
                        prompt = context_header + "\n\n" + prompt

                    # $dag 上游依赖产物注入 (2026-11-13, 集成节点修)
                    _dag_block = _dag_upstream_prompt_block(wf_ctx.get("dagUpstream"))
                    if _dag_block:
                        prompt = _dag_block + "\n\n" + prompt

                # ── 中间 Agent 自动去掉 schema ──
                # 默认保留 schema（中间 agent 也可以有结构化输出）
                # 只有显式 stripSchema: true 才去掉
                if opts.pop("stripSchema", False):
                    opts.pop("schema", None)

                # ── P1-2 (2026-11-21): 节点超时定向重试一次 ──
                _retry_max = int(os.environ.get("XIAOLEI_WF_NODE_RETRY_MAX", "1"))
                _was_timeout_retry = False
                _orig_prompt = prompt
                _orig_opts = dict(opts) if opts else {}
                _retry_count = 0
                while True:
                    subagent_type = opts.get("agentType") or opts.get("type")
                    try:
                        if subagent_type:
                            result = await py_agent(prompt, opts, subagent_type=subagent_type)
                        else:
                            result = await py_agent(prompt, opts)
                    finally:
                        _exec_ctx.wf_budget_exit()
                        try:
                            from core.multi_agent_v2.orchestration import (
                                state_machine as _sm_rel,
                            )
                            _sm_rel.hook_budget_release(label)
                            _sm_rel.hook_sync_budget_view({
                                "budget_total": _exec_ctx.agent_budget(),
                                "budget_remaining": _exec_ctx.budget_remaining(),
                                "in_flight": _exec_ctx.in_flight(),
                                "last_finished_label": label,
                            })
                        except Exception:
                            pass

                    # 检查结果是否为 tool_timeout（宁漏勿误杀）
                    _is_timeout = False
                    if result is not None and not result.success:
                        _meta = getattr(result, "metadata", None)
                        if isinstance(_meta, dict) and _meta.get("tool_timeouts"):
                            _is_timeout = True
                        elif isinstance(getattr(result, "exit_reason", ""), str) and \
                             result.exit_reason == "tool_timeout":
                            _is_timeout = True
                        _err_text = str(result.error or "")
                        if "预算到点" in _err_text or ("timed_out" in _err_text.lower() and len(_err_text) < 50):
                            _is_timeout = True

                    if _is_timeout and _retry_count < _retry_max:
                        _retry_count += 1
                        _was_timeout_retry = True
                        _cur_timeout = opts.get("timeout") or self.config.agent_timeout
                        _new_timeout = min(int(_cur_timeout * 2), 600)
                        logger.warning(
                            "节点 [%s] 工具预算到点 → 定向重试 %d/%d (timeout %.0fs→%.0fs)",
                            label, _retry_count, _retry_max, _cur_timeout, _new_timeout,
                        )
                        print(
                            f"    \033[33m⏱️ 节点 [{label}] 工具预算到点 → 重试 {_retry_count}/{_retry_max} "
                            f"(timeout {int(_cur_timeout)}s→{_new_timeout}s)\033[0m", flush=True,
                        )
                        opts = dict(_orig_opts)
                        opts["timeout"] = _new_timeout
                        _directive = (
                            "\n\n【上一轮失败原因】工具预算到点（不是任务本身失败，输出已保留）。"
                            "这次把同一条命令的 timeout 加大后重发/拆段，不要换写法重做，也不要因为「超时」就判定任务失败。"
                        )
                        prompt = _orig_prompt + _directive
                        continue
                    break

                # 2026-10-27 真机根因: `AgentResult.__bool__` 返回 `self.success`,
                # 所以 `result.output if result else None` 在**失败**时恒为 None ——
                # 失败子代理的部分产出（含 harness 机械交代）被静默丢弃，
                # JS 桥只看到 output=null → 整条编排只剩 "agent failed"。
                # 判空必须用 `is not None`，不能用真值。
                output = result.output if result is not None else None

                if opts.get("schema") and isinstance(output, str):
                    try:
                        output = json.loads(output)
                    except Exception:
                        pass

                # 修复 P0(2026-10-18 E2E 国际象棋实跑坐实): 子代理崩溃/超时被 cancel
                # 时 py_agent 返回 None — 旧实现 `result.success if result else True`
                # 把崩溃误标 success=True + output=None, 下游 $dag 节点拿到空串当成功结果
                # (dev/report 节点输出为空的直接机制)。崩溃一律 success=False + 诊断。
                if result is None:
                    _crash_diag = "子代理执行异常 (orchestrator 返回 None: 崩溃/超时/被取消)"
                    response_result = {
                        "success": False,
                        "output": "",
                        "error": _crash_diag,
                        "exit_reason": "agent_exception",
                        "artifacts": {},
                        "executionTime": 0.0,
                        "agentId": "",
                        "metadata": {},
                    }
                else:
                    response_result = {
                        "success": result.success,
                        "output": output,
                        # P4 (2026-10-27 可诊断性): 旧实现只取 diagnostic, 而
                        # `_execute_agent` 的超时分支只填 error (diagnostic=None)
                        # → JS 侧 result.error 为 null → 最终只剩一句
                        # 'agent failed', 真实原因 ('超时' / 异常类型) 全丢。
                        # 实测事故 1793103390: 脚本 timeout=30 超时, 用户看到
                        # '编排完成但无结果: Error: agent failed', 复盘要从
                        # runs/<sid>/notes.md 反推。现改为 error 优先、diagnostic 兜底,
                        # 两个字段都透传, 信息不丢。
                        "error": (result.error or getattr(result, "diagnostic", "") or ""),
                        "diagnostic": getattr(result, "diagnostic", "") or "",
                        "exit_reason": result.exit_reason if hasattr(result, 'exit_reason') else "",
                        "artifacts": getattr(result, 'artifacts', {}),
                        "executionTime": round(result.execution_time, 2),
                        "agentId": result.agent_id,
                        "metadata": result.metadata,
                    }

                # 2026-11-20 (方案动作 2): 质检失败节点登记 — run 结束 sweep 自修
                # (orchestrator.sweep_run_end_qc_nodes) 的输入。口径: 非成功 +
                # exit_reason=quality_check_failed + 有 sid（无 sid 的崩溃/None
                # 节点本来就不在架, 自然不入）。diagnostic 优先（含「质检未通过:
                # {判词}」）, error 兜底 — sweep 端剥前缀取判词。
                try:
                    if (result is not None and not result.success
                            and getattr(result, "exit_reason", "") == "quality_check_failed"
                            and result.agent_id):
                        self._qc_failed_nodes.append({
                            "sid": result.agent_id,
                            "label": label,
                            "prompt": prompt,
                            "diagnostic": (getattr(result, "diagnostic", "")
                                           or result.error or ""),
                            # T1b (2026-11-30): 回炉指令携带已确认事实的数据源 —
                            # sweep 端从中抽事实锚 (坐标/结论行), 回炉 agent 不再从头重推。
                            "output": (str(getattr(result, "output", "") or "")[:3000]),
                        })
                except Exception:
                    pass

                # ── 存入 Resume 缓存 ──
                if self.config.resume_cache and cache_key:
                    self._resume_cache[cache_key] = response_result

                # ── Phase 追踪：递增对应 phase 的 agent_calls ──
                phase_name = opts.get("phase", "")
                if phase_name and self._phase_records:
                    for pr in self._phase_records:
                        if pr.title == phase_name:
                            pr.agent_calls += 1
                            pr.elapsed += result.execution_time if result is not None else 0
                            break

                # ── 多模型记录 ──
                self._model_records[model] = self._model_records.get(model, 0) + 1

                response = {"id": msg_id, "result": response_result}
                await stdin_queue.put(response)

                # ponytail: drain stdout queue after agent completes
                try:
                    from core.multi_agent_v2.agents.subagent.spawn import (
                        _drain_print_queue,
                    )
                    await _drain_print_queue()
                except Exception:
                    pass

            # ── batch_agents: 并行执行一组 Agent（一次 IPC 搞定 parallel） ──
            elif msg_type == "batch_agents":
                agents_data = msg.get("data", {}).get("agents", [])
                batch_timeout = msg.get("data", {}).get("timeout", 120)
                # P4: 组整体墙也钳到下限 (脚本可能写 30s / 默认 120s 都短于
                # 单 agent 的合法耗时; 具体 max 与单任务墙的对齐在 parallel() 内)。
                # 2026-11-02: 同单 agent 路径一样走毫秒识别 + 钳制单一来源。
                batch_timeout = _normalize_agent_timeout(batch_timeout, batch_timeout)

                # 修⑥ (2026-11-04, P1-3): batch_agents 节点数上限
                # 防 LLM 脚本写 `for i in range(1000) { agent() }` 一次 IPC 塞
                # 1000 节点打爆池 + 429。超帽只截断到 batch_cap 并打 WARNING,
                # 不整批拒收 (宁截断不误杀, 剩余节点走 JS 侧 continue 语义)。
                _bcap = _exec_ctx.batch_cap()
                if _bcap > 0 and len(agents_data) > _bcap:
                    logger.warning(
                        "batch_agents %d 节点超 batch cap %d → 截断到 %d "
                        "(XIAOLEI_WF_BATCH_CAP 可调)",
                        len(agents_data), _bcap, _bcap,
                    )
                    agents_data = agents_data[:_bcap]

                from core.multi_agent_v2.orchestration.orchestrator import (
                    parallel as py_parallel,
                )

                tasks = []
                for i, a in enumerate(agents_data):
                    prompt = a.get("prompt", "")
                    opts = a.get("opts", {})
                    label = opts.get("label", prompt[:40])
                    tasks.append({
                        "prompt": prompt,
                        "label": label,
                        "model": opts.get("model"),
                        "subagent_type": opts.get("agentType") or opts.get("type"),
                        "timeout": opts.get("timeout", batch_timeout),
                    })

                results = await py_parallel(tasks, timeout=batch_timeout)

                # 2026-11-20 (方案动作 2): batch 质检失败节点登记（口径同单 agent）。
                # tasks 是截断后 (bcap) 的列表, zip(results, tasks) 按下标对齐;
                # batch 的 response 字典里没有 exit_reason/diagnostic（既有口径不动）,
                # 登记直接读 AgentResult 本体。
                try:
                    for _r, _t in zip(results, tasks):
                        if (_r is not None and not _r.success
                                and getattr(_r, "exit_reason", "") == "quality_check_failed"
                                and _r.agent_id):
                            self._qc_failed_nodes.append({
                                "sid": _r.agent_id,
                                "label": _t.get("label", ""),
                                "prompt": _t.get("prompt", ""),
                                "diagnostic": (getattr(_r, "diagnostic", "")
                                               or _r.error or ""),
                                # T1b (2026-11-30): 同单 agent 登记 — 回炉事实源。
                                "output": (str(getattr(_r, "output", "") or "")[:3000]),
                            })
                except Exception:
                    pass

                response_results = []
                for r in results:
                    response_results.append({
                        "success": r.success,
                        "output": r.output,
                        "error": r.error,
                        # AgentResult.__bool__ == success → 失败时 `if r` 为假会丢 agentId
                        "executionTime": round(r.execution_time, 2) if r is not None else 0.0,
                        "agentId": r.agent_id if r is not None else "",
                    })

                await stdin_queue.put({"id": msg_id, "result": response_results})

                # ponytail: drain stdout queue after parallel batch completes
                try:
                    from core.multi_agent_v2.agents.subagent.spawn import (
                        _drain_print_queue,
                    )
                    await _drain_print_queue()
                except Exception:
                    pass

            # ── workflow: 嵌套子 Workflow ────────────────────────
            elif msg_type == "workflow":
                data = msg.get("data", {})
                name_or_ref = data.get("nameOrRef")
                wf_args = data.get("args", {})

                print(f"    \033[35m▸ Workflow 嵌套: {name_or_ref}\033[0m")

                # 递归深度限制（先于文件查找，避免误报 "not found"）
                if self._depth >= 5:
                    await stdin_queue.put({
                        "id": msg_id,
                        "error": f"Workflow nesting depth exceeded (max 5, current {self._depth})",
                    })
                    return

                # 解析 workflow 来源
                if isinstance(name_or_ref, str):
                    script = self._resolve_workflow_by_name(name_or_ref)
                elif isinstance(name_or_ref, dict) and "scriptPath" in name_or_ref:
                    sp = name_or_ref["scriptPath"]
                    if not os.path.isfile(sp):
                        raise FileNotFoundError(f"Workflow script not found: {sp}")
                    with open(sp, "r", encoding="utf-8") as f:
                        script = f.read()
                else:
                    await stdin_queue.put({
                        "id": msg_id,
                        "error": f"Invalid workflow reference: {name_or_ref}",
                    })
                    return

                # 递归执行子 workflow（传入 args）
                # 保存父 workflow 状态
                parent_phase = self._phase_records
                parent_current_phase = self._current_phase
                parent_log = self._log_buffer
                parent_count = self._agent_count
                parent_models = self._model_records
                # ponytail: 临时替换 _ipc_tasks 为空集，防子 workflow cleanup 误杀父任务
                parent_ipc_tasks = self._ipc_tasks
                self._ipc_tasks = set()
                # 深度递增（嵌套时 +1，子流程结束恢复）
                self._depth += 1

                sub_result = await self.run(script, args=wf_args)
                self._depth -= 1
                
                # 保存子 workflow 结果
                sub_phase = self._phase_records
                sub_log = self._log_buffer
                sub_count = self._agent_count
                sub_models = self._model_records
                
                # 恢复父 workflow 状态并合并子结果
                self._phase_records = parent_phase + sub_phase
                self._current_phase = parent_current_phase
                self._log_buffer = parent_log + sub_log
                self._agent_count = parent_count + sub_count
                self._model_records = {**parent_models, **sub_models}
                self._ipc_tasks = parent_ipc_tasks

                response = {
                    "id": msg_id,
                    "result": {
                        "success": sub_result.success,
                        "output": sub_result.output,
                        "error": sub_result.error,
                    },
                }
                await stdin_queue.put(response)

            # ── phase: 标记阶段 ──────────────────────────────────
            elif msg_type == "phase":
                title = msg.get("data", "")
                self._current_phase = title
                self._phase_records.append(
                    PhaseRecord(title=title, detail="", agent_calls=0, elapsed=0.0)
                )
                await stdin_queue.put({"id": msg_id, "result": "ok"})

            # ── log: 输出日志 ────────────────────────────────────
            elif msg_type == "log":
                msg_str = msg.get("data", "")
                self._log_buffer.append({"ts": time.time(), "msg": msg_str})
                await stdin_queue.put({"id": msg_id, "result": "ok"})

            # ── budget: token 消耗汇报 ────────────────────────────
            elif msg_type == "budget_report":
                spent_data = msg.get("data", {})
                # 更新全局 budget tracker（如果存在）
                from core.multi_agent_v2.orchestration.orchestrator import (
                    get_budget,
                )
                bt = get_budget()
                amount = spent_data.get("amount", 0)
                model = spent_data.get("model", "default")
                if bt:
                    bt.spend(amount, label=model)
                await stdin_queue.put({"id": msg_id, "result": "ok"})

            else:
                await stdin_queue.put({
                    "id": msg_id,
                    "result": {"error": f"Unknown type: {msg_type}"},
                })

        except Exception as e:
            import traceback
            await stdin_queue.put({
                "id": msg_id,
                "error": str(e),
                "stack": traceback.format_exc(),
            })

    # ═══════════════════════════════════════════════════════════════
    # Node.js 桥接脚本生成
    # ═══════════════════════════════════════════════════════════════

    def _generate_node_bridge(self, temp_dir: str, budget_total: int = 1_000_000, args_json: str = "undefined") -> str:
        """生成 Node.js 桥接脚本（ESM 模块）

        Args:
            temp_dir: 临时目录路径
            budget_total: 预算上限
            args_json: 传入的 args JSON 字符串或 "undefined"
        """
        js_budget = "null" if budget_total is None else str(budget_total)
        js_upstream_snippet = _upstream_sanitize_js()
        return f'''import {{ fileURLToPath }} from 'url';
import {{ dirname, join }} from 'path';
import {{ writeFile }} from 'fs/promises';
import {{ readFileSync }} from 'fs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);

const TEMP_DIR = "{temp_dir.replace(chr(92), chr(92)*2)}";
const RESULT_FILE = join(TEMP_DIR, 'result.json');

// ============================================
// IPC 层 — __IPC__: 协议
// ============================================

let msgId = 0;
const pending = new Map();

function send(type, data) {{
    const id = ++msgId;
    const p = new Promise((resolve, reject) => {{
        pending.set(id, {{ resolve, reject }});
    }});
    const line = `__IPC__:${{JSON.stringify({{ id, type, data }})}}\\n`;
    process.stdout.write(line);
    return p;
}}

function handleResponse(msg) {{
    const id = msg.id;
    const h = pending.get(id);
    if (!h) return;
    pending.delete(id);
    if (msg.error) {{
        h.reject(new Error(msg.error));
    }} else {{
        h.resolve(msg.result);
    }}
}}

let _inputBuffer = '';
process.stdin.on('data', data => {{
    _inputBuffer += data.toString();
    const lines = _inputBuffer.split('\\n');
    _inputBuffer = lines.pop() || '';
    for (const line of lines) {{
        const trimmed = line.trim();
        if (!trimmed) continue;
        try {{
            if (trimmed.startsWith('__IPC__:')) {{
                const msg = JSON.parse(trimmed.substring(8));
                handleResponse(msg);
            }}
        }} catch (e) {{
            console.error('[Bridge] IPC parse error:', e);
        }}
    }}
}});

// ============================================
// Claude Code 兼容的原语
// ============================================

let currentPhase = null;
const phaseRecords = [];
const logs = [];

// 工作流上下文寄存器（由 JS 脚本设置）
globalThis._globalTask = '';
globalThis._prevResults = {{}};
globalThis._agentCount = 0;
globalThis._agentCalls = [];  // 跟踪每个 agent 调用用于协作图
// 2026-11-03 (run 1793691332 现场): 脚本忘了写 return → output=undefined →
// CLI 只打「编排完成但无结果」，而两个节点其实都干完了、文件也都在目标路径。
// 这里按节点攒一份输出文本，顶层为空时自动汇总成结果（不是"失败"）。
globalThis._nodeOutputs = [];
globalThis._dagEdges = [];    // 跟踪 DAG 边用于协作图
globalThis._dagFailures = []; // DAG 节点失败记录（供顶层 success 判定）
globalThis._retryEvents = []; // 重试/重规划事件
globalThis._compressionWarnings = []; // 上下文压缩事件

// 上游摘要净化（2026-11-05，批 4 修⑪）—— 见 core/multi_agent_v2/workflow/js_upstream.js
{js_upstream_snippet}

// ── Budget 追踪（支持多模型） ──
let _budgetSpent = 0;
const _budgetModelSpent = {{}};

const budget = {{
    total: {js_budget},
    spent() {{
        return _budgetSpent;
    }},
    remaining() {{
        if (this.total === null) return Infinity;
        return Math.max(0, this.total - _budgetSpent);
    }},
    modelSpent: _budgetModelSpent,
    /** 汇报 token 消耗给 Python 端（全局 budget 同步） */
    async report(amount, model = 'default') {{
        _budgetSpent += amount;
        _budgetModelSpent[model] = (_budgetModelSpent[model] || 0) + amount;
        await send('budget_report', {{ amount, model }}).catch(() => {{}});
    }},
}};
globalThis.budget = budget;

// ── args: 外部传入的参数 ──
globalThis.args = {args_json};

// ── phase() ──
globalThis.phase = async function(title) {{
    currentPhase = title;
    phaseRecords.push({{ title, start: Date.now() }});
    console.log(`[Phase] === ${{title}} ===`);
    await send('phase', title);
}};

// ── log() ──
globalThis.log = async function(msg) {{
    logs.push({{ ts: Date.now(), msg }});
    console.log(`[Log] ${{msg}}`);
    await send('log', msg);
}};

// ── agent() — 调用子 Agent（支持多模型路由、Resume 缓存） ──
globalThis.agent = async function(prompt, opts = {{}}) {{
    const label = opts.label || `Agent #${{++globalThis._agentCount}}`;
    const startTime = Date.now();
    const callIdx = globalThis._agentCalls.length;
    globalThis._agentCalls.push({{label, prompt: ''+(prompt||'').substring(0,80), status: 'running', startTime, phase: currentPhase}});
    console.log(`[Agent] ${{label}}${{opts.model ? ' [' + opts.model + ']' : ''}}: ${{String(prompt).substr(0, 100)}}`);

    // 自动注入工作流上下文
    const wfCtx = {{
        globalTask: globalThis._globalTask || '',
        currentPhase: currentPhase || '',
        previousPhaseResults: globalThis._prevResults || {{}},
        agentIndex: globalThis._agentCount,
    }};
    // $dag 上游依赖产物（由 $dag 在 node.task 前注入到 _dagUpstreamCtx），
    // 让下游/集成节点知晓上游已交付的文件与内容。
    const dagUp = globalThis._dagUpstreamCtx;
    if (dagUp && typeof dagUp === 'object' && Object.keys(dagUp).length) {{
        wfCtx.dagUpstream = dagUp;
    }}
    const enhancedOpts = {{...opts, _workflowContext: wfCtx}};

    let result;
    try {{
        result = await send('agent', {{ prompt, opts: enhancedOpts }});
    }} catch (e) {{
        const call = globalThis._agentCalls[callIdx];
        call.status = 'failed';
        call.endTime = Date.now();
        call.duration = call.endTime - startTime;
        call.error = e.message;
        globalThis._retryEvents.push({{label, type: 'fail', time: Date.now()}});
        throw e;
    }}
    // ponytail: error grading — success=False always fails the workflow
    if (!result.success) {{
        const call = globalThis._agentCalls[callIdx];
        const _base = result.error || result.diagnostic || result.exit_reason || 'agent failed';
        const _partial = (typeof result.output === 'string' ? result.output.trim() : '');
        call.status = 'failed';
        call.endTime = Date.now();
        call.duration = call.endTime - startTime;
        call.error = _partial ? `${{_base}}\n${{_partial}}` : _base;
        globalThis._retryEvents.push({{label, type: 'fail', time: Date.now()}});
        // 2026-10-27: 失败但 harness 给了机械交代 (读过/写过哪些文件) → 不中止
        // 整条编排。旧行为一律 throw, 单 agent 编排最终只剩
        // "编排完成但无结果: Error: agent failed" —— 用户连"它读过什么"都看不到
        // (真机 session ex_191cd1df / 69229af4 同款)。机械交代自带"不是模型结论"
        // 标注, call.status 仍记 failed, 面板照样能看到失败。
        if (_partial && result.metadata && result.metadata.mechanical_fallback) {{
            console.log(`[Agent] ${{label}}: 失败, 已用机械交代兜底 (${{_partial.length}} 字符)`);
            globalThis._compressionWarnings.push({{label, type: 'mechanical_fallback', detail: _base}});
            return _partial;
        }}
        throw new Error(_partial ? `${{_base}}\n\n${{_partial}}` : _base);
    }}
    // non-fatal diagnostic on success: log but return output
    if (result.exit_reason && result.exit_reason !== 'plan_completed' && result.exit_reason !== 'completed_with_answer') {{
        console.log(`[Agent] ${{label}}: succeeded with ${{result.exit_reason}}`);
    }}

    const call = globalThis._agentCalls[callIdx];
    call.status = 'done';
    call.endTime = Date.now();
    call.duration = call.endTime - startTime;
    call.model = opts.model || 'default';
    call.executionTime = result.executionTime || 0;
    if (result.metadata) {{
        call.metadata = result.metadata;
        if (result.metadata.truncated) {{
            globalThis._compressionWarnings.push({{label, type: 'truncation', detail: result.metadata.truncationDetail || '输出被截断'}});
        }}
    }}

    // Schema 解析
    if (opts.schema && result.output) {{
        try {{
            if (typeof result.output === 'string') {{
                result.output = JSON.parse(result.output);
            }}
        }} catch (e) {{
            console.warn('[Agent] Schema parse failed:', e.message);
        }}
    }}

    const _out = result.output;
    // 2026-11-03: 攒一份节点输出，供「脚本忘写 return」时自动汇总（截断防 payload 膨胀）。
    try {{
        const _text = typeof result.output === 'string'
            ? result.output
            : (result.output == null ? '' : JSON.stringify(result.output));
        if (_text && _text.trim()) {{
            globalThis._nodeOutputs.push({{ label: label, text: _text.trim().substring(0, 4000) }});
        }}
    }} catch (e) {{}}
    if (opts.fullResult) {{
        if (_out == null) result.output = "";
        return result;
    }}
    if (_out == null) return "";
    return _out;
}};

// ── batchAgents() — 批量并行执行 Agent（一次 IPC 搞定 parallel） ──
globalThis.batchAgents = async function(agentSpecs, timeout = 120) {{
    console.log(`[BatchAgents] Starting ${{agentSpecs.length}} agents...`);
    const result = await send('batch_agents', {{ agents: agentSpecs, timeout }});
    return result;
}};

// ── parallel() — 并行执行（有屏障） ──
globalThis.parallel = async function(thunks) {{
    console.log(`[Parallel] Starting ${{thunks.length}} tasks...`);
    const settled = await Promise.allSettled(
        thunks.map(t => {{
            try {{
                const r = typeof t === 'function' ? t() : t;
                return r instanceof Promise ? r : Promise.resolve(r);
            }} catch (e) {{
                return Promise.reject(e);
            }}
        }})
    );
    console.log(`[Parallel] ${{settled.length}} tasks completed`);
    return settled.map(r => {{
        if (r.status === 'rejected') return null;
        return r.value ?? null;
    }});
}};

// ── $dag() — 声明式 DAG 图编排 ──
globalThis.$dag = async function(nodes) {{
    const names = Object.keys(nodes);
    const graph = {{}};
    for (const name of names) {{
        const spec = nodes[name];
        if (typeof spec === 'function') {{
            graph[name] = {{ deps: [], task: spec, status: 'pending', label: spec.label || name }};
        }} else {{
            const dependsRaw = spec.depends ?? spec.deps;
            const deps = Array.isArray(dependsRaw) ? dependsRaw :
                         (dependsRaw ? [dependsRaw] : []);
            graph[name] = {{ deps, task: spec.task, status: 'pending', label: spec.label || name }};
            for (const dep of deps) {{
                globalThis._dagEdges.push({{ from: dep, to: name }});
            }}
        }}
    }}
    // 节点值必须是可调用 task —— 把 run/deps 当成 task/depends 是 LLM 常见笔误，
    // 旧实现要等节点跑起来才 TypeError（还被 catch 成 failed → 下游静默 skip）。
    for (const name of names) {{
        if (typeof graph[name].task !== 'function') {{
            throw new Error(`$dag: node "${{name}}" 没有可调用的 task —— 对象形态必须写成 {{ task: () => ..., depends: [...] }}（不是 run/deps）`);
        }}
    }}
    const inDegree = {{}}, adj = {{}};
    for (const n of names) {{ inDegree[n] = 0; adj[n] = []; }}
    for (const [name, node] of Object.entries(graph)) {{
        for (const dep of node.deps) {{
            if (!graph[dep]) {{
                throw new Error(`$dag: unknown dependency "${{dep}}" (node "${{name}}" — 该节点名未在本 DAG 中定义，请检查 LLM 生成的 DAG 依赖名是否正确`);
            }}
            adj[dep] = adj[dep] || []; adj[dep].push(name); inDegree[name]++;
        }}
    }}
    const results = {{}};
    const settled = s => s === 'done' || s === 'failed' || s === 'skipped';
    // 2026-11-05 (批 4 修⑭): 协作图登记。真 agent() 节点在起跑时 agent() 自己会
    // push 一条记录, 所以这里只在「跑完之后仍查不到该 label」时补一条 —— 覆盖
    // 脚本里直接写 task 函数的普通节点(它们以前不会出现在 agent_graph 里)。
    // 现场 run 1793803589: 6 节点脚本跑完快照只有 5 条, 集成节点凭空消失。
    const _nodeKnown = (name, label) => globalThis._agentCalls.some(
        n => n && (n.label === label || n.label === name));
    const _registerNode = (name, label, status, extra) => {{
        try {{
            if (_nodeKnown(name, label)) return;
            globalThis._agentCalls.push(Object.assign({{
                label: label,
                prompt: '',
                status: status,
                startTime: Date.now(),
                endTime: Date.now(),
                duration: 0,
                phase: currentPhase,
            }}, extra || {{}}));
        }} catch (e) {{}}
    }};
    let ready = names.filter(n => inDegree[n] === 0);
    while (ready.length > 0) {{
        await Promise.allSettled(ready.map(async (name) => {{
            const node = graph[name];
            // 上游 failed/skipped → 本节点跳过。跳过必须算"已定局"，否则下游会永远
            // 停在 pending、静默从 results 里消失（一个节点失败吞掉整棵下游子树）。
            if (node.deps.some(d => graph[d].status === 'failed' || graph[d].status === 'skipped')) {{
                node.status = 'skipped';
                results[name] = null;
                // 2026-11-05 (批 4 修⑭): 跳过也要登记进协作图, 否则节点凭空消失 ——
                // 现场 run 1793803589 脚本 6 个节点, 快照 agent_graph 只有 5 个,
                // 集成节点 chess_index 压根看不到, 用户以为脚本只写了 5 个。
                try {{
                    const _skippedDeps = node.deps.filter(
                        d => graph[d].status === 'failed' || graph[d].status === 'skipped');
                    _registerNode(name, node.label || name, 'skipped', {{
                        skipReason: '上游未完成: ' + _skippedDeps.join(', '),
                    }});
                }} catch (e) {{}}
                return;
            }}
            const ctx = {{}};
            for (const dep of node.deps) {{
                // 上游摘要净化 (2026-11-05, 批 4 修⑪): 剥掉「任务已完成，无需进一步操作 ✅」
                // 这类收尾语 + 加抬头 —— 现场 run 1793803589 两个节点把这句当成自己的
                // 完成信号, 一个读完设计就收工、一个反复 ls 三轮后放弃。
                // 2026-11-23: 防御性处理 —— 上游返回 null/undefined/数组/非字符串时
                // 不让 Object.entries 或 _upstreamSummary 抛 TypeError(not iterable)。
                let _up = null;
                try {{ _up = globalThis._upstreamSummary(results[dep]); }} catch (e) {{ _up = null; }}
                if (_up === null || _up === undefined) _up = '';
                if (Array.isArray(_up)) _up = _up.filter(x => x != null).map(x => String(x)).join('\\n');
                if (typeof _up !== 'string') _up = String(_up || '');
                ctx[dep] = _up;
                // ctx 别名兜底 (2026-11-01): LLM 常把 label 写进下游 ctx 引用，
                // 建图时收集每个节点的 label，这里同时写入 key + label 两套键。
                const nodeLabel = graph[dep].label;
                if (nodeLabel && nodeLabel !== dep) ctx[nodeLabel] = ctx[dep];
            }}
            // $dag 上游依赖产物：在 node.task 起跑前注入到 _dagUpstreamCtx，
            // 供 agent() 读取并写入下游 prompt（2026-11-13，集成节点修）。
            // P0-1 (2026-11-21): 结构化条目转格式给 Python 端消费。
            const structuredCtx = {{}};
            try {{
                for (const [k, v] of Object.entries(ctx)) {{
                    structuredCtx[k] = (typeof v === 'string' && v.trim()) ? v : (v == null ? '' : String(v));
                }}
            }} catch (e) {{
                console.warn('[DAG] structuredCtx build failed:', String(e).substring(0, 200));
            }}
            globalThis._dagUpstreamCtx = structuredCtx;
            try {{
                results[name] = await node.task(ctx);
                graph[name].status = 'done';
                // 普通任务节点(非 agent())也登记成 done, 否则计数会写「0 完成」
                // 而实际上好几个节点跑成了 —— 只有失败/跳过登记会骗人。
                _registerNode(name, node.label || name, 'done');
            }} catch (e) {{
                graph[name].status = 'failed'; results[name] = null;
                // 2026-11-05 (批 4 修⑭): 节点失败也要在协作图里看得见 —— 真 agent()
                // 节点失败时 agent() 自己会登记一条 failed, 这里只给「task 直接抛错 /
                // 非 agent 节点」补一条, 避免重复计数（顶层 _failedLabels 靠它算）。
                try {{
                    _registerNode(name, node.label || name, 'failed', {{
                        error: String(e).substring(0, 200),
                    }});
                }} catch (_e2) {{}}
                console.warn('[DAG] "' + name + '" failed:', String(e).substring(0, 200));
            }} finally {{
                delete globalThis._dagUpstreamCtx;
            }}
        }}));
        ready = names.filter(n => graph[n].status === 'pending' &&
            graph[n].deps.every(d => settled(graph[d].status)));
    }}
    // 拓扑收敛检查: 还剩 pending = 环（跳过已传播，别的原因到不了这里）。旧实现
    // 直接 return {{}}，用户只看到"编排完成但无结果"，不知道有几个节点根本没跑。
    const stuck = names.filter(n => graph[n].status === 'pending');
    if (stuck.length) {{
        const detail = stuck.map(n => `${{n}} <- [${{graph[n].deps.join(', ')}}]`).join('; ');
        throw new Error(`$dag: 检测到循环依赖，${{stuck.length}} 个节点永远无法就绪: ${{detail}} —— 请检查 depends 是否绕回自身或上游`);
    }}
    const failed = names.filter(n => graph[n].status === 'failed');
    const skipped = names.filter(n => graph[n].status === 'skipped');
    if (failed.length || skipped.length) {{
        const done = names.length - failed.length - skipped.length;
        console.warn(`[DAG] 未全部完成: ${{done}}/${{names.length}} done; ` +
            `failed=[${{failed.join(', ')}}] skipped=[${{skipped.join(', ')}}]`);
    }}
    return results;
}};

// ── pipeline() — 无屏障流水线 ──
globalThis.pipeline = async function(items, ...stages) {{
    console.log(`[Pipeline] Processing ${{items.length}} items through ${{stages.length}} stages...`);

    const results = await Promise.all(
        items.map(async (item, index) => {{
            let current = item;
            try {{
                for (const stage of stages) {{
                    current = await (typeof stage === 'function' ? stage(current, item, index) : stage);
                }}
                return current;
            }} catch (e) {{
                console.error(`[Pipeline] Item error (index=${{index}}):`, e);
                return null;
            }}
        }})
    );

    console.log(`[Pipeline] All items completed`);
    return results;
}};

// ── workflow() — 嵌套子 Workflow ──
globalThis.workflow = async function(nameOrRef, args = {{}}) {{
    const nameStr = typeof nameOrRef === 'string' ? nameOrRef : nameOrRef.scriptPath || '';
    console.log(`[Workflow] Starting sub-workflow: ${{nameStr}}`);
    const result = await send('workflow', {{ nameOrRef, args }});
    // 只在真失败时抛；success=true 也可能带 advisory error（如"成功但无返回结果"），
    // 那是给上层展示的诊断，不该把父编排打断成失败。
    if (result.error && result.success !== true) throw new Error(result.error);
    if (result.output && typeof result.output === 'string') {{
        try {{ return JSON.parse(result.output); }} catch (e) {{ return result.output; }}
    }}
    return result.output;
}};

// ============================================
// 主入口
// ============================================

async function main() {{
    const scriptPath = process.argv[2];
    console.log('[Bridge] Loading workflow:', scriptPath);

    try {{
        // fail-fast 入口检测（2026-10-25 R2 实证根因）: ESM 是 import 即执行顶层语句,
        // 旧实现在 import 之后才查 default/run() —— 无入口的脚本会先烧完顶层 agent 调用
        // （实测 60.5s 白烧 2 次 LLM）才报错。按源码文本预检, 缺入口直接拒跑。
        const scriptSource = readFileSync(scriptPath.replace(/\\\\/g, '/'), 'utf-8');
        const hasEntry = /export\\s+default\\b/.test(scriptSource)
            || /export\\s+(async\\s+)?function\\s+run\\b/.test(scriptSource)
            || /export\\s+(?:const|let|var)\\s+run\\b/.test(scriptSource)
            || /export\\s*\\{{[^}}]*\\brun\\b/.test(scriptSource);
        if (!hasEntry) {{
            throw new Error('Workflow 脚本缺入口: 需要 export default async function() 或 export function run()（逻辑包进函数体, 顶层 return 非法）');
        }}

        const module = await import('file://' + scriptPath.replace(/\\\\/g, '/'));
        const meta = module.meta || {{ name: 'unnamed', description: '' }};

        console.log('[Bridge] Meta:', meta.name);

        let output;
        if (typeof module.default === 'function') {{
            console.log('[Bridge] Running default export...');
            output = await module.default();
        }} else if (typeof module.run === 'function') {{
            console.log('[Bridge] Running module.run()...');
            output = await module.run();
        }} else {{
            throw new Error('No default export or run() function');
        }}

        phaseRecords.forEach(pr => {{ if (!pr.end) pr.end = Date.now(); }});

        // 成功路径也可能"没有任何返回结果": default() 返回 undefined（典型 `return ctx["集成"]`
        // 取到 undefined）, JSON.stringify 会把 output 字段整段丢掉 → Python 侧 output=None,
        // 上层只能报"编排完成但无结果", 用户完全看不到原因。
        const _isEmptyOutput = v => v === undefined || v === null
            || (typeof v === 'string' && v.trim() === '')
            || (Array.isArray(v) && v.length === 0)
            || (typeof v === 'object' && !Array.isArray(v) && Object.keys(v).length === 0);
        const _allNodes = globalThis._agentCalls;
        const _failedLabels = _allNodes.filter(n => n.status === 'failed').map(n => n.label);
        const _runningLabels = _allNodes.filter(n => n.status === 'running').map(n => n.label);
        // 2026-11-05 (批 4 修⑭): skipped 节点现在也进 _agentCalls（用于协作图可见），
        // 所以完成数要把它减掉，否则「3 完成 / 2 失败」会算成「4 完成」骗人。
        const _skippedLabels = _allNodes.filter(n => n.status === 'skipped').map(n => n.label);
        const _doneCount = _allNodes.length - _failedLabels.length - _runningLabels.length - _skippedLabels.length;
        // 有节点失败/未收尾/被跳过 → 顶层不能报 success（2026-10-31 Super Mario run 1793454431:
        // 6 个节点 5 个失败, 脚本 return 了非空文本 → success=true, 用户看到"编排完成"）。
        // 部分交付仍保留在 output / partial 里, 但结论必须是失败, 否则上层无法区分。
        const _partialFailed = _failedLabels.length > 0 || _runningLabels.length > 0
            || _skippedLabels.length > 0;
        let emptyOutputError;
        let partialError;
        if (_isEmptyOutput(output)) {{
            // 2026-11-03 (run 1793691332): 脚本忘了写 return，但节点全都干完了
            // （文件也在目标路径）—— 只打「编排完成但无结果」，用户以为整条白跑。
            // 有节点输出就自动汇总成结果；一个节点输出都没有才保留可诊断错误。
            const _nodeOuts = (globalThis._nodeOutputs || []).filter(o => o.text && o.text.trim());
            if (_nodeOuts.length) {{
                output = _nodeOuts.map(o => '### ' + o.label + '\\n\\n' + o.text).join('\\n\\n');
                emptyOutputError = '脚本没有 return 汇总结果，已按节点自动汇总 ' + _nodeOuts.length + ' 份输出（建议脚本末尾 return 一个汇总对象，例如 return {{ a, b }}）';
            }} else {{
                const parts = ['编排正常结束但没有任何返回结果（return 值为 undefined/null/空）'];
                if (_allNodes.length) parts.push('agent ' + _allNodes.length + ' 个: ' + _doneCount + ' 完成 / ' + _failedLabels.length + ' 失败 / ' + _runningLabels.length + ' 未收尾');
                if (_failedLabels.length) parts.push('失败: ' + _failedLabels.slice(0, 5).join(', '));
                if (_runningLabels.length) parts.push('未收尾: ' + _runningLabels.slice(0, 5).join(', '));
                parts.push('常见原因: return 取了不存在的 ctx 键（如 ctx["<label>"] 而节点 key 是别的名字）, 或 $dag 上游失败导致下游被跳过');
                emptyOutputError = parts.join(' · ');
            }}
        }}
        if (_partialFailed) {{
            const parts = ['编排部分失败'];
            if (_allNodes.length) parts.push(`agent ${{_allNodes.length}} 个: ${{_doneCount}} 完成 / ${{_failedLabels.length}} 失败 / ${{_runningLabels.length}} 未收尾` + (_skippedLabels.length ? ` / ${{_skippedLabels.length}} 未执行` : ''));
            if (_failedLabels.length) parts.push(`失败: ${{_failedLabels.slice(0, 5).join(', ')}}`);
            if (_runningLabels.length) parts.push(`未收尾: ${{_runningLabels.slice(0, 5).join(', ')}}`);
            if (_skippedLabels.length) parts.push(`未执行(上游失败): ${{_skippedLabels.slice(0, 5).join(', ')}}`);
            parts.push('已完成节点的结果仍保留在 output 中');
            partialError = parts.join(' · ');
        }}
        // advisory error：保留 success: true，只在 error 栏说清楚；实则失败则改为 false
        const resultSuccess = _partialFailed ? false : true;
        const resultError = [partialError, emptyOutputError].filter(Boolean).join(' · ') || undefined;
        if (resultError) console.warn('[Bridge] ' + resultError);

        const resultPayload = {{
            success: resultSuccess,
            output: output,
            error: resultError,
            partial: _partialFailed ? {{
                failed: _failedLabels,
                unfinished: _runningLabels,
                skipped: _skippedLabels,
                total: _allNodes.length,
                completed: _doneCount,
            }} : undefined,
            meta: meta,
            phaseRecords: phaseRecords,
            logs: logs,
            agentCount: globalThis._agentCalls.length,
            agentGraph: {{
                nodes: globalThis._agentCalls,
                edges: globalThis._dagEdges,
            }},
            budget: {{
                total: budget.total,
                spent: _budgetSpent,
                modelSpent: _budgetModelSpent,
            }},
        }};

        // 2026-11-01: 顶层 output 兜底 —— 把 undefined 转成空字符串，
        // 防 JSON.stringify 把整段 output 键丢掉（典型 return ctx["集成"] 取到 undefined）。
        if (resultPayload.output === undefined) resultPayload.output = "";
        await writeFile(RESULT_FILE, JSON.stringify(resultPayload, null, 2));
        console.log('[Bridge] Done!');
    }} catch (e) {{
        console.error('[Bridge] Error:', e);
        // 失败也回传已收集的 partial 轨迹（agentGraph/phases/logs）——
        // 2026-10-25 cc-haha 只读画布需求：终态快照要看清"失败时哪些节点已完成"。
        // module/meta 在 import 前失败时未定义 → 兜底；未闭合 phase 就地收口。
        const partialMeta = (typeof module !== "undefined" && module && module.meta)
            || {{ name: "unknown", description: "" }};
        phaseRecords.forEach(pr => {{ if (!pr.end) pr.end = Date.now(); }});
        await writeFile(RESULT_FILE, JSON.stringify({{
            success: false,
            error: String(e),
            stack: e.stack,
            meta: partialMeta,
            phaseRecords,
            logs,
            agentCount: globalThis._agentCalls.length,
            agentGraph: {{
                nodes: globalThis._agentCalls,
                edges: globalThis._dagEdges,
            }},
        }}, null, 2));
    }}
}}

main().finally(() => process.stdin?.destroy());
'''

    # ═══════════════════════════════════════════════════════════════
    # 结果构建
    # ═══════════════════════════════════════════════════════════════

    def _build_workflow_result(
        self,
        data: Dict[str, Any],
        start: float,
        end: float,
        meta_overrides: Optional[Dict],
    ) -> WorkflowResult:
        """构建标准 WorkflowResult"""
        meta_data = data.get("meta", {})
        if meta_overrides:
            meta_data.update(meta_overrides)

        meta = Meta(
            name=meta_data.get("name", "unnamed"),
            description=meta_data.get("description", ""),
            phases=meta_data.get("phases", []),
        )

        phase_records = []
        for pr in data.get("phaseRecords", []):
            title = pr.get("title", "")
            python_pr = next((p for p in self._phase_records if p.title == title), None)
            # Python 侧没记（纯 bridge 路径）→ 用桥侧 phaseRecords 的 ms 时间戳算（2026-10-25
            # 快照 phases[].elapsed 恒 0 的根因; bridge catch 块已保证失败路径也收口 end）
            ms = (pr.get("end") or 0) - (pr.get("start") or 0)
            phase_records.append(
                PhaseRecord(
                    title=title,
                    detail="",
                    agent_calls=python_pr.agent_calls if python_pr else 0,
                    elapsed=ms / 1000.0 if ms > 0 else (python_pr.elapsed if python_pr else 0.0),
                )
            )

        return WorkflowResult(
            success=data.get("success", False),
            output=data.get("output"),
            error=data.get("error"),
            elapsed=end - start,
            label=meta.name,
            phases=phase_records,
            agent_graph=data.get("agentGraph"),
            metadata={
                "budget": data.get("budget", {}),
                "agent_count": data.get("agentCount", 0),
                "partial": data.get("partial"),
                "cache_stats": self.cache_stats(),
                "model_records": dict(self._model_records),
            },
        )


# 便捷函数

def _workflow_runs_dir() -> "Path":
    """JS 编排运行快照目录 state_dir()/workflow_runs/。

    state_dir 每次调用懒解析（同 session_adapter 步库先例, 测试 XIAOLEI_STATE_DIR
    即时生效, 勿在 import 期固化）。不走 data_path —— 未迁移时它可能回落 legacy
    旧位, 落盘增强件只认状态目录单一口径。
    """
    from core.paths import state_dir

    return state_dir() / "workflow_runs"


def _safe_run_name(label: str, max_len: int = 40) -> str:
    """run 文件名安全化: 非 [\\w.-] 一律 _ (防路径穿越/各平台非法字符)。"""
    import re

    s = re.sub(r"[^\w.-]", "_", (label or "unnamed").strip() or "unnamed")
    return s[:max_len] or "unnamed"


def _safe_bot_key(bot: str) -> str:
    """bot 目录名安全化（B1, 2026-10-30）: 同 _safe_run_name 口径。

    空串 → 小雷（内置桶）。非空 → 清洗后作为子目录名。
    """
    import re

    s = re.sub(r"[^\w.-]", "_", (bot or "").strip())
    return s or "小雷"


def _current_bot_workspace_dir() -> str:
    """B1b 2026-10-30（遗留项 1）: 懒读 env，取「本会话 bot 的 JS 工作区目录」绝对路径。

    读 `XIAOLEI_SESSION_BOT`（execute_python 子进程由 tool_executor 注入）；空 → 小雷桶。
    目录：~/.xiaolei/workflows/{bot_key}/。

    回滚开关：`XIAOLEI_WF_BOT_DIR=0` → 返回 ""（调用方跳过 bot 目录，恢复旧行为）。
    调用方在生成期/执行期调用（勿 import 期固化，与 _resolve_workflow_by_name 同口径）。
    """
    if os.environ.get("XIAOLEI_WF_BOT_DIR", "1") == "0":
        return ""
    bot = os.environ.get("XIAOLEI_SESSION_BOT", "")
    return os.path.join(
        os.path.expanduser("~"), ".xiaolei", "workflows", _safe_bot_key(bot)
    )


def persist_workflow_run(wr: WorkflowResult, script: str = "",
                         user_id: str = "", session_id: str = "",
                         bot: str = "") -> Optional[str]:
    """把一次 JS 编排运行落盘（2026-10-25, UI cc-haha 只读画布数据源）。

    ① 全量快照 → state_dir()/workflow_runs/{bot_key}/{ts}_{label}.json
       （B1 2026-10-30: 按 bot 分工作区子目录, 空 bot = 小雷/）:
       {ts, label, success, error, elapsed, agent_count, script, agent_graph,
        phases, model_records, budget, session_id, bot}。agent_graph = Node 桥
        收集的真实执行轨迹 (nodes=agent() 调用 {label,prompt,status,耗时,phase,model},
        edges=$dag 依赖), 不解析 JS 文本 —— 前端拿到即渲染。
    ② user_id 非空时补一行账本（role=tool, tool=js_workflow, tool_args 指快照路径）,
       CLI/UI 按会话可搜到这次运行。
    ①② 均静默失败——落盘是增强, 绝不阻塞 workflow 主流程。返回 json 路径（失败 None）。
    """
    import time as _time
    from datetime import datetime

    try:
        base = _workflow_runs_dir()
        d = base / _safe_bot_key(bot)
        d.mkdir(parents=True, exist_ok=True)
        ts = int(_time.time())
        name = f"{ts}_{_safe_run_name(wr.label)}.json"
        p = d / name
        payload = {
            "ts": ts,
            "ts_iso": datetime.now().isoformat(timespec="seconds"),
            "label": wr.label,
            "success": bool(wr.success),
            "error": wr.error or "",
            "elapsed": round(float(wr.elapsed or 0.0), 2),
            "agent_count": int((wr.metadata or {}).get("agent_count") or 0),
            "script": script,
            "agent_graph": wr.agent_graph or {},
            "partial": (wr.metadata or {}).get("partial"),
            "phases": [
                {"title": pr.title, "detail": pr.detail,
                 "agent_calls": pr.agent_calls, "elapsed": round(pr.elapsed, 2)}
                for pr in (wr.phases or [])
            ],
            "model_records": (wr.metadata or {}).get("model_records") or {},
            "budget": (wr.metadata or {}).get("budget") or {},
            "session_id": session_id or "",
            "bot": bot or "",  # B1 2026-10-30: 归属 bot（空=小雷桶）
        }
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        return None
    if user_id:
        try:
            from core.memory.conversation_ledger import append_entry

            append_entry(
                user_id=user_id,
                session_id=session_id or "",
                role="tool",
                content=f"JS 编排「{wr.label}」{'成功' if wr.success else '失败'}"
                        f"（{(wr.metadata or {}).get('agent_count', 0)} agents, "
                        f"{round(float(wr.elapsed or 0.0), 1)}s）",
                tool="js_workflow",
                tool_success=bool(wr.success),
                tool_args=f"graph={p}",
            )
        except Exception:  # noqa: BLE001
            pass
    # 快照 GC（2026-10-25 遗留项②, 沿用步库 _gc_ui_tool_steps 30 天/64 个口径;
    # B1 2026-10-30: GC 按 bot 桶各算, 不跨桶比较; 低频写路径无需节流）
    try:
        gc_workflow_run_snapshots(bot=bot)
    except Exception:  # noqa: BLE001
        pass
    return str(p)


# 快照量级线上（沿用步库 _gc_ui_tool_steps 同口径, 2026-10-25 遗留项②）
_WORKFLOW_RUNS_MAX_FILES = 64
_WORKFLOW_RUNS_MAX_AGE_DAYS = 30


def _migrate_flat_snapshots() -> None:
    """B1 存量平铺迁移（2026-10-30）: workflow_runs/ 下直接铺的 .json（无 bot 子目录）
    一次性迁进 workflow_runs/小雷/（幂等；已无平铺文件则静默返回）。
    """
    import shutil

    base = _workflow_runs_dir()
    if not base.is_dir():
        return
    target = base / "小雷"
    target.mkdir(parents=True, exist_ok=True)
    for p in base.iterdir():
        if p.is_file() and p.name.endswith(".json"):
            shutil.move(str(p), str(target / p.name))


def gc_workflow_run_snapshots(now: Optional[float] = None,
                              max_files: int = _WORKFLOW_RUNS_MAX_FILES,
                              max_age_days: int = _WORKFLOW_RUNS_MAX_AGE_DAYS,
                              bot: str = "") -> int:
    """快照 GC: 清 state_dir()/workflow_runs/{bot_key}/ 旧文件（persist 后调用, 低频频次）。

    B1 2026-10-30: 按 bot 桶各算（同口径 30 天 / 64 个），不跨桶比较。
    同时做一次性存量平铺迁移（旧 workflow_runs/*.json → workflow_runs/小雷/，幂等）。

    规则与步库先例 `_gc_ui_tool_steps` 完全同口径:
    ① mtime 超过 max_age_days 的文件先删（无论总数）; ② 剩余文件超
    max_files 时按 mtime 升序淘汰最旧的。返回删除数。目录不存在 / 非 *.json
    一律静默（GC 是增强, 绝不阻塞落盘/编排主流程）。
    """
    # 先做存量平铺迁移（幂等, 无平铺文件时快速返回）
    try:
        _migrate_flat_snapshots()
    except Exception:  # noqa: BLE001
        pass

    removed = 0
    try:
        base = _workflow_runs_dir()
        d = base / _safe_bot_key(bot)
        if not d.is_dir():
            return 0
        now = now if now is not None else time.time()
        cutoff = now - max_age_days * 86400
        entries = [p for p in d.iterdir() if p.is_file() and p.name.endswith(".json")]
        entries.sort(key=lambda p: p.stat().st_mtime)
        for p in entries:
            mtime = p.stat().st_mtime
            stale = mtime < cutoff
            if not stale and len(entries) - removed > max_files:
                stale = True  # 容量线: 最旧超额的也删
            if stale:
                p.unlink(missing_ok=True)
                removed += 1
    except Exception:  # noqa: BLE001
        pass
    return removed


def list_workflow_runs_all(bot: str = "", limit: int = 5) -> list:
    """列出 bot 桶下的 workflow 运行快照（新→旧，最多 limit 条）。

    B1 2026-10-30: 按 bot_key 子目录读；bot="" 读小雷桶。
    存量平铺文件先由 gc 里的迁移逻辑归位，这里只读子目录。
    每条 payload 带 bot + path 字段（壳侧 WfView 分桶显示用）。
    """
    import shutil  # noqa: F811  确保迁移已执行过
    try:
        _migrate_flat_snapshots()
    except Exception:  # noqa: BLE001
        pass

    base = _workflow_runs_dir()
    d = base / _safe_bot_key(bot)
    if not d.is_dir():
        return []
    payloads = []
    for p in d.glob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            data["bot"] = bot or "小雷"
            data["path"] = str(p)
            payloads.append(data)
        except Exception:  # noqa: BLE001
            pass
    payloads.sort(key=lambda x: x.get("ts", 0), reverse=True)
    return payloads[:limit]


def _extract_html_paths_from_script(script: str) -> List[str]:
    """从 JS 脚本中提取所有 HTML 产物路径（agent() 调用参数里写出的 .html/.htm）。

    复用 workflow_contract 的 _find_agent_calls + _artifact_paths 静态提取，
    只保留 .html/.htm 后缀的产物路径（已 expanduser、去重、保序）。
    供 run_claude_workflow 在编排完成后做运行时资源完整性校验用。
    """
    try:
        from core.multi_agent_v2.workflow.workflow_contract import (
            _artifact_paths,
            _find_agent_calls,
        )
    except Exception:
        return []
    html_paths: List[str] = []
    seen: set = set()
    for _, args in _find_agent_calls(script or ""):
        for path, _ in _artifact_paths(args):
            if not re.search(r"\.html?$", path, re.I):
                continue
            expanded = os.path.expanduser(path)
            if expanded not in seen:
                seen.add(expanded)
                html_paths.append(expanded)
    return html_paths


async def run_claude_workflow(
    script: str,
    config: Optional[WorkflowConfig] = None,
    args: Any = None,
) -> WorkflowResult:
    """运行 Claude Code 风格的 Workflow（便捷函数）

    B1 2026-10-30: 快照 session_id / bot 从环境变量读（execute_python 子进程
    由 tool_executor 注入 XIAOLEI_SESSION_ID / XIAOLEI_SESSION_BOT），
    顺带修复了旧调用链里 session_id 传空的账本归属问题。
    """
    import os
    runtime = ClaudeCodeWorkflow(config)
    wr = await runtime.run(script, args=args)
    # 2026-11-20 (方案动作 4): run 结束 QC 回炉扫尾 — 把 IPC 层登记的质检失败节点
    # 逐个「直接告诉原 agent 问题让他自己修」(repair_peer 唤醒在架实例)。
    # 只在**顶层** run_claude_workflow 扫: 嵌套 workflow() 的 self.run 是同一实例,
    # _qc_failed_nodes 共享列表, 嵌套处再扫会重复回炉 (保守, 文档化在 wrapper)。
    # best-effort: 扫尾异常不许打断 persist/return (售后动作, 不影响定格结果)。
    try:
        from core.multi_agent_v2.orchestration import orchestrator as _orch_mod
        _swept = await _orch_mod.sweep_run_end_qc_nodes(
            getattr(runtime, "_qc_failed_nodes", []))
        if _swept:
            wr.metadata["qc_run_end_repair"] = _swept
    except Exception:
        logger.warning(
            "run_claude_workflow: QC 回炉扫尾异常 (不影响结果返回): "
            f"{traceback.format_exc()}")
    session_id = os.environ.get("XIAOLEI_SESSION_ID", "")
    bot = os.environ.get("XIAOLEI_SESSION_BOT", "")
    # 2026-11-27 (工具面瘦身批): check_html_runtime_assets 的运行时资源完整性核验已随
    # workflow_contract 门禁整体回滚删除, 但此处调用点当时被遗留 (import 已删函数被
    # except 吞掉 → 每次落盘多打一条「HTML 产物资源校验异常」假告警)。现把整段死块
    # 删掉, 补完这次回滚; _extract_html_paths_from_script 在 chat_handler (自动打开
    # 交付物网页) 另有独立用途, 不受影响。
    # 2026-10-25: 运行快照落盘（UI 只读画布数据源）; 静默, 不影响返回值
    persist_workflow_run(wr, script=script, session_id=session_id, bot=bot)
    return wr