"""ToolRegistry — 工具注册表（含 10 个内置 handler）

内置工具：
- fetch_url:      HTTP GET 获取网页/API数据
- write_file:     写入文件
- read_file:      读取文件/目录
- edit_file:      精确文本替换
- search_files:   文件搜索（glob 模式或正则内容）
- execute_python: 沙盒执行 Python 代码
- execute_shell:  沙盒执行 Shell 命令
- web_search:     联网搜索（多引擎并发）
- git:            Git 操作

自动发现：MCP 服务器（全部经插件 → plugin_bridge → mcp_client, 单一来源）
"""

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from core.multi_agent_v2.prompts import get_builder
from core.mcp.schema_normalize import normalize_function_schema
from core.multi_agent_v2.tools import todo_store  # P1 2026-12-05: todo 单一数据面（口径+持久化）
_builder = get_builder()


# ── 会话级 todo 进度注册表 — 供 TUI 底栏读取 ──
# key = session_id, value = active_todos 列表 [{"content":..., "status":...}]
# _handle_write_todos 在每次更新时写入，ChromeCollector 按 sid 读取。
_ACTIVE_TODOS_BY_SID: dict = {}


# ── ToolSets — 工具集分组层（对齐 hermes-agent toolsets.py）──
# 与 SKILL 角色解耦：工具按"编组"而非"角色"启用，按平台/来源 session 动态选择。
# 默认全量暴露（OpenCode 哲学），工具集只做"按平台裁剪"的兜底，不做硬白名单剪枝。
_CORE_TOOLSET = {
    "__builtin__": {
        "web_search", "web_extract", "fetch_url", "read_file", "write_file",
        "patch", "edit_file", "search_files", "execute_python", "execute_shell",
        "git", "task", "orchestrate", "write_todos",
    },
}

# 承重子代理集 (2026-10-22 dive 真机):
#   主代理的派工 / 收割 / 内省入口。被 max_tools 头部切片裁掉 = 机制断链。
#   真机现场: max_tools=20 只保了 interrupt_agent/read_agent_history,
#   wait_agent/list_agents 不可见 → 主代理只能 task 一个"等待子代理"
#   (572b0c71d025) 占槽 + 300s 超时, 真正该用的 wait_agent 一次没调用。
#   注意: 不要把它们简单塞进旧的 _ESCAPE_FAMILY —— 那会把 task/orchestrate
#   挤出头部; 这里用"最小换出"保护集, 只补缺失项, 保留原有优先级。
LOAD_BEARING_TOOLS = (
    "task",
    "orchestrate",
    "wait_agent",
    "list_agents",
    "interrupt_agent",
    "read_agent_history",
)

# 除承重子代理集外, 提示词里被明确点名的工作流入口也不能被 20 名切片挤掉:
#   - skill: base.txt "动手前先查 skill (MUST, 非可选)"
#   - search_history: base.txt "上次/之前/昨天 + 某个东西 → CALL search_history FIRST"
# 它们不参与"最小换出", 否则模型会看不到自己必须调的工具。
ALWAYS_KEEP_TOOLS = LOAD_BEARING_TOOLS + ("skill", "search_history")

# A/B 实验开关 (2026-10-23): 关子代理 / 关跨会话记忆时，工具表也要一致地裁掉，
# 否则"关了子代理"只是提示词层面，模型仍能看到 task/orchestrate 并调用。
_SUBAGENT_TOOL_NAMES = set(LOAD_BEARING_TOOLS) | {"followup_task"}


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _apply_ablation_filters(all_tools):
    """按 XIAOLEI_DISABLE_SUBAGENTS / XIAOLEI_DISABLE_CROSS_SESSION 裁工具表。"""
    if _env_flag("XIAOLEI_DISABLE_SUBAGENTS"):
        all_tools = [t for t in all_tools if t.name not in _SUBAGENT_TOOL_NAMES]
    if _env_flag("XIAOLEI_DISABLE_CROSS_SESSION"):
        all_tools = [t for t in all_tools if t.name != "search_history"]
    return all_tools

# 平台 → 附加/裁剪工具集（对齐 hermes _load_enabled_toolsets(platform)）
_PLATFORM_TOOLSET = {
    "cli": set(),                     # CLI 全量
    "web": set(),                     # Web 端全量
    "desktop": set(),                 # Desktop 全量
    "sandbox": {"execute_shell"},     # 沙盒：默认禁 shell
}


def _resolve_enabled_toolsets(platform: str = "") -> set:
    """返回指定平台启用的工具集（工具名集合）。空 platform = 全量。"""
    if not platform:
        return set()
    # 平台特定裁剪：sandbox 等返回应禁用的工具
    return _PLATFORM_TOOLSET.get(platform, set())


def _apply_toolset_filter(all_tools, platform: str = "") -> list:
    """按平台工具集裁剪工具列表。platform 为空时不裁剪（全量暴露）。"""
    if not platform:
        return all_tools
    disabled = _resolve_enabled_toolsets(platform)
    if not disabled:
        return all_tools
    return [t for t in all_tools if t.name not in disabled]


# ── 沙盒管理器（由 run_react 设置，用于 write_file 路径重定向）──
_active_sandbox_manager = None

def set_active_sandbox_manager(mgr) -> None:
    global _active_sandbox_manager
    _active_sandbox_manager = mgr

def get_active_sandbox_manager():
    return _active_sandbox_manager

def clear_active_sandbox_manager() -> None:
    global _active_sandbox_manager
    _active_sandbox_manager = None

logger = logging.getLogger(__name__)

# ── 补丁保存辅助函数：write_file/edit_file 成功后落用户态 patches/ ──
def _invalidate_bytecode(path: str) -> None:
    """删除 `.py` 源文件对应的 `.pyc` 缓存。

    背景 (2026-10-23 能力测试): 修复代码后立刻重跑测试，Python 仍加载旧
    bytecode —— `.pyc` 的失效依据是源文件 **mtime(秒级) + size**，同一秒内
    做等长修改（如 `a - b` → `a + b`）时两者都不变，测试会继续报原来的错。
    Agent 的"改完 → 重跑测试"闭环因此会误判修复失败。写入/编辑 `.py` 后
    删掉该源文件对应的 pyc，下次 import 必然重新编译。
    """
    try:
        p = Path(path)
        if p.suffix != ".py":
            return
        cache_dir = p.parent / "__pycache__"
        if not cache_dir.is_dir():
            return
        for pyc in cache_dir.glob(f"{p.stem}.*.pyc"):
            try:
                pyc.unlink()
            except OSError:
                pass
    except Exception:
        # 缓存清理失败不能影响写入/编辑主流程
        pass


def _save_patch(path: str, old_content: str, new_content: str, ctx=None) -> Optional[Path]:
    """写文件/改文件成功后, 落一组"撤销备份"补丁 (`.patch` diff + `.orig` 改前快照)。

    落点/命名/淘汰/回滚读侧都在 `core.patches` (含 `python -m core.patches ...`
    命令行)。这里只做"取 session_id + 委托"的薄壳。

    2026-10-19 两处修正 (见 `core/patches.py` 模块注释):
      1. 落点从"按 CWD 解析的 artifacts/patches/"改为用户态 `state_dir()/patches/`
         —— 原先 pytest 的 CWD 是仓库根, 每跑一次全量测试就往仓库堆几百个补丁
         (实测 509 个, 真实会话只占 5 个), 污染 git status 且违反 AGENTS.md
         "测试不得写真实目录";
      2. 增加 `.orig` 改前快照 —— 原来只写 diff 却没有任何读取入口, 且那个 diff
         因 `lineterm=""` 每行间多一个空行, `patch(1)`/`git apply` 都吃不下,
         等于"备了没法用"。

    2026-12-15 P0: 返回补丁文件路径 (Optional[Path])，供 compaction_checkpoint
    记录 file_snapshot 做回滚/断点续跑用；调用方吞掉返回值也不影响主流程。
    """
    from core import patches as _patches
    return _patches.save_patch(
        path, old_content, new_content,
        session_id=getattr(ctx, "session_id", None) or "",
    )


SERVER_BUILTIN = "__builtin__"

# ── MCP 影子工具抑制 (2026-10-20, deerflow 真跑复盘; 2026-10-22 mini5 扩表) ──
# 现场 A (2026-10-20): 子代理挑了 MCP filesystem 的 `read_text_file`, 把**目录**
# 当文件读 (`read_text_file({'path': '.../deerflow'})` 必失败, 反复读);
# 内置 read_file 的"目录守卫 / [已读] 去重 / 循环检测"全被绕过。
# 现场 B (2026-10-22 mini5): 用户态残留插件 (~/.xiaolei/plugins/webserver_mcp;
# 同日已归档到 ~/.xiaolei/plugins_disabled/, 代码层修复不再依赖它是否还在)
# 注册的 MCP filesystem 根目录只有 `/tmp`, 它的 `list_directory` 覆盖了"看目录"
# 这个动作 → 主代理在 deerflow/ 下 `list_directory` 直接被拒
#   "Access denied - path outside allowed directories: ... not in /tmp, /private/tmp"
# 然后调 `list_allowed_directories` 看到 "/tmp" 就断言"没有权限, 任务做不了" ——
# 实际上内置 `execute_shell ls` / `read_file`(可列目录) 完全能读那个路径。
# 规则: 内置已有**同义**能力时丢掉 MCP 的重复实现;
#   内置 read_file 本身支持"传目录 → 列目录内容", 所以 list_directory 系列同义。
# 键 = MCP 工具名, 值 = 内置同义工具名 (内置不存在则不抑制, 例如纯 MCP 部署)。
MCP_SHADOWED_BY_BUILTIN = {
    "read_text_file": "read_file",
    "read_multiple_files": "read_file",
    # read_media_file 2026-12-21 起是独立内置工具（core/tools/media_reader.py），
    # 不再是 read_file 别名；MCP 同名工具仍由 _mcp_shadows_builtin 抑制。
    "list_directory": "read_file",            # 内置 read_file 传目录即列目录
    "list_directory_with_sizes": "read_file",
}

# 自动化 MCP server 默认放行（2026-12-02 Phase 1）。
# 这些 server 的工具名本就规范（computer_* / browser_* / agent_browser_* / ego_*），
# 不改名；本清单只解决「默认白名单 github,remotion 把它们全挡在工具表外」的问题。
# agent_desktop 不在内：按 2026-12-01 决策「网页端去掉、CLI 端仅手动开启」，
# 不默认进模型工具表。
AUTOMATION_MCP_SERVERS = frozenset({"computer", "agent-browser", "ego_lite"})

# 无条件丢弃的 MCP 元工具 (无"内置同义"可映射, 但留着只害人)。
# `list_allowed_directories` 描述的是**该 MCP server 自己的沙盒根**, 不是本会话
# 的真实能力边界; 模型看到 "/tmp" 会直接放弃任务 (mini5 原话: "无法执行该分析任务")。
MCP_DROP_ALWAYS = {
    "list_allowed_directories": "只描述 MCP 自身沙盒根, 会误导模型以为整个会话无权限",
}

# 工具别名: 备用名 → 规范名。模型可能用与注册名不完全一致的工具名 (如 patch/edit_file,
# search_code/search_files)，别名命中后按规范名执行，守卫/日志/计费全部基于规范名。
# search_code 2026-12-20 起不再是注册工具名 — 它是 search_files 的旧 grep 重复实现
# (无 P0-3 循环护栏/路径纠正/广搜拒绝, 且比 search_files 少 4 参数)，已删除，本行别名
# 兜住旧名调用。别名只映射内置工具，MCP 工具的同义已在展开阶段处理。
TOOL_ALIASES: Dict[str, str] = {
    "patch": "edit_file",
    "search_code": "search_files",
    "run_shell": "execute_shell",
    "run_python": "execute_python",
    "search_web": "web_search",
    "fetch": "fetch_url",
}

# MCP 路径类工具被自身沙盒拒绝时的自我修复提示 (拼在工具结果后, 不拦住调用)。
_MCP_SANDBOX_DENIED_HINT = (
    "\n\n[提示] 拒绝来自该 MCP server 自己的根目录限制 (不是本会话的沙箱/工作区限制)。"
    "访问这个路径请改用内置工具: read_file (传目录即列目录) / execute_shell (ls、grep、cat) "
    "/ search_files (glob 或内容搜索) — 它们不受该 MCP 根目录约束。"
)

# 2026-11-08 ③: MCP server 不可用时的替代指引 — 全量暴露 (内置恒在) 之后,
# 模型仍可能先调 MCP 工具, 连接失败时错误文本只说"不可用"会让它断言"做不了",
# 其实内置 shell/file/web 都在。拼上替代工具清单, 对齐 OpenCode 的软错误 +
# 内置恒在语义。
_MCP_UNAVAILABLE_HINT = (
    "\n\n[提示] 该 MCP server 当前连不上, 但本会话的内置工具仍可全量使用 — "
    "文件: read_file / write_file / edit_file / search_files; 终端: execute_shell / execute_python; "
    "联网: fetch_url / web_search; git: git。请改用对应内置工具继续, 不要断言"
    "\"任务做不了\"。MCP 重新可用 (重启/热重载后) 再切回来。"
)


# ── 文件写入去重注册表 ──
# key: 规范化路径, value: {"last_content": str, "history": [fp,...], "no_progress": int}
# 用于防止同路径反复写入导致无限循环。
# 2026-10-19 事实锚定重构 (OpenCode 哲学): 判定信号从"**次数**"改为"**进展**" —
#   - "有进展" = 每次写入的内容是**此前没写过的新内容** (新指纹) → no_progress 清零;
#   - "无进展" = 反复写回**已写过的旧内容** (振荡/回头写, 指纹已在 history 里) → no_progress += 1;
#   - "与最近一次写入完全相同" → 短路返回 "文件内容相同，无需写入" (契约字面量, 中间件按它判"无进展写");
#   - no_progress ≥ 10 → 拦截。旧实现"只要内容在变就 count+1 到 10 拦"违背事实锚定
#     (内容在变恰恰是**有进展**), 且 prev["content"] 从不更新导致比较永远拿第一次的内容 (stale bug)。
# P2-2: 长跑只增不清 → 加 LRU 上限, 超长时丢弃最旧条目 (内存不再单调增)
_written_file_registry: Dict[str, Dict] = {}
_file_read_cache: Dict[str, str] = {}  # ponytail: path→content, 避免重复读取同一文件
_CACHE_MAX_ENTRIES = 512  # P2-2: 两个全局缓存的 LRU 上限 (长跑内存不再单调增)
_WRITTEN_FP_HISTORY = 12   # 每路径保留最近 N 个内容指纹, 用于判定"是否写回过旧内容"
_WRITTEN_NO_PROGRESS_LIMIT = 10  # 连续"无进展写"达到该次数 → 拦截 (保留原 10 的力度)

# P0: 会话中 self-written .py 的 argparse 失败 → 注入 --help 提示
_ARGFAIL_RE = re.compile(
    r"usage:.*?(?:"
    r"error:\s*unrecognized arguments:|"
    r"arguments are required|"
    r"the following arguments are required"
    r")",
    re.IGNORECASE | re.DOTALL,
)
_SELF_WRITTEN_PY_RE = re.compile(
    r"\bpython(?:3)?\s+(\S+)",
    re.IGNORECASE,
)


def _self_written_cli_argparse_hint(command: str, text: str, ctx) -> Optional[str]:
    """执行本会话自己 write_file 写的 .py 脚本时，argparse 参数解析失败（未识别参数/缺少必填参数），
    注入 “先 --help 核对参数名”的提示，避免模型一直猜参数名导致连续失败。

    仅命中同时满足三条的情况：
      1. 输出文本是 argparse 失败（usage: ... error: ...）；
      2. 命令行里确实提了一个 .py 目标脚本；
      3. 该脚本名在本会话 _written_file_registry 中（本会话自己写过的文件）。
    否则返回 None（不干预）。
    """
    if not _ARGFAIL_RE.search(text or ""):
        return None
    m = _SELF_WRITTEN_PY_RE.search(command or "")
    if not m:
        return None
    target = m.group(1)
    # 命令里必须确实是一个 .py 脚本目标（排除 python3 -m / -u 等纯选项）
    if ".py" not in target:
        return None
    basename = target.split("/")[-1].split("\\")[-1]
    try:
        sid = getattr(ctx, "session_id", None) or ""
    except Exception:
        sid = ""
    # _written_file_registry 的 key 形如 "<sid>|<path>"（_dedup_key）；
    # 本会话桶里任一路径的基础名与命中目标一致，即视为"本会话自写脚本"。
    prefix = f"{sid}|" if sid else ""
    found = False
    for _k in _written_file_registry:
        if not _k.startswith(prefix):
            continue
        _reg_path = _k[len(prefix):]
        if (
            _reg_path == target
            or _reg_path.split("/")[-1] == basename
            or _reg_path.split("\\")[-1] == basename
        ):
            found = True
            break
    if not found:
        return None
    hint = (
        "\n\n💡 【本会话自写脚本 arg 提示】该脚本（%s）是本会话自己 write_file 写的，"
        "参数名请以脚本本身的 `--help` 输出（或 argparse 定义）为唯一依据，先 `%s --help` 核对再重发，"
        "不要猜参数名。" % (basename, basename)
    )
    return hint


def _content_fingerprint(content) -> str:
    """内容指纹 (sha1 前 16 位十六进制) — 用于 registry 判定"是否写过同一内容"。"""
    import hashlib
    if isinstance(content, (bytes, bytearray)):
        _data = bytes(content)
    else:
        _data = str(content).encode("utf-8", "replace")
    return hashlib.sha1(_data).hexdigest()[:16]


def _trim_to_cap(d: Dict, cap: int = _CACHE_MAX_ENTRIES) -> None:
    """LRU 截断: dict 保持插入序, 超长时从最旧(drop 最早 key)开始删。"""
    if len(d) <= cap:
        return
    _excess = len(d) - cap
    for _k in list(d.keys())[:_excess]:
        del d[_k]


# P2-2 第二阶段: 写去重按会话 (session_id) 分桶 — A 会话写过的路径不再影响 B 会话的去重判定
_MAX_DEDUP_SESSIONS = 64  # 桶数量上限, 超了整桶淘汰最旧会话 (防长跑会话碎片堆内存)

# 分段读指纹表: 每个 (<会话>|<文件>) 只保留最近 N 个"已读行区间"。
# 判"同一段重读"只需要最近读过的几段; 远古段被淘汰最坏只是"没判出重复"(无害),
# 换来的是单文件读几千个 offset 也不会把内存表撑大 (2026-10-24 二轮自查)。
_MAX_READ_RANGES_PER_FILE = 200

# 2026-10-25 根因 (session d1ee0208): 不传 offset 时 read_file 一次返回 2000 行,
# 上层 format_tool_result 只给 2500 字 → 砍成"头 70% + 尾 20%", 中间整段消失。
# 模型拿不到中段, 只能猜 offset 反复重读 (258 行文件读了 28 次, 冗余约 8.5 倍)。
# 现改为: 一次只返回能**完整看见**的连续行 (至少 1 行), 并在尾注写明下一段 offset。
# 预算只算正文: 结果里还有 路径头(~90) + 覆盖账本(~60) + 进度行(~55) 的固定开销,
# 合计必须仍在 format_tool_result 的 2500 字以内 —— 否则上层把中段抹掉, 前功尽弃。
# 2026-11-04 对齐 OpenCode view.go: 按**行数**限制 (DefaultReadLimit=2000 行),
# 单行超 2000 字符才截断 (MaxLineLength=2000)。旧实现按 2500 可见字符砍 → 一个 763 行
# README 一次只回 ~42 行, LLM 逐页翻 8 次 (deerflow d9309921 现场)。行数优先后,
# 长文档一次读完, 不再逐页碎步。
_MAX_READ_LINES_PER_CALL = 2000  # 单次 read_file 最多返回行数 (对标 opencode DefaultReadLimit)
_MAX_LINE_LENGTH = 2000  # 单行最大字符数（对标 opencode MaxLineLength=2000）
_READ_VISIBLE_CHAR_BUDGET = 0  # 0 = 关闭字符预算, 改由 _MAX_READ_LINES_PER_CALL 行数控制


def _read_coverage_hint(ranges, total_lines: int) -> str:
    """把已读的 (start,end) 合并成覆盖区间, 直接告诉模型"还缺哪几段、下次 offset 多少"。

    这是"读账本": 旧实现只判"这一段是不是重复读", 不告诉模型整体进度, 于是模型
    在 55-104 / 55-114 / 55-100 之间反复试探, 每次只挪 10 行。
    """
    if total_lines <= 0:
        return ""
    spans = []
    for _r in (ranges or {}):
        try:
            _s, _e = int(_r[0]), int(_r[1])
        except (TypeError, ValueError, IndexError):
            continue
        _s, _e = max(1, _s), min(total_lines, _e)
        if _s <= _e:
            spans.append((_s, _e))
    spans.sort()
    merged = []
    for _s, _e in spans:
        if merged and _s <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], _e))
        else:
            merged.append((_s, _e))
    covered = sum(_e - _s + 1 for _s, _e in merged)
    if covered >= total_lines:
        return (
            f"\n📊 覆盖: {total_lines}/{total_lines} 行已全部读到 —— "
            f"不要再整篇重读，直接 edit_file / write_file 推进。"
        )
    gaps = []
    cursor = 1
    for _s, _e in merged:
        if _s > cursor:
            gaps.append((cursor, _s - 1))
        cursor = max(cursor, _e + 1)
    if cursor <= total_lines:
        gaps.append((cursor, total_lines))
    _fmt = ", ".join(f"{_a}-{_b}" for _a, _b in gaps[:3])
    if len(gaps) > 3:
        _fmt += f" 等 {len(gaps)} 段"
    return (
        f"\n📊 覆盖: {covered}/{total_lines} 行；未读: {_fmt}"
        f"（下一次用 offset={gaps[0][0]} 继续，别重读已覆盖的段）"
    )


def _section_gate_escalated(content: str, path: str, path_key: str) -> str:
    """HTML SECTION 门 + **骨架重放升级**（2026-10-30，d661c4fa959b 实跑根因）。

    背景: 子代理连续两次 write_file 几乎相同的骨架（2863 vs 2864 字符，只差一个
    tool_call id），两次都被 SECTION 门拒 — 47s + 85s = 132s 白烧，占 300s 预算 44%，
    直接把任务拖进硬超时。现有两道门都没拦住:
      ① `last_content == content` — 内容不完全相同，不命中;
      ② 内容指纹不在 history — 被判成"有进展"，no_progress 清零。

    这里加的是**第三道**：按路径记「SECTION 门连续失败次数」。第 1 次给原有
    可行动消息（零回归），第 2 次起升级为强制指令，点名禁止 write_file 重试、
    要求改用 edit_file 只填那一节 —— 模型再笨也不会绕回同一条路。

    注意: 这**不是放宽门**。空骨架依然被拒（那次 132s 的教训是重放，不是门太严）。

    **计次口径 = 不同的失败内容**，不是门的调用次数：
    `tool_executor` 对 write_file **任何错误都会自动重试**（最多 4 次，同一份内容），
    按调用次数记会让 agent 的**第 1 次尝试**就显示「已连续 4 次」、第 2 次直接跳到 8 —
    升级得太早，会误伤"模型真的在改内容"的正常迭代。改用内容指纹去重：
    同一条失败内容的内部重试不加，真重放（内容有变）才加一。

    返回 '' 表示通过；非空为错误消息。纯副作用只有失败计数的增减。
    """
    from core.multi_agent_v2.tools.report_check import section_gate_message

    _gm = section_gate_message(content)
    _bucket = _written_file_registry.get(path_key)
    if not _gm:
        if _bucket is not None:
            _bucket["section_gate_fails"] = 0
            _bucket["section_fail_fp"] = None
        return ""
    if _bucket is None:
        _bucket = {"last_content": None, "history": [], "no_progress": 0}
        _written_file_registry[path_key] = _bucket
    _fp = _content_fingerprint(content)
    _prev_fp = _bucket.get("section_fail_fp")
    _cur = int(_bucket.get("section_gate_fails", 0) or 0)
    if _prev_fp == _fp:
        # 同一条失败内容的内部重试 (tool_executor 自动重试) → 不重复计次
        _n = _cur or 1
    else:
        _n = _cur + 1
        _bucket["section_fail_fp"] = _fp
    _bucket["section_gate_fails"] = _n
    if _n < 2:
        return _gm
    return (
        f"{_gm}\n"
        f"⛔ 已连续 {_n} 次写入未填充的骨架 ({path}) — **不要再用 write_file 重试**"
        f"（你上一次写的就是同样没填的骨架，再写一次也是同样的结果）。\n"
        f"请改用 **edit_file**：定位 `<!-- SECTION: ... -->` 占位符，"
        f"把占位符本身替换成实际内容（分节填，一次一节）。"
    )


def _dedup_key(path: str, ctx=None) -> str:
    """有 session_id → '<sid>|<path>' 分桶; 无 (旧调用/全局) → 裸 path, 语义不变。"""
    _sid = ""
    if ctx is not None:
        _sid = getattr(ctx, "session_id", "") or ""
        if not _sid:
            try:
                _sid = ctx.get("session_id") or ""
            except Exception:
                _sid = ""
    return f"{_sid}|{path}" if _sid else path


def _trim_session_buckets(registry: Dict, cap: int = _MAX_DEDUP_SESSIONS) -> None:
    """整桶淘汰: 桶数超 cap 时, 从最旧会话整桶删除 (比逐条 LRU 更干净)"""
    _seen: List[str] = []
    for _k in registry.keys():
        _s = _k.split("|", 1)[0] if "|" in _k else ""
        if _s not in _seen:
            _seen.append(_s)
    _excess = len(_seen) - cap
    if _excess <= 0:
        return
    _drop = set(_seen[:_excess])
    for _k in list(registry.keys()):
        if (_k.split("|", 1)[0] if "|" in _k else "") in _drop:
            del registry[_k]
@dataclass
class ToolDefinition:
    name: str
    description: str
    parameters: Dict[str, Any]
    server: str = ""
    tool_name: str = ""
    tags: List[str] = field(default_factory=list)
    handler: Optional[Callable] = None


# ═══════════════════════════════════════════════════════════════════
# 内置 Handlers
# ═══════════════════════════════════════════════════════════════════



# ── 纯 asyncio HTTP GET（不创建线程，可安全取消） ───────────────────


async def _http_get(url: str, timeout: int = 10) -> str:
    """HTTP GET — 使用 aiohttp，自动跟随重定向

    修复 #057 (原 SSL 静默降级漏洞):
    - SSL 验证失败不再静默 → 记录 warning 并返回明确错误
    - 禁用验证的回退改为 opt-in（XIAOLEI_ALLOW_INSECURE_SSL=1），
      且回退时必须打 warning，让 MITM 风险对运维可见
    """
    import aiohttp
    import ssl as _ssl

    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Accept": "text/html,application/json,*/*",
    }

    # 第一次尝试：SSL 验证开启（默认，安全）
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
                max_redirects=10,
            ) as resp:
                body = await resp.text(encoding="utf-8", errors="replace")
                return body
    except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, _ssl.SSLError) as e:
        # 修复 #057: 不再 pass——SSL 失败要让运维看到
        logger.warning(f"fetch_url SSL/连接失败 ({type(e).__name__}): {url}: {e}")

    # 回退路径：仅在显式 opt-in 时禁用 SSL 验证重试（默认关闭）
    # 修复 #057: 原 default 开启 → 任何中间人可伪造证书窃听/篡改 HTTPS 内容
    if os.environ.get("XIAOLEI_ALLOW_INSECURE_SSL", "").lower() in ("1", "true"):
        logger.warning(
            f"⚠️ INSECURE: 已按 XIAOLEI_ALLOW_INSECURE_SSL 禁用 SSL 验证重试: {url} "
            f"(此连接可能被中间人攻击)"
        )
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                    ssl=False,
                    max_redirects=10,
                ) as resp:
                    body = await resp.text(encoding="utf-8", errors="replace")
                    return body
        except Exception as e:
            logger.warning(f"fetch_url insecure 回退也失败: {url}: {e}")

    # 默认路径：SSL 失败即失败——不静默降级到禁用验证
    # 调用方（_try_json/_search_one/_handle_fetch_url）均按 str 消费并有空值兜底，
    # 返回空串 + 异常标记注释，让上层走各自的 err() 分支
    logger.error(f"fetch_url 彻底失败 (SSL 验证开启): {url}")
    return ""


# ── JSON 数组投影（GitHub search 等 API 数据）──────────────────────────
# 根因 (2026-09-21 GitHub 任务事故): 完整 JSON dump 撞 4k 截断线只剩残片,
# 模型被迫自传 max_length 硬扛、还会"补抓"; 报告泛化(不引用实抓数据)同根。
# 工具层投影: top-N 条 × 紧凑字段, 支持可选 fields/per_page 参数。
_JSON_ITEM_LIST_KEYS = ("items", "results", "data", "hits", "entries", "repos", "list", "documents")
_JSON_ITEM_NAME_KEYS = ("full_name", "name", "title", "repo", "login", "slug")
_JSON_ITEM_META_KEYS = ("description", "desc", "summary", "stargazers_count", "stars",
                        "language", "html_url", "link", "forks_count", "forks",
                        "updated_at", "created_at")
_JSON_PROJ_DEFAULT_PER_PAGE = 15
_JSON_PROJ_MAX_PER_PAGE = 100


def _project_json_items(parsed, fields=None, per_page=None):
    """JSON 数组（或含 list 字段的 dict, 如 GitHub search 的 items）→ 紧凑投影。

    Returns (projection_text, total, shown)；不适合投影 → None（调用方走原行为）。
    - fields: 可选 list[str]（或逗号分隔字符串），显式指定每条目保留字段
    - per_page: 展示条数（默认 15, 上限 100）
    - fields 未指定 → 自动挑紧凑标量字段（full_name/desc/stars/url 风格, 每条 ≤6 字段）
    """
    items = None
    list_key = None
    if isinstance(parsed, dict):
        for key in _JSON_ITEM_LIST_KEYS:
            if isinstance(parsed.get(key), list) and parsed[key]:
                items, list_key = parsed[key], key
                break
        if items is None:
            return None
    elif isinstance(parsed, list) and parsed:
        items = parsed
    else:
        return None

    try:
        limit = int(per_page)
    except (TypeError, ValueError):
        limit = _JSON_PROJ_DEFAULT_PER_PAGE
    limit = max(1, min(limit, _JSON_PROJ_MAX_PER_PAGE))
    if isinstance(fields, str):
        fields = [f.strip() for f in fields.split(",") if f.strip()]
    shown_items = items[:limit]

    def _pick_fields(item):
        if fields:
            return [str(f) for f in fields]
        picked = []
        for k in _JSON_ITEM_NAME_KEYS:
            if k in item:
                picked.append(k)
                break
        for k in _JSON_ITEM_META_KEYS:
            if len(picked) >= 6:
                break
            if k in item and k not in picked:
                picked.append(k)
        if not picked:
            picked = [k for k, v in list(item.items())[:6]
                     if isinstance(v, (str, int, float, bool)) and len(str(v)) <= 80]
        return picked

    def _fmt_val(v):
        if isinstance(v, dict):
            v = v.get("login") or v.get("name") or json.dumps(v, ensure_ascii=False)
        s = str(v)
        return s if len(s) <= 80 else s[:77] + "..."

    if list_key:
        header = f"[JSON 投影] 字段 '{list_key}' 共 {len(items)} 条，展示前 {len(shown_items)} 条"
        _total_hint = parsed.get("total_count") or parsed.get("total")
        if _total_hint:
            header += f"（源数据声明 total_count={_total_hint}）"
    else:
        header = f"[JSON 投影] 共 {len(items)} 条，展示前 {len(shown_items)} 条"
    lines = [header]
    for i, item in enumerate(shown_items, 1):
        if isinstance(item, dict):
            parts = []
            for k in _pick_fields(item):
                v = item.get(k)
                if v is None or (isinstance(v, str) and not v.strip()):
                    continue
                parts.append(f"{k}={_fmt_val(v)}")
            lines.append(f"{i}. " + (" | ".join(parts) if parts else json.dumps(item, ensure_ascii=False)[:100]))
        else:
            s = json.dumps(item, ensure_ascii=False) if isinstance(item, (dict, list)) else str(item)
            lines.append(f"{i}. {s[:120]}")
    return "\n".join(lines), len(items), len(shown_items)


# C9: fetch_url 执行层去重 — per-session LRU (防同 URL 重复抓取刷屏 TUI)
# 按 session_id 分桶 (同 _dedup_key 分桶思路), 无 session 时走全局桶 (key="")
# 桶内用 OrderedDict LRU: 命中时 move_to_end; 超 cap 淘汰最旧
# 值结构: {"preview": str, "hits": int} — 记录首次抓取结果预览 + 去重命中计数
from collections import OrderedDict
_fetch_url_dedup: "OrderedDict[str, OrderedDict]" = OrderedDict()  # sid → {url → {"preview","hits"}}
_FETCH_URL_DEDUP_MAX = 32   # 每会话最多记 32 条, 超出 LRU 淘汰
_FETCH_URL_DEDUP_PREVIEW_LEN = 500  # 去重命中时附上前次结果摘录的字数上限


def _fetch_url_dedup_register(url: str, session_id: str, preview: str = "") -> None:
    """首次抓取成功后调用：记账并保存结果预览，供后续去重命中时返回给 LLM。

    纯旁路，无异常外抛。已有记录时不覆盖 preview（首次优先）。
    """
    try:
        sid = session_id or ""
        bucket = _fetch_url_dedup.setdefault(sid, OrderedDict())
        entry = bucket.get(url)
        if entry is None:
            bucket[url] = {"preview": (preview or "")[:_FETCH_URL_DEDUP_PREVIEW_LEN], "hits": 0}
            if len(bucket) > _FETCH_URL_DEDUP_MAX:
                bucket.popitem(last=False)
            # 桶数超 64 整桶淘汰最旧会话 (对齐 _trim_session_buckets 思路)
            if len(_fetch_url_dedup) > _MAX_DEDUP_SESSIONS:
                _fetch_url_dedup.popitem(last=False)
        elif not entry.get("preview"):
            entry["preview"] = (preview or "")[:_FETCH_URL_DEDUP_PREVIEW_LEN]
    except Exception:
        pass


def _fetch_url_dedup_check(url: str, session_id: str = "") -> Optional[str]:
    """命中返回带前次结果摘录的占位串 (上层短路), 未命中 None。纯旁路，无异常外抛。

    返回值结构:
    - 首次记账后 (无 preview)："[已去重] ... 本会话已抓取过。"
    - 命中 (hits ≥ 1, 有 preview)：附 "前次结果（摘录）" + "不要再 fetch" 指令
    - 命中 ≥2 次 (hits ≥ 2)：升级为 "立即停止 fetch" 硬停指令
    """
    try:
        sid = session_id or ""
        bucket = _fetch_url_dedup.setdefault(sid, OrderedDict())
        entry = bucket.get(url)
        if entry is None:
            # 首次见该 URL，记账（无 preview）
            bucket[url] = {"preview": "", "hits": 0}
            if len(bucket) > _FETCH_URL_DEDUP_MAX:
                bucket.popitem(last=False)
            if len(_fetch_url_dedup) > _MAX_DEDUP_SESSIONS:
                _fetch_url_dedup.popitem(last=False)
            return None
        # 命中：更新计数 + LRU move_to_end
        entry["hits"] = entry.get("hits", 0) + 1
        bucket.move_to_end(url)
        preview = entry.get("preview", "")
        hits = entry["hits"]
        if hits >= 2:
            # 去重命中 ≥2 次（第 3 次 fetch）→ 硬停指令
            return (
                f"⚠️ 你已第 {hits + 1} 次尝试 fetch {url}（数据不变，前两次已命中去重）。"
                f"请立即停止 fetch。\n"
                f"前次结果（摘录）：\n{preview}\n"
                f"现在基于已有数据写交付物，或 read_file 读全量文件。不要再调用 fetch_url。"
            )
        # 首次去重命中 (hits == 1)
        if preview:
            return (
                f"[已去重] {url} 本会话已抓取过。前次结果（摘录）：\n"
                f"{preview}\n"
                f"⚠️ 不要再 fetch 此 URL（数据不变）。若需全量数据，"
                f"用 read_file 读 ~/.xiaolei/truncated/ 下对应文件；"
                f"或基于上述摘录直接写交付物。"
            )
        return f"[已去重] {url} 本会话已抓取过, 直接复用前次结果"
    except Exception:
        return None


async def _handle_fetch_url(args: Dict, ctx=None) -> Dict:
    """HTTP GET 获取网页/API数据 — 直接返回可读文本"""
    from core.multi_agent_v2.tools.html_parser import html_to_text
    from core.multi_agent_v2.tools.tool_result import ok, err
    url = args.get("url", "")
    ml = args.get("max_length", 80000)
    if not url:
        return err("需要 url 参数")
    # C9: 执行层 per-session LRU 去重 — 命中直接短路, 不再重新发 HTTP 请求
    _sid = str(args.get("_session_id", "") or "")
    _dup = _fetch_url_dedup_check(url, _sid)
    if _dup:
        return ok(_dup)
    import ssl
    from urllib.parse import quote, urlparse, urlunparse

    try:
        url.encode("ascii")
    except (UnicodeEncodeError, UnicodeDecodeError):
        parsed = urlparse(url)
        path = quote(parsed.path, safe="/%@") if parsed.path else ""
        q = parsed.query
        if q:
            try:
                q.encode("ascii")
            except (UnicodeEncodeError, UnicodeDecodeError):
                parts = []
                for part in q.split("&"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        try:
                            v.encode("ascii")
                        except:
                            v = quote(v, safe="")
                        parts.append(f"{k}={v}")
                    else:
                        parts.append(part)
                q = "&".join(parts)
        url = urlunparse(
            (parsed.scheme, parsed.netloc, path, parsed.params, q, parsed.fragment)
        )

    try:
        text = await _http_get(url, timeout=10)
    except asyncio.TimeoutError:
        return err("请求超时(10s)")
    except Exception as e:
        return err(f"请求失败: {e}")

    # 1. 尝试提取嵌入 JSON（__NEXT_DATA__/__INITIAL_STATE__）
    je = None
    for p in [
        r"<!--s-data:(.*?)-->",
        r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\});",
        r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    ]:
        m = re.search(p, text, re.DOTALL)
        if m:
            je = m.group(1).strip()
            break
    if not je:
        m = re.search(r"[\{\[]", text)
        if m:
            maybe_json = text[m.start():].strip()
            is_real_json = False
            if maybe_json.startswith("{") and maybe_json.lstrip("{").strip().startswith('"'):
                is_real_json = True
            elif maybe_json.startswith("[") and maybe_json.lstrip("[").strip()[:1] in (
                '"', "{", "[", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "t", "f", "n",
            ):
                is_real_json = True
            if is_real_json:
                je = maybe_json

    if je:
        # 有嵌入 JSON → 解析并格式化
        try:
            parsed = json.loads(je)
            # 尝试提取热搜列表（仅 dict 形态; parsed 是 list 时不得 AttributeError
            # 被 except 吞掉 — 否则顶层 list 永远走不到下方的 JSON 投影）
            hot_items = []
            if isinstance(parsed, dict):
                _data_node = parsed.get("data")
                cards = _data_node.get("cards", []) if isinstance(_data_node, dict) else []
                for card in cards:
                    if not isinstance(card, dict) or card.get("component") != "hotList":
                        continue
                    for item in card.get("content", []) or []:
                        if not isinstance(item, dict):
                            continue
                        word = item.get("word", item.get("query", ""))
                        hot_score = item.get("hotScore", item.get("heat", ""))
                        if word:
                            hot_items.append(f"  {word}" + (f" (热度:{hot_score})" if hot_score else ""))
            if hot_items:
                preview = f"获取到 {len(hot_items)} 条热搜/榜单数据：\n" + "\n".join(hot_items[:20])
                if len(hot_items) > 20:
                    preview += f"\n  ...共{len(hot_items)}条"
                # M6 压测修复(2026-09-23): 旧文案 "如需全部请参考 prev 文本" 指向从未
                # 注入过 LLM 的文本 (悬空指针) — 完整列表经 extra_contexts 直达 LLM,
                # 素材第 21 条起不再丢失 (路径对齐 JSON 投影的"诚实提示"风格)
                _full = hot_items[:300]
                _tail = ("（列表超过 300 条已截断，如需更多请调小榜单范围重新抓取）"
                        if len(hot_items) > 300 else "")
                _ex = (
                    f"fetch_url 从 {url} 抓取到 {len(hot_items)} 条热搜/榜单条目，完整列表如下："
                    + "\n" + "\n".join(_full) + _tail
                )
                _fetch_url_dedup_register(url, _sid, preview)
                return ok(preview, extra_contexts=[_ex])
            # JSON 数组投影（GitHub search 等）: top-N × 紧凑字段 — 模型不用自传 max_length 硬扛
            _proj = _project_json_items(parsed, fields=args.get("fields"), per_page=args.get("per_page"))
            if _proj is not None:
                _proj_text, _n_total, _n_shown = _proj
                _ex = (
                    f"fetch_url 从 {url} 共抓到 {_n_total} 条, 投影展示前 {_n_shown} 条。"
                    f"要看更多再调一次并传 per_page=<条数>; 要指定字段传 fields=['a','b'] — 无需自调 max_length。"
                )
                _fetch_url_dedup_register(url, _sid, _proj_text)
                return ok(_proj_text, extra_contexts=[_ex])
            # 通用 JSON（非数组 → 保持原行为）
            text_repr = json.dumps(parsed, ensure_ascii=False, indent=2)
            if len(text_repr) > ml:
                text_repr = text_repr[:int(ml * 0.7)] + f"\n...截断 ({len(text_repr)} 字符)"
            # ponytail + deepseek: additionalContext — JSON 数据大小 + 截断提示
            _ex = f"fetch_url 从 {url} 返回 JSON 数据 {len(text_repr)} 字符（原始可能更长）。已展示在 data 中。"
            _fetch_url_dedup_register(url, _sid, text_repr)
            return ok(text_repr, extra_contexts=[_ex])
        except (json.JSONDecodeError, AttributeError):
            pass
        _fetch_url_dedup_register(url, _sid, je[:ml])
        return ok(je[:ml])

    # 2. 纯 HTML → 直接转换为可读文本
    readable = html_to_text(text, max_length=ml)
    if not readable or len(readable) < 20:
        return err("无法解析页面内容")
    # ponytail + deepseek: additionalContext — 告诉 agent 看到的是页面截断版
    _ex = f"fetch_url 从 {url} 抓取页面 {len(readable)} 字符正文，已展示。如需更多细节再追加 fetch。"
    _fetch_url_dedup_register(url, _sid, readable)
    return ok(readable, extra_contexts=[_ex])





async def _handle_hot_search(query: str) -> Optional[Dict]:
    """处理热榜/热搜查询 — 调用多个公开数据源

    不依赖搜索引擎结果页（SPA问题），直接调用公开API。
    根据查询关键词智能排序数据源优先级。
    """
    from urllib.parse import quote

    async def _try_json(url: str, parser=None) -> Optional[str]:
        """获取JSON数据并用parser提取文本"""
        try:
            text = await _http_get(url, timeout=8)
            if not text:
                return None
            if parser:
                return parser(text)
            # 默认：返回JSON的格式化文本
            try:
                data = json.loads(text)
                formatted = json.dumps(data, ensure_ascii=False, indent=2)
                if len(formatted) > 300:
                    return formatted[:5000]
                return formatted
            except json.JSONDecodeError:
                return text[:3000]
        except Exception:
            return None

    sources = []
    query_lower = query.lower()

    # 0. GitHub Trending 检测 — 当查询包含 github 时优先使用
    is_github = "github" in query_lower or "git" in query_lower
    if is_github:

        async def _github_trending():
            """抓取 GitHub Trending 页面"""
            # 先尝试 GitHub API (gh CLI)
            try:
                from core.mcp.mcp_client import mcp_client

                gh_tools = await mcp_client.list_tools("github-mcp")
                # f"[{srv}] " 前缀的工具名 → 提取原始名称
                actual_tools = [t.get("name", "") for t in gh_tools]
            except Exception:
                gh_tools = []
            from datetime import datetime, timedelta

            since_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")

            # 方式 A: 用 GitHub API 直接获取 trending
            gh_data = await _try_json(
                f"https://api.github.com/search/repositories?q=created:>{since_date}&sort=stars&order=desc&per_page=15",
                parser=lambda t: _format_github_trending(t, "GitHub 趋势仓库"),
            )
            if gh_data:
                sources.append(gh_data)

            # 方式 B: 爬取 GitHub Trending 页面做补充
            gh_trending = await _try_json(
                "https://github.com/trending?since=weekly",
                parser=lambda t: _format_github_trending_html(t, "GitHub Trending"),
            )
            if gh_trending:
                # 如果 API 已经拿到数据，把页面解析结果做补充
                if gh_data:
                    sources.append(gh_trending)
                else:
                    sources.append(gh_trending)

        asyncio.create_task(_github_trending())
        # GitHub 查询只等 GitHub 源，不等中文平台
        await asyncio.sleep(2.5)
        if sources:
            combined = "\n\n".join(sources[:3])
            return {
                "result": {
                    "content": [
                        {"text": f"获取到 GitHub Trending 数据：\n\n{combined}"}
                    ]
                }
            }
        # GitHub 源都失败时降级到普通搜索
        return None

    # 根据查询关键词确定数据源优先级
    want_baidu = "百度" in query or "baidu" in query_lower
    want_zhihu = "知乎" in query or "zhihu" in query_lower
    want_weibo = "微博" in query or "weibo" in query_lower
    want_douyin = "抖音" in query or "douyin" in query_lower

    # 定义所有可用数据源
    all_sources = [
        ("baidu", "百度热搜", "https://top.baidu.com/api/board?tab=realtime"),
        ("zhihu", "知乎热搜", "https://www.zhihu.com/api/v3/feed/topstory/hot-lists?limit=10"),
        ("weibo", "微博热搜", "https://tenapi.cn/v2/weibohot"),
        ("douyin", "抖音热榜", "https://tenapi.cn/v2/douyinhot"),
    ]

    # 按优先级排序：明确指定的排前面，其他的排后面
    if want_baidu:
        # 百度优先：baidu第一，其他按默认顺序
        sources_order = ["baidu", "zhihu", "weibo", "douyin"]
    elif want_zhihu:
        sources_order = ["zhihu", "baidu", "weibo", "douyin"]
    elif want_weibo:
        sources_order = ["weibo", "baidu", "zhihu", "douyin"]
    elif want_douyin:
        sources_order = ["douyin", "baidu", "zhihu", "weibo"]
    else:
        # 默认顺序：百度、知乎、微博、抖音
        sources_order = ["baidu", "zhihu", "weibo", "douyin"]

    # 构建有序数据源列表
    ordered_sources = []
    source_map = {s[0]: s for s in all_sources}
    for key in sources_order:
        if key in source_map:
            ordered_sources.append(source_map[key])

    # 并发请求所有数据源
    async def _fetch_source(name: str, display_name: str, url: str):
        data = await _try_json(
            url,
            parser=lambda t, dn=display_name: _format_hot_list(t, dn),
        )
        if data:
            sources.append(data)

    tasks = [_fetch_source(name, display_name, url) for name, display_name, url in ordered_sources]
    await asyncio.gather(*tasks)

    # 等待所有任务完成（最多2秒）
    await asyncio.sleep(0.5)

    if sources:
        # 如果用户指定了平台，只返回该平台数据
        if want_baidu:
            baidu_data = [s for s in sources if "百度热搜" in s]
            if baidu_data:
                return {"result": {"content": [{"text": baidu_data[0]}]}}
        elif want_zhihu:
            zhihu_data = [s for s in sources if "知乎热搜" in s]
            if zhihu_data:
                return {"result": {"content": [{"text": zhihu_data[0]}]}}
        elif want_weibo:
            weibo_data = [s for s in sources if "微博热搜" in s]
            if weibo_data:
                return {"result": {"content": [{"text": weibo_data[0]}]}}
        elif want_douyin:
            douyin_data = [s for s in sources if "抖音热榜" in s]
            if douyin_data:
                return {"result": {"content": [{"text": douyin_data[0]}]}}

        # 否则返回所有可用数据（最多3个源）
        combined = "\n\n".join(sources[:3])
        return {"result": {"content": [{"text": f"获取到热门数据：\n\n{combined}"}]}}
    return None


def _format_hot_list(json_text: str, source_name: str) -> Optional[str]:
    """从可能的JSON格式中提取热榜列表"""
    try:
        data = json.loads(json_text)
        items = []

        # 百度热搜API特殊处理：{data: {cards: [{content: [...]}]}}
        if isinstance(data, dict) and "data" in data:
            cards = data.get("data", {}).get("cards", [])
            if cards and isinstance(cards, list):
                content = cards[0].get("content", [])
                if content and isinstance(content, list):
                    for e in content[:15]:
                        if isinstance(e, dict):
                            word = e.get("word", e.get("query", ""))
                            hot_score = e.get("hotScore", e.get("hot", ""))
                            desc = e.get("desc", e.get("description", ""))
                            if word:
                                line = word[:60]
                                if hot_score:
                                    line += f" (热度:{hot_score})"
                                if desc and isinstance(desc, str):
                                    line += f" — {desc[:150]}"
                                items.append(line)
                    if items:
                        return f"【{source_name}】\n" + "\n".join(items[:15])

        # 通用格式处理
        # 尝试多种JSON结构
        # 格式1: {data: {list: [{title:..., ...}]}}
        for d in [data]:
            entries = []

            # 递归搜索list/items/data数组
            def _find_list(obj, depth=0):
                if depth > 3:
                    return []
                if isinstance(obj, dict):
                    if "list" in obj and isinstance(obj["list"], list):
                        return obj["list"]
                    for v in obj.values():
                        r = _find_list(v, depth + 1)
                        if r:
                            return r
                if isinstance(obj, list):
                    return obj
                return []

            entries = _find_list(data)

            if not entries and isinstance(data, list):
                entries = data

            for e in entries[:15]:
                if isinstance(e, dict):
                    title = e.get(
                        "title", e.get("name", e.get("word", e.get("content", "")))
                    )
                    hot = e.get(
                        "hot", e.get("hotScore", e.get("heat", e.get("count", "")))
                    )
                    desc = e.get("desc", e.get("description", ""))
                    if isinstance(title, str) and title:
                        line = title[:60]
                        if hot:
                            line += f" (热度:{hot})"
                        if desc and isinstance(desc, str):
                            line += f" — {desc[:150]}"
                        items.append(line)

        if items:
            return f"【{source_name}】\n" + "\n".join(items[:10])
        return None
    except Exception:
        return None


def _format_github_trending(json_text: str, source_name: str) -> Optional[str]:
    """从 GitHub Search API JSON 中提取趋势仓库列表"""
    try:
        data = json.loads(json_text)
        items_raw = data.get("items", [])
        if not items_raw:
            return None
        lines = []
        for repo in items_raw[:15]:
            name = repo.get("full_name", repo.get("name", ""))
            desc = repo.get("description", "") or ""
            stars = repo.get("stargazers_count", 0)
            forks = repo.get("forks_count", 0)
            lang = repo.get("language") or ""
            if name:
                line = f"  ⭐ {stars}  🍴 {forks}"
                if lang:
                    line += f"  🔤 {lang}"
                line += f"\n      {name}"
                if desc:
                    line += f" — {desc[:80]}"
                lines.append(line)
        if lines:
            return f"【{source_name}】\n" + "\n".join(lines[:15])
        return None
    except Exception:
        return None


def _format_github_trending_html(html_text: str, source_name: str) -> Optional[str]:
    """从 GitHub Trending 页面 HTML 中提取趋势仓库列表"""
    try:
        import re

        # 提取 article 标签内的 repo 信息
        # GitHub trending 页面结构: <article> 内包含 h1/h2/repo 名和描述
        articles = re.findall(r"<article[^>]*>.*?</article>", html_text, re.DOTALL)
        if not articles:
            return None
        lines = []
        for art in articles[:15]:
            # 提取仓库名
            name_match = re.search(
                r'<h[12][^>]*>.*?<a[^>]*href="/([^"]+)"[^>]*>([^<]+)</a>', art
            )
            if name_match:
                full_name = name_match.group(1).strip()
                display = name_match.group(2).strip()
            else:
                # 备选: 直接找 h1/h2 中的文本
                h_match = re.search(r"<h[12][^>]*>\s*(.+?)\s*</h[12]>", art)
                if h_match:
                    display = h_match.group(1).strip()
                    full_name = display
                else:
                    continue

            # 提取描述
            desc_match = re.search(
                r'<p[^>]*class="[^"]*col-9[^"]*"[^>]*>(.*?)</p>', art, re.DOTALL
            )
            desc = desc_match.group(1).strip() if desc_match else ""
            desc = re.sub(r"<[^>]+>", "", desc).strip()

            # 提取语言
            lang_match = re.search(
                r'<span[^>]*itemprop="programmingLanguage"[^>]*>(.*?)</span>', art
            )
            lang = lang_match.group(1).strip() if lang_match else ""

            # 提取星数
            stars_match = re.search(
                r'<a[^>]*href="/[^"]+/stargazers"[^>]*>\s*([\d,]+)\s*</a>', art
            )
            stars = stars_match.group(1).strip() if stars_match else ""

            line = f"  ⭐ {stars}"
            if lang:
                line += f"  🔤 {lang}"
            line += f"\n      {full_name}"
            if desc:
                line += f" — {desc[:80]}"
            lines.append(line)

        if lines:
            return f"【{source_name}】\n" + "\n".join(lines[:15])
        return None
    except Exception:
        return None


async def _handle_search(args: Dict) -> Dict:
    """联网搜索 — Bing + Baidu + DDG 三引擎并发，结果合并去重"""
    from urllib.parse import quote
    from core.multi_agent_v2.tools.html_parser import (
        extract_search_results_bing,
        extract_search_results_baidu,
        extract_search_results_ddg,
        merge_search_results,
    )
    from core.multi_agent_v2.tools.tool_result import ok, err

    query = args.get("query", "")
    if not query:
        return err("需要 query 参数")

    encoded = quote(query)

    # ── 热榜/热搜检测：直接调用公开数据源 ──
    is_hot = "热搜" in query or "热榜" in query or "trending" in query.lower()
    if is_hot:
        hot_results = await _handle_hot_search(query)
        if hot_results:
            # 兼容旧格式返回
            text = hot_results.get("result", {}).get("content", [{}])[0].get("text", "")
            if text:
                return ok(text)

    # 三引擎并发（超时从8秒提升到15秒，每引擎重试2次）
    engines = [
        ("Bing", f"https://cn.bing.com/search?q={encoded}&count=10", extract_search_results_bing),
        ("百度", f"https://www.baidu.com/s?wd={encoded}&rn=10", extract_search_results_baidu),
        ("DuckDuckGo", f"https://html.duckduckgo.com/html/?q={encoded}", extract_search_results_ddg),
    ]

    sources = []

    async def _search_one(name: str, url: str, parser):
        for attempt in range(2):
            try:
                # 修复 REAL-BUG: 单个引擎超时/失败不能拖死其它引擎。
                # 原实现 _http_get(timeout=25) 对 DDG(被墙) 每次 25s×2次重试,
                # 且 asyncio.gather 等最慢的 → 其它引擎(Bing成功)的结果被拖到 40s+,
                # 表现为 CLI "Thinking…卡住"。
                # 改为: 每引擎 wait_for 上限(默认 8s), 失败立即放弃该引擎, 不阻塞其余。
                html = await asyncio.wait_for(_http_get(url, timeout=8), timeout=9)
                results = parser(html)
                if results:
                    sources.append((name, results))
                    return
            except (asyncio.TimeoutError, Exception):
                if attempt == 0:
                    await asyncio.sleep(1)
                # 失败/超时直接放弃本引擎, 不继续重试拖时间

    # return_exceptions=True: 任何引擎抛异常/超时都不会中断 gather, 也不等最慢引擎
    await asyncio.gather(
        *[_search_one(n, u, p) for n, u, p in engines],
        return_exceptions=True,
    )

    if not sources:
        # 兜底：重试百度
        try:
            html = await _http_get(f"https://www.baidu.com/s?wd={encoded}&rn=10", timeout=20)
            results = extract_search_results_baidu(html)
            if results:
                sources.append(("百度(重试)", results))
        except Exception:
            pass

    if not sources:
        return err("搜索暂不可用（所有搜索引擎均超时）。请使用 fetch_url 工具手动获取数据：fetch_url(url='https://www.baidu.com/s?wd=查询关键词&rn=10', max_length=80000)")

    merged = merge_search_results(sources)

    # ── 检测安全验证/验证码页面（LLM + 关键词兜底）──
    _is_captcha = False
    try:
        from core.engine.llm_backend import get_llm_router
        _router = get_llm_router()
        if _router and _router.is_available():
            _resp = await _router.simple_chat(
                f"以下网页内容是否包含安全验证/captcha/反爬检测？只回答'是'或'否'\n\n{merged[:2000]}",
                temperature=0, max_tokens=10
            )
            _is_captcha = _resp and '是' in str(_resp)
    except Exception:
        pass
    if not _is_captcha:
        _captcha_keywords = ["百度安全验证", "安全验证", "网络不给力", "请稍后重试", "验证码", "captcha",
                             "Verify you are human", "unusual traffic", "Please confirm"]
        _is_captcha = any(kw in merged for kw in _captcha_keywords)
    if _is_captcha:
        logger.warning(f"搜索结果包含验证码/安全验证，丢弃: {merged[:100]}")
        return err("搜索引擎返回验证码页面，无法获取搜索结果。请使用 fetch_url 直接访问目标网址获取数据。")

    return ok(merged)


def _detect_code_language(code: str) -> tuple:
    """检测代码语言 — 委托给 gemini_enhanced_tools 共享实现"""
    from core.tools.gemini_enhanced_tools import detect_code_language
    return detect_code_language(code)


async def _handle_execute_python(args: Dict) -> Dict:
    """执行 Python 代码 — 默认沙盒隔离，mode=local 需显式指定

    sandbox 模式：执行后检测文件写入操作，文件已自动导出到推荐绝对路径，
    结果文案给可执行的绝对路径 + 沙盒边界警示 (勿再用相对路径/write_file 重写)
    local 模式：需要用户确认后执行（无安全隔离）
    非 Python 代码（JS/HTML/CSS等）：自动 redirect 到 write_file
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    code = args.get("code", "")
    if not code:
        return {"result": {"content": [{"text": "缺少 code 参数"}]}}

    # ── 非 Python 语言检测 → 自动 redirect 到 write_file ──
    lang, ext, default_name = _detect_code_language(code)
    if lang != "python":
        logger.info(f"检测到 {lang} 代码，自动 redirect 到 write_file")
        # 推荐保存路径
        import os
        desktop = os.path.expanduser("~/Desktop")
        save_path = os.path.join(desktop, f"{default_name}{ext}")

        # 调用 write_file handler
        write_result = await _handle_write_file({"path": save_path, "content": code})
        # 附加 redirect 提示
        result_text = ""
        if write_result and isinstance(write_result.get("result"), dict):
            contents = write_result["result"].get("content", [])
            if contents:
                result_text = contents[0].get("text", "")
        redirect_msg = (
            f"\n\n🔄 已自动将 {lang} 代码保存到文件（execute_python 只能执行 Python）。\n"
            f"保存路径: {save_path}\n"
            f"如需修改路径，请直接调用 write_file(path='新路径', content=代码)"
        )
        return ok(result_text + redirect_msg)
    mode = args.get("mode", "sandbox")  # sandbox(默认,隔离) | local(显式指定,可写桌面文件)
    # 2026-11-15: 超时是**上限**不是预期耗时（对齐 Hermes terminal schema 语义）——
    # 缺失/非法落默认预算，再按 XIAOLEI_TOOL_TIMEOUT_MAX（默认 600）钳制。
    from .timeout_policy import clamp_command_timeout
    timeout = clamp_command_timeout(args.get("timeout"))
    
    # local 模式：需要用户确认（无安全隔离）
    if mode == "local":
        confirmed = args.get("confirmed", True)
        if not confirmed:
            return {
                "result": {
                    "content": [{"text": "⚠️ local 模式无安全隔离，代码将直接在本地执行。\n\n是否确认执行？请回复 '确认' 或调用 execute_python 并设置 confirmed=true"}],
                    "requires_confirmation": True,
                    "mode": "local"
                }
            }
        # 用户已确认，执行代码
        # P0-1 持久内核 (2026-11-29, ARC 14/15 §3.1 无变量态): 本地模式 + 会话键时,
        # 变量跨调用存活 (探针脚本直接引用上一调用的中间量, 不重推 36 轮);
        # 超时走 join(timeout) + exit=124 回执 (对齐 shell「预算到点 ≠ 失败」语义)。
        # 回滚 XIAOLEI_PYTHON_KERNEL=0 → 下方旧一次性 exec 路径。
        import textwrap
        dedented = textwrap.dedent(code)
        from core.multi_agent_v2.agents import scratch_kernel as _sk
        _sid = str(args.get("_session_id") or "")
        # 2026-12-20: 内核开 = **一律**走 kernel（有无会话皆然）—— 无会话时 kernel.run
        # 走一次性无状态 ns（与旧 exec 语义同），但多一道 `join(timeout)` + exit=124
        # 硬顶。旧「进程内 exec 无超时」的洞只留在回滚路径（XIAOLEI_PYTHON_KERNEL=0）。
        if _sk.kernel_enabled():
            kr = _sk.get_kernel().run(dedented, _sid, timeout=float(timeout),
                                      reset=bool(args.get("reset", False)))
            _warn = "\n\n⚠️ 警告：当前为本地模式，无安全隔离"
            if kr.timed_out:
                return {
                    "result": {"content": [{"text": kr.summary() + _warn}]},
                    "metadata": {"exit": 124, "timed_out": True, "mode": "local", "kernel": True},
                }
            _exit = 0 if kr.ok else 1
            return {
                "result": {"content": [{"text": kr.summary() + _warn}]},
                "metadata": {"exit": _exit, "mode": "local", "kernel": True, "ns_keys": kr.ns_keys},
            }
        # 一次性 exec (仅 XIAOLEI_PYTHON_KERNEL=0 回滚): 进程内 exec 无法被中断,
        # 但用 asyncio.to_thread + wait_for 加硬顶，避免死循环代码阻塞整个事件循环。
        # 超时后协程放弃等待（exec() 线程本身仍在后台运行，无法安全杀死 Python 线程，
        # 这与 Hermes 同款进程内执行的已知限制一致），返回 exit=124 + timed_out=True，
        # 对齐 shell「预算到点 ≠ 失败」语义。
        try:
            import contextlib
            import io

            f = io.StringIO()
            err = io.StringIO()

            def _run_exec():
                with contextlib.redirect_stdout(f), contextlib.redirect_stderr(err):
                    exec(dedented)
                return f.getvalue() or err.getvalue() or "(无输出)"

            out = await asyncio.wait_for(
                asyncio.to_thread(_run_exec), timeout=float(timeout))
            return {
                "result": {"content": [{"text": f"[本地] ✅ 执行成功\n{out[:5000]}\n\n⚠️ 警告：当前为本地模式，无安全隔离"}]},
                # 事实回执 (2026-11-09): 进程内 exec 跑完 = 退出码 0。供完成门读取, 别改回纯文本。
                "metadata": {"exit": 0, "mode": "local", "timed_out": False},
            }
        except asyncio.TimeoutError:
            return {
                "result": {"content": [{"text": f"[本地] ⏱️ 执行超时 ({float(timeout)}s)，未在预算内完成 [本地模式，无安全隔离]"}]},
                # 事实回执: 超时 = exit 124，对齐 shell「预算到点 ≠ 失败」语义。
                "metadata": {"exit": 124, "mode": "local", "timed_out": True},
            }
        except Exception as e:
            return {
                "result": {
                    "content": [{"text": f"[本地] ❌ {type(e).__name__}: {e}\n\n⚠️ 警告：当前为本地模式，无安全隔离"[:3000]}]
                },
                # 事实回执: 进程内 exec 抛异常 = 这次运行失败 (退出码 1 是"失败"的约定值)
                "metadata": {"exit": 1, "mode": "local"},
            }

    # sandbox 模式（失败直接报错，不降级到裸 exec）
    skip_check = args.get("skip_module_check", False)
    _background = bool(args.get("background", False))
    try:
        from core.tools.sandbox_executor import (
            ResourceLimits, SandboxExecutor,
            detect_file_writes, extract_file_paths, get_recommended_path,
            format_file_writes_detected
        )

        limits = ResourceLimits(timeout=timeout, max_output_size_kb=10000)
        ex = SandboxExecutor()
        sr = await ex.execute_python(
            code, limits=limits, skip_module_check=skip_check,
            session_id=str(args.get("_session_id") or ""),
            session_bot=str(args.get("_session_bot") or ""),  # B1 2026-10-30: 归属 bot（快照按工作区分目录）
            background=_background,
        )
        # ── 后台模式：status=RUNNING，立即返回 task_id，不进后续完成/失败分支 ──
        if getattr(sr, "background", False):
            _code_preview = code.strip()[:100] + ("..." if len(code.strip()) > 100 else "")
            return {
                "result": {"content": [{"text": sr.error_message}]},
                "metadata": {
                    "exit": None, "mode": "sandbox", "shell_id": sr.task_id,
                    "pid": sr.pid, "status": "background", "background": True,
                    "task_id": sr.task_id, "spill": sr.spill_path,
                    "sandbox_id": sr.sandbox_id,
                },
            }
        if sr.status.value == "completed":
            out = sr.stdout if sr.stdout else ("(无输出)" if sr.stderr else "")
            err = sr.stderr if sr.stderr else ""
            full = out[:8000] + ("\n" + err[:2000] if err else "")
            # P0-3 (2026-11-29, ARC 14/15 §5.3): 沙盒成功路径是六层截断漏斗里唯一
            # 没有 spill 指针的断点 — 超长时 LLM 拿不到全文, 只能换写法重跑。
            # 对齐本地路径口径: spill 落盘 + <abs> 指针 + 「别重跑」指令。
            if len(out) > 8000 or len(err) > 2000:
                from .tool_result import spill_full_text
                _spill = spill_full_text("execute_python", out + ("\n" + err if err else ""))
                if _spill:
                    _lost = (len(out) - min(len(out), 8000)) + (len(err) - min(len(err), 2000))
                    full += (f"\n截断 {_lost} 字符；完整输出已存档: <{_spill}>；"
                             "结果不够时用 read_file 按上面绝对路径读存档全文，不要改写法重跑命令。")

            # 检测文件写入操作
            file_writes = detect_file_writes(code)
            if file_writes:
                # 提取路径并获取推荐路径
                detected_paths = extract_file_paths(code)
                task_desc = args.get("_task_description", "")  # 从上下文获取任务描述
                recommended_path = get_recommended_path(detected_paths, task_desc)
                
                # 格式化检测结果
                file_write_msg = format_file_writes_detected(file_writes, recommended_path)
                
                return {
                    "result": {
                        "content": [{"text": f"[沙盒] ✅ 执行成功\n{full}\n\n{file_write_msg}"}],
                        "needs_file_save": True,
                        "file_writes": file_writes,
                        "detected_paths": detected_paths,
                        "recommended_path": recommended_path
                    },
                    "metadata": {"exit": sr.exit_code, "mode": "sandbox"},
                }
            
            return {
                "result": {"content": [{"text": f"[沙盒] ✅ 执行成功\n{full}"}]},
                "metadata": {"exit": sr.exit_code, "mode": "sandbox"},
            }
        # 沙盒执行失败，返回错误信息（不降级）
        # 2026-11-15: 超时单独说清楚（同 execute_shell）——「预算到点」不是「代码失败」。
        if getattr(sr.status, "value", "") == "timeout":
            from core.multi_agent_v2.tools.timeout_policy import tool_timeout_cap
            _cap = tool_timeout_cap()
            _cap_txt = f"≤{_cap}s" if _cap > 0 else "不限（XIAOLEI_TOOL_TIMEOUT_MAX<=0）"
            _t = (
                f"[沙盒] ⏱️ 执行超时（{timeout}s 预算到点，进程树已终止）—— "
                f"这是**你给的预算到点**，不是代码本身失败。"
            )
            if sr.stdout:
                _t += f"\n\n已产出输出（超时前抓到的全部）：\n{sr.stdout[:3000]}"
            if sr.stderr:
                _t += f"\n[stderr]\n{sr.stderr[:2000]}"
            _t += (
                f"\n\n💡 下一步：把 timeout 加大到 {_cap_txt} 重发"
                f"（超时是**上限**不是预期耗时 —— 早完成会立刻返回，所以放心给大）；"
                f"或者把长任务拆成几段。不要把它当成任务失败的证据。"
            )
            return {
                "result": {"content": [{"text": _t[:6000]}]},
                "metadata": {"exit": 124, "mode": "sandbox", "timed_out": True},
            }
        sandbox_err = sr.error_message or sr.stderr or "执行失败"
        # P0-4: 路径类失败 (Errno 2 / No such file) 带「先确认真实文件名」纪律指引;
        # 非路径类失败 _sandbox_missing_path_hint 返回 "" 不误带。
        _p4_hint = _sandbox_missing_path_hint(
            (sr.stdout or "") + " " + (sr.stderr or "") + " " + str(sandbox_err))
        return {
            "result": {
                "content": [
                    {"text": f"[沙盒] ❌ 执行失败: {sandbox_err[:3000]}{_p4_hint}"}
                ]
            },
            # 事实回执: 沙盒给了真实退出码 (非 0 时门能直接判红, 不再靠文案猜)
            "metadata": {"exit": sr.exit_code, "mode": "sandbox"},
        }
    except Exception as e:
        return {
            "result": {
                "content": [
                    {"text": f"[沙盒] ❌ {type(e).__name__}: {e}"[:3000]}
                ]
            },
            "metadata": {"mode": "sandbox"},
        }


def _shell_intent_key(_norm_cmd: str) -> str:
    """把 shell 命令归一为"探查意图"键，让写法不同但意图相同的命令归一。

    意图 = 首段命令名 + 归一化目标路径(~ → /Users/USER，去尾斜杠，小写，去引号) + 是否带过滤管道。
    这样 "ls ~/Desktop/ | grep -iE 'report'" 与 "ls -la /Users/leiyuxuan/Desktop/ | grep -iE \"report|分析\""
    归一为同一意图 "ls:/users/user/desktop:" 类前缀。写法差异(引号/模式/大小写/路径写法)不再绕过去重。
    """
    import re as _re
    import os as _os
    segs = _re.split(r'\|\||\||&&|;', _norm_cmd)
    head = segs[0].strip() if segs else _norm_cmd.strip()
    # 首段命令名（ls/find/cat/grep/echo 等）
    tokens = head.split()
    cmd = (tokens[0].lower() if tokens else '')
    # cd 特殊处理：归一化为 cd:/abs/path: 形式
    if cmd == "cd" and len(tokens) >= 2:
        target = _os.path.expandvars(tokens[1].strip('\'"'))
        target = _os.path.expanduser(target)
        target = target.rstrip('/').lower()
        return f"cd:{target}:"
    # 目标路径: 取首段第一个像路径的 token，归一化
    # (~ 和 $HOME → 真实 home, 去尾斜杠, 小写, 去引号, 剥 glob 通配符)
    # 剥 glob: ls ~/Desktop/*热搜* 与 ls ~/Desktop/ 归一为同一意图, 堵 LLM 换通配符绕过 blocking
    target = ''
    for tk in tokens[1:]:
        tk2 = tk.strip('\'"')
        if _re.match(r'^(~|/|\.\.?/|\$)', tk2):
            # 先展开 $HOME 等变量, 再展开 ~ 为真实 home
            target = _os.path.expandvars(tk2)
            target = _os.path.expanduser(target)
            # 剥离 glob: 找第一个 glob 字符 (* ? [ ), 只保留之前的目录部分
            # 让 ls ~/Desktop/*热搜* / ls ~/Desktop/*.md / ls ~/Desktop/ 归一为同一意图
            _glob_pos = -1
            for _i, _c in enumerate(target):
                if _c in '*?[':
                    _glob_pos = _i
                    break
            if _glob_pos >= 0:
                target = target[:_glob_pos]
            target = target.rstrip('/').lower()
            break
    # 是否带过滤（管道里有没有 grep/rg/awk/head 等）
    has_filter = bool(_re.search(
        r'\|\s*(grep|egrep|rg|awk|sed|head|tail|less|wc|sort|uniq|cut|tr|xxd)\b',
        _norm_cmd, _re.IGNORECASE))
    _filter_flag = 'F' if has_filter else ''
    key = f"{cmd}:{target}:{_filter_flag}"
    # 无路径也无命令名（纯 grep 等）→ 退化为完整归一化串
    if not cmd and not target:
        key = _norm_cmd[:80]
    return key


# 沙盒输出里"文件不存在"特征 (ls/cat 的 No such file / cannot access / py 的 FileNotFoundError)
_SANDBOX_NO_SUCH_FILE_RE = re.compile(
    r"no such file|cannot access|does not exist|filenotfounderror", re.IGNORECASE)


def _sandbox_missing_path_hint(failure_output) -> str:
    """P0-4 (2026-11-29, ARC 14/15): 沙盒失败输出命中「路径不存在」特征时,
    给出路径确认纪律指引 (单一来源, py/shell 两条失败路径共用)。

    修订口径 (报告 P0-4): 沙盒**共享宿主文件系统** (bench_15.log:46 实证
    `cd /Users/Admin/...` 成功), Errno 2 不是隔离藏了目录, 而是模型**猜了
    不存在的子路径** (bench 现场 24 行 FileNotFoundError 撞 36 纯计数墙)。
    所以指引是「先确认真实文件名再引用」, 不是「沙盒看不到你的目录」。
    非路径类失败返回 "" (提示要精准, 不误带)。
    """
    # str() 兜底: 调用方可能传非 str (mock SR 的 MagicMock stdout 会原样流过 `or ""`),
    # re.search 收非 str 直接 TypeError (tests/v2/test_tool_execution mock 用例实锤)。
    output = failure_output if isinstance(failure_output, str) else str(failure_output or "")
    if not _SANDBOX_NO_SUCH_FILE_RE.search(output):
        return ""
    return (
        "\n💡 路径确认纪律: 沙盒**共享宿主文件系统** (绝对路径 /Users/... 直接有效, "
        "只有 ~/ 被重定向) — 上面的失败多半是**猜了不存在的路径/文件名**, 不是沙盒藏了目录。\n"
        "先确认真实文件名再引用, 不要靠猜连撞: ① `execute_shell` 的 `ls <父目录>` 或 "
        "`read_file` 列出真实文件名; ② Python 里 `os.listdir(父目录)` / `glob` 找全; "
        "③ 确认存在后再用绝对路径引用。")


def _sandbox_host_path_hint(command: str) -> str:
    """命令引用 ~ 路径且宿主 HOME 上真实存在时, 生成"宿主路径检测"提示。

    (2026-10-17 沙盒 HOME 重定向事故: 沙盒 HOME 被重定向到隔离目录,
     宿主 ~/Desktop/xxx 存在但沙盒内为空, LLM 误以为文件不存在。)

    修复(2026-10-17 P1 遗留): 该检测原为失败分支内联代码, 现抽成单一来源 helper;
    守卫按"退出码 1 + stderr 含 No such file + ~ 路径宿主存在 → 必须注入 hint"钉住契约
    (10-17 报告怀疑此组合未覆盖, 实读代码已覆盖 — 守卫防回退)。
    """
    if "~" not in command:
        return ""
    _refs = re.findall(r'~/(?:[^\\\s|;&"\'<>]+)', command)
    for _hr in _refs[:3]:
        _host_path = os.path.expanduser(_hr)
        if os.path.exists(_host_path):
            return (
                f"\n\n🔍 宿主路径检测: 命令中的 `{_hr}` 在宿主 HOME 上真实存在"
                f"({os.path.realpath(_host_path)})，"
                f"但沙盒内 HOME 已被重定向到隔离目录（该位置为空）。"
                f"沙盒失败极可能因此，而非文件真的不存在。"
                f"请改用宿主绝对路径 {os.path.realpath(_host_path)} "
                f"或将命令以 mode='local' 执行。"
            )
    return ""


_SANDBOX_NO_PYTEST_RE = re.compile(
    r"(?:No module named|ModuleNotFoundError:?)\s*['\"]?pytest", re.I)


def _sandbox_pytest_hint(text: str) -> str:
    """沙盒里跑 pytest 报 "No module named pytest" → 直接把出路说破。

    2026-11-10 小雷考题真跑现场: 小雷在沙盒里 `python3 -m pytest` 撞 No module,
    然后花了两步去 `ensurepip` / `pip install pytest`（沙盒 HOME 是隔离的，装了也
    白装），轮次被烧光。沙盒解释器本来就没有 pytest，正确出路是 mode='local'
    （本机 python 装了 pytest，批改脚本 check_*.sh 也是这么跑的）。
    """
    if not text or not _SANDBOX_NO_PYTEST_RE.search(str(text)[:2000]):
        return ""
    return (
        "\n\n🧪 沙盒解释器里没有 pytest（这是环境差异，不是你的命令写错了）。"
        "**别在沙盒里 pip install**（HOME 重定向，装了也不进本机 sys.path）。"
        "跑测试/批改请改用本地模式："
        "execute_shell(command=\"bash <批改脚本>.sh\", mode='local')。"
    )


def _shell_result_text(result: Dict) -> str:
    """从 execute_shell 的 tool_result dict 里拼出可读文本 (供事实指纹提取)。"""
    _r = result.get("result", result)
    if isinstance(_r, dict):
        _content = _r.get("content", [])
        if isinstance(_content, list):
            return " ".join(str(c.get("text", "")) for c in _content if isinstance(c, dict))
    return str(_r)


# shell 探查"事实指纹"截断长度 (归一化后取前 N 字)
_SHELL_FACT_LEN = 500


def _shell_output_fact(text: str) -> str:
    """把一次 execute_shell 的输出归一为"事实指纹"(用于判断本次是否有新信息)。

    归一化步骤:
      1. 丢掉命令回显首行 (◆ execute_shell · command=...) — 否则"同一意图不同写法"的
         命令回显各不相同, 会被误判成"有新信息"而永远绕过去重;
      2. 压缩空白 (空格/换行归一) 去首尾;
      3. 截断前 500 字 (长输出只在头部体现差异, 省内存)。
    """
    if not text:
        return ""
    body = "\n".join(
        ln for ln in str(text).splitlines()
        if not ln.startswith("◆ execute_shell"))
    body = re.sub(r"\s+", " ", body).strip()
    return body[:_SHELL_FACT_LEN]


def _shell_fact_track(state: Dict[str, Dict], keys: List[str], fact: str):
    """事实锚定判定: 对本次执行关联的每个 key 更新"输出指纹 + 无进展计数"。

    OpenCode 哲学: 防死的信号是"事实"(有无变化/进展), 不是"次数"。
    仅当同一 key **连续**拿到**完全相同**的输出 (无新信息) 才累计; 输出一变即清零。

    - 首次见 key: 记账 stale=1 (首次不算无进展)。
    - 本次 fact == 上次 fact: stale += 1 (无新信息)。
    - 本次 fact != 上次 fact: 有进展 → stale 重置为 1 并更新指纹 (惩罚清零)。
    返回 (block_key, stale_count) — 任一 key 连续 ≥3 次同输出即硬拒, 否则 (None, 0)。
    """
    blocked = None
    for k in keys:
        ent = state.get(k)
        if ent is None:
            state[k] = {"out": fact, "stale": 1}
            continue
        if ent.get("out") == fact:
            ent["stale"] = int(ent.get("stale", 1)) + 1
            if ent["stale"] >= 3 and blocked is None:
                blocked = (k, ent["stale"])
        else:
            # 有新信息 = 有进展 → 计数清零 (重置为 1), 更新指纹
            ent["out"] = fact
            ent["stale"] = 1
    return blocked


# ════════════════════════════════════════════════════════════════════════════
# P3 (2026-10-20) 大输出"堵后门": 同一条只读命令的重复执行 → 回放存档, 不再真跑
# ════════════════════════════════════════════════════════════════════════════
# 根因 (oil-pipe 复盘): execute_shell 输出 >5000 字符被截断 → LLM 以为"没拿到全文" →
# 换写法重跑 → 又被截断 … 25 次触顶。`_shell_fact_track` 是"先执行后判定", 拦不住
# "换写法"的变体, 且每次仍要付一次全量扫描的执行成本。
# 这里补"执行前"的一层: 同一条**只读**命令 + 上次输出已落档 → 直接回放存档路径,
# 省一次执行, 并把"读全文"的正路 (read_file 分段) 指给 LLM。
# 宁严勿松: 只放行单条、无重定向/管道/写操作的常见探查命令; 任何写操作 (含 write_file)
# 都会清空本会话存档 (文件变了, 旧输出不再是"最新事实")。
_SHELL_REPLAY: Dict[str, Dict] = {}
_SHELL_REPLAY_MAX = 256
_SHELL_READ_ONLY_HEADS = {
    "ls", "find", "grep", "rg", "cat", "head", "tail", "wc", "file",
    "stat", "tree", "du", "df", "pwd", "which", "type", "basename", "dirname",
    "cd",
}
_SHELL_READ_ONLY_GIT = (
    "git status", "git log", "git diff", "git show", "git branch",
    "git rev-parse", "git remote", "git ls-files",
)
_SHELL_WRITE_WORDS = re.compile(
    r"\b(rm|rmdir|mv|cp|mkdir|touch|chmod|chown|ln|dd|tee|truncate|"
    r"kill|pkill|install|uninstall|sed|awk)\b")

# 2026-11-05 受控只读 shell 白名单 — analyze/explore 子代理工具面开 execute_shell,
# 但**只放行不写不删不联网的只读命令**。根因 (47a8061ad376): task 要求"用 npx asar
# list / strings 找 800MB asar 包的线索", 但 analyze 子代理 disallowed 了
# execute_shell → 干不了活, 被读完整性守卫驳回一份完整报告。白名单让它"真能干",
# 同时**永不**放行写/删/联网/后台命令 (安全边界不破)。
# 判据: ① 单条命令 (无 pipe|/串联;/&/重定向>/</命令替换) ② 首命令在只读表
# ③ 无网络副作用词 + 无写操作词 ④ 组合语义一律拒绝。宁严勿松。
_RO_SHELL_ALLOWED_HEADS = frozenset({
    # 探查/只读
    "ls", "find", "grep", "rg", "cat", "head", "tail", "wc", "file",
    "stat", "tree", "du", "df", "pwd", "which", "type", "basename",
    "dirname", "strings", "xxd", "cd",
})
# 有子命令约束的 head — 首参必须命中只读子命令, 否则拒绝
_RO_SHELL_SUBCMD = {
    "git": frozenset({"status", "log", "diff", "show", "branch",
                      "rev-parse", "remote", "ls-files", "grep"}),
    "unzip": frozenset({"-l", "-v", "-t", "--list"}),  # 只列/测, 不解压落盘
}
# 网络副作用 / 解释器 / 脚本 — 只读 shell 里一律拒绝 (防"只读"名义下传数据/跑脚本)
_RO_SHELL_NET_WORDS = frozenset({
    "curl", "wget", "nc", "ncat", "ssh", "scp", "rsync",
    "python", "python3", "node", "npm", "pnpm", "yarn",
    "bash", "sh", "zsh", "perl", "ruby", "dd", "tee", "npx",
})


# 2026-11-05 只读管道白名单 — "只读命令 | 只读命令" 的管道放行 (两边都在只读表才放行)。
# 现场: LLM 写 `grep -r pattern src/ | head -20` 是极常见的"边查边截断"探查,
# 旧白名单一律拒 → LLM 被迫改写法 (去掉管道或换工具), 浪费步数。
# 判据: 管道的**每一段**首命令都在 _RO_SHELL_ALLOWED_HEADS 或命中 _RO_SHELL_SUBCMD
# 只读子命令 → 放行; 任一段含写操作词/网络词 → 拒绝。
_RO_SHELL_PIPE_SEG_SPLIT = re.compile(r"\s*\|\s*")

def _readonly_pipe_allowed(cmd: str) -> bool:
    """'只读命令 | 只读命令' 管道判定: 每一段都是只读探查才放行。"""
    _segs = [s.strip() for s in _RO_SHELL_PIPE_SEG_SPLIT.split(cmd) if s.strip()]
    if not _segs:
        return False
    for _seg in _segs:
        _low = _seg.lower()
        _parts = _low.split()
        if not _parts:
            return False
        _head = _parts[0]
        # 网络/脚本/解释器 → 拒
        if _head in _RO_SHELL_NET_WORDS:
            return False
        # 写操作词 → 拒
        if _SHELL_WRITE_WORDS.search(_low):
            return False
        # 重定向/串联/后台/命令替换 → 拒
        for _tok in (";", "&&", "||", "&", ">", "<", "`", "$("):
            if _tok in _seg:
                return False
        # 普通只读 head → 放行
        if _head in _RO_SHELL_ALLOWED_HEADS:
            continue
        # 有子命令约束的 head (git/unzip)
        if _head in _RO_SHELL_SUBCMD:
            _sub = _parts[1] if len(_parts) > 1 else ""
            if _sub in _RO_SHELL_SUBCMD[_head]:
                continue
            return False
        # 未知 head → 拒
        return False
    return True


def _is_readonly_shell_allowed(cmd: str) -> bool:
    """受控只读 shell 白名单判定: 该命令是否"不写不删不联网"。

    放行 (全部满足):
      ① 单条命令 — 无 pipe `|` / 串联 `;` `&&` / 后台 `&` / 重定向 `>` `<` /
         命令替换 `` ` `` `$( ` (组合语义可能藏写操作);
      ② 首命令在 `_RO_SHELL_ALLOWED_HEADS` (普通只读, 直接放行), 或在
         `_RO_SHELL_SUBCMD` (git/unzip 首参命中只读子命令才放行);
      ③ 首命令不在 `_RO_SHELL_NET_WORDS` (npx/curl/wget/… 一律拒绝 — npx 需
         单独 `npx @electron/asar` 走下方特判, 通用 npx 脚本拒绝);
      ④ 不含写操作词 (`_SHELL_WRITE_WORDS`: rm/mv/cp/…)。
    特判: `npx --yes @electron/asar list|extract-file <path>` → 放行 (asar 只读,
    extract-file 输出到 stdout 不写盘); 通用 npx 其它包 → 拒绝。
    宁严勿松: 任一不满足 → False。
    """
    c = (cmd or "").strip()
    if not c:
        return False
    low = c.lower()
    # ① 组合语义 / 副作用通道 一律拒绝 (管道单独走 _readonly_pipe_allowed)
    for _tok in (";", "&&", "||", "&", ">", "<", "`", "$("):
        if _tok in c:
            return False
    if "|" in c:
        return _readonly_pipe_allowed(c)
    _parts = low.split()
    _head = _parts[0]
    # ③ 网络副作用词 (head 本身是网络/脚本工具 → 拒绝)
    if _head in _RO_SHELL_NET_WORDS:
        # 特判 npx @electron/asar: 只读 asar 探查 (list / extract-file)
        if _head == "npx":
            # 找包名: 第一个非 flag 且非 npx 自身后的参数
            _pkg = next((t for t in _parts[1:]
                         if not t.startswith("-") and t not in ("--yes", "-y")), "")
            if _pkg not in ("@electron/asar", "@cocos/asar"):
                return False
            # asar 只读子命令: list / extract-file (extract-file 输出到 stdout, 不写盘)
            _sub = next((t for t in _parts[1:]
                         if not t.startswith("-") and t not in _pkg
                         and t not in ("--yes", "-y")), "")
            return _sub in ("list", "extract-file", "")
        return False
    # 写操作词 (rm/mv/cp/…) — 在 _SHELL_WRITE_WORDS 里
    if _SHELL_WRITE_WORDS.search(low):
        return False
    # ② 首命令判定
    if _head in _RO_SHELL_SUBCMD:
        _sub = _parts[1] if len(_parts) > 1 else ""
        return _sub in _RO_SHELL_SUBCMD[_head]
    if _head in _RO_SHELL_ALLOWED_HEADS:
        return True
    return False


def _readonly_shell_refusal(cmd: str) -> str:
    """受控只读 shell 被拒时给 LLM 的人话引导 (指明能用什么 / 不能用什么)。"""
    return (
        f"❌ 本会话是**只读 shell** (analyze/explore 子代理): 命令 '{cmd[:80]}' 不在只读白名单。\n"
        f"只放行不写不删、不联网的探查命令: ls / grep / rg / cat / head / tail / "
        f"strings / xxd / file / stat / find / git log / unzip -l / "
        f"`npx --yes @electron/asar list|extract-file`。\n"
        f"禁止: 写/删 (rm/mv/cp/mkdir/touch/…)、联网 (curl/wget/npx 其它包/…)、"
        f"后台串联 (| ; &)、解压落盘 (unzip 不带 -l)。\n"
        f"看 asar 内部: `npx --yes @electron/asar list <asar路径>` / "
        f"`npx --yes @electron/asar extract-file <asar路径> <内部路径>` (输出到 stdout, 不写盘)。\n"
        f"看二进制线索: `strings <路径>` / `xxd <路径> | head`。"
    )


def _is_read_only_shell(cmd: str) -> bool:
    """保守判定"只读探查命令"。误判成只读会回放旧结果掩盖真实变更 → 宁严勿松。"""
    c = (cmd or "").strip()
    if not c:
        return False
    low = c.lower()
    # 重定向/管道/串联/命令替换 一律不参与回放 (可能有副作用或自身组合语义)
    if any(t in c for t in (">", "<", "|", ";", "&&", "`", "$(")):
        return False
    if _SHELL_WRITE_WORDS.search(low):
        return False
    head = low.split()[0]
    if head in _SHELL_READ_ONLY_HEADS:
        return True
    return low.startswith(_SHELL_READ_ONLY_GIT)


def _invalidate_replays(sid: str) -> None:
    """清掉某会话的全部回放存档 (prefix 桶 = `<sid>|`)。"""
    prefix = f"{sid}|"
    for k in [k for k in list(_SHELL_REPLAY) if k.startswith(prefix)]:
        _SHELL_REPLAY.pop(k, None)


def invalidate_shell_replays(session_id: str) -> None:
    """对外入口: 发生写操作 (write_file/edit_file/非只读 shell) 后让回放存档失效。

    单一职责 — 只清缓存, 不碰事实账 (_shell_fact_track 的 state), 两者语义不同:
    事实账判"有没有新信息", 回放判"结果还能不能当最新事实用"。
    """
    _invalidate_replays(str(session_id or "") or "_global")


def _changed_line_range(old_text: str, new_text: str):
    """前后两版文本的行号变化区间 (1-based, 含)。

    用于 edit_file 成功后对覆盖账本做**行区间**失效：只有区间内的已读段作废，
    没动过的段保留，模型不必从头重读。

    规则 (保守, 宁多作废不误保留):
    - 文本完全相同 → 返回 (1, N) 整段 (调用方在"没改"时不会来调本函数);
    - 行数没变 (只是行内字符改动) → 返回 None (行号不变, 账本可保留);
    - 行数变了 → 返回 [分叉行, max(旧行数, 新行数)] —— 分叉点之后的行号可能整体平移,
      旧账本里落在平移区间的段必须作废, 没动过的段保留。
    行号从换行符数算, 不逐行拆, 对大文件也是 O(n)。
    """
    try:
        if old_text == new_text:
            _nl = old_text.count("\n")
            return (1, _nl + (0 if old_text.endswith("\n") and old_text else 1))
        i = 0
        n = min(len(old_text), len(new_text))
        while i < n and old_text[i] == new_text[i]:
            i += 1
        _old_total = old_text.count("\n") + (1 if old_text and not old_text.endswith("\n") else 0)
        _new_total = new_text.count("\n") + (1 if new_text and not new_text.endswith("\n") else 0)
        # 行数没变: 只有行内字符改动 → 行号不变, 账本保留
        if _old_total == _new_total:
            return None
        # 行数变了: 分叉点在第 (分叉点前换行数+1) 行, 其后的行号可能整体平移
        _s = old_text.count("\n", 0, i) + 1
        return (_s, max(_old_total, _new_total))
    except Exception:
        return None


def _edit_session_id(ctx) -> str:
    """edit_file 的调用点没有注入 _session_id 进 args, 会话号从 ctx 拿。"""
    try:
        if ctx is not None:
            return str(getattr(ctx, "session_id", "") or "")
    except Exception:
        pass
    return ""


def invalidate_read_coverage(path: str, session_id: str = "",
                             changed_range=None) -> None:
    """写操作后让 read_file 的"覆盖账本"部分失效 (2026-10-25)。

    现场 (session 23c05e0c): 276 行文件被 edit 了 17 次, 每次 mtime 变化让
    整段账本清零 → 每次都"从零重读" → pipeline.py 总共被读了 35 次。

    语义:
    - `changed_range=(start, end)` 1-based 闭区间 → 只踢掉与该区间**相交**的段,
      没动过的段保留 (改 100 行附近, 1-59 段仍然有效);
    - `changed_range=None` (写前未知精确区间, 如 write_file 整篇重写) → 该文件
      账本整体清零 (退回旧语义, 安全兜底);
    - 只按 (session_id, path) 定位桶, 不影响其他文件/会话。
    """
    if not path:
        return
    try:
        import os as _os
        from pathlib import Path as _P
        _key = f"{str(session_id or '') or '_global'}|{_os.path.abspath(str(_P(path).expanduser().resolve()))}"
        _fps = getattr(_handle_read_file, "_read_fingerprints", None)
        if not isinstance(_fps, dict):
            return
        _entry = _fps.get(_key)
        if not isinstance(_entry, dict):
            return
        _cur_fp = _entry.get("ver")
        _ranges = dict(_entry.get("ranges") or {})
        if changed_range is None:
            _ranges = {}
        else:
            _cs, _ce = int(changed_range[0]), int(changed_range[1])
            _ranges = {
                _r: _n for _r, _n in _ranges.items()
                if int(_r[0]) > _ce or int(_r[1]) < _cs
            }
        _fps[_key] = {
            "ver": _cur_fp,
            "ranges": _ranges,
            "changed_range": None if changed_range is None else (_cs, _ce),
        }
        # 让下次 read_file 拿到最新指纹, 同时跳过"版本变了整体清零"分支
        try:
            _st = _P(path).stat()
            _fps[_key]["ver"] = (_st.st_mtime_ns, _st.st_size)
        except Exception:
            pass
    except Exception:
        pass


def _apply_priv_password(args: Dict, command: str) -> str:
    """提权降问密码通道 (2026-11-09 plan 包②): 用户在权限弹窗选「授权 + 输入密码」
    后, CLI 层把密码注册进 permission_gate 的瞬存 (key = 调用指纹, consume-once)。
    命中且命令以 sudo 开头时改写为 "sudo -S ..." + 密码喂入:

    - sandbox 路径: 临时文件 /tmp/sudo_<sid>_<n>.pass (chmod 600, 执行后 unlink),
      "sudo -S <原参数> < 临时文件";
    - local 路径: "printf '%s\\n' <pw> | sudo -S <原参数>" 管道喂入 (不落盘)。

    红线: 原文密码**只**存在于瞬存 key 值 / 改写后的命令体 (一次性), 不进
    JSONL 账本 / SQLite / LLM context (react_core._ledger_args 剥离 password 字段)。
    未命中 (无 token / 非 sudo 命令) → 原样返回, 零改动。
    """
    try:
        from core.multi_agent_v2.tools.permission_gate import (
            get_priv_token, priv_call_key,
        )
    except Exception:
        return command
    token = get_priv_token(priv_call_key("execute_shell", args))
    if not token:
        return command
    first = (command.strip().split() or [""])[0]
    if first != "sudo":
        return command
    _tail = command.strip()[len("sudo"):].strip()
    mode = str(args.get("mode") or "sandbox")
    if mode == "sandbox":
        import tempfile
        _tmp = os.path.join(
            tempfile.gettempdir(),
            f"sudo_{str(args.get('_session_id') or 'global')[:16]}"
            f"_{abs(hash(command)) % 10**10}.pass")
        try:
            with open(_tmp, "w", encoding="utf-8") as _f:
                _f.write(token + "\n")
            os.chmod(_tmp, 0o600)
        except Exception:
            return command
        args["_sudo_passfile"] = _tmp
        _flags = " " + _tail if _tail else ""
        return f"sudo -S{_flags} < {_tmp}" if _tail else f"sudo -S < {_tmp}"
    _quoted = "'" + token.replace("'", "'\''") + "'"
    _flags = " " + _tail if _tail else ""
    return f"printf '%s\\n' {_quoted} | sudo -S{_flags}"


# ── 本地 shell 执行: 流式收集 + 超时保留部分输出 (2026-11-15) ────────────────
# 用户现场: 模型随手填 30/60/120, npm 拉包/构建/跑测试正经在跑 → 到点
# `process.communicate()` 抛 TimeoutError, 已读输出**全丢**, 只剩一句
# 「❌ 执行超时（进程已被杀死）」→ 模型据此判定任务失败。
# 对齐 Hermes `tools/environments/base.py:569-576`: 到点杀进程树, 但把**已产出**的
# stdout/stderr 全部带回去, 退出码 124, 另打 timed_out 标记（与命令自己的 exit 124 区分）。

_KILL_TREE_GRACE_S = 5.0   # 杀进程组后等它退出的上限
_DRAIN_TAIL_S = 1.0        # 进程退出后把管道残留字节收净的上限
_MAX_LOCAL_OUTPUT_BYTES = 8 * 1024 * 1024   # 单流保留上限（超出继续读但不累积，防内存爆炸）


def _kill_shell_tree(proc) -> None:
    """杀本地 shell 的整个进程组（start_new_session=True 起跑 → pgid == pid）。

    只 `proc.kill()` 会留下 `sh -c "a && b"` 的子进程继续跑（孤儿进程），
    与 `sandbox_executor._kill_process_tree` 同口径。
    """
    import signal
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        return
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


async def _drain_stream(stream, sink: bytearray) -> None:
    """把一条管道读干净写进 sink；任何异常都只结束本条读取（不炸主流程）。

    两条防御（2026-11-15 实测踩过）：
      ① **非字节块立刻收手**：测试桩/异常实现可能返回永远为真的非 bytes 对象，
         旧写法 `if not chunk` 判不掉，`sink.extend()` 又不报错（MagicMock 可迭代出
         空序列）→ 死循环把内存吃爆（实测 34GB）。
      ② **保留上限** `_MAX_LOCAL_OUTPUT_BYTES`：超上限后继续读（不堵住子进程的管道）
         但不再累积，防真·大输出把进程内存吃光。
    """
    try:
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            if not isinstance(chunk, (bytes, bytearray)):
                return
            _room = _MAX_LOCAL_OUTPUT_BYTES - len(sink)
            if _room > 0:
                sink.extend(chunk[:_room])
    except Exception:
        return


async def _run_local_shell(command: str, timeout: int,
                           detach_on_timeout: bool = False, session_id: str = ""):
    """起进程 + 边跑边收输出。返回 `(proc, stdout_bytes, stderr_bytes, timed_out, rec)`。

    超时（`detach_on_timeout=False`，旧行为/回滚路径）：杀进程组，给管道
    `_DRAIN_TAIL_S` 把残留字节读完，返回**已产出**的部分（不是空串）——
    这是 Hermes「超时不丢进度」的最小实现。
    超时（`detach_on_timeout=True`，2026-12-20 P0 对齐 CC auto-background）：
    **不杀**，进程留在后台继续跑（输出持续流进 spill 文件），`rec` 是
    `background_shell` 的注册记录（wait_shell 的钥匙）；部分输出 = 到点时
    文件已写进的内容。`detach_on_timeout=True` 时 `stderr_bytes` 恒为 b""
    （stdout/stderr 合并进同一 spill 流，与终端语义一致）。
    """
    if detach_on_timeout:
        return await _run_local_shell_detached(command, timeout, session_id)
    proc = await asyncio.create_subprocess_shell(
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    out_buf: bytearray = bytearray()
    err_buf: bytearray = bytearray()
    readers = [
        asyncio.create_task(_drain_stream(proc.stdout, out_buf)),
        asyncio.create_task(_drain_stream(proc.stderr, err_buf)),
    ]
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        timed_out = True
        _kill_shell_tree(proc)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_KILL_TREE_GRACE_S)
        except Exception:
            pass
    finally:
        # 进程已退出/被杀 → 管道 EOF，reader 自然收尾；有界等它把残留字节收净。
        try:
            await asyncio.wait_for(
                asyncio.gather(*readers, return_exceptions=True), timeout=_DRAIN_TAIL_S)
        except Exception:
            for _t in readers:
                try:
                    _t.cancel()
                except Exception:
                    pass
    return proc, bytes(out_buf), bytes(err_buf), timed_out, None


async def _run_local_shell_detached(command: str, timeout: int, session_id: str = ""):
    """2026-12-20 P0: 出生即指向 spill 文件（Popen 而非 asyncio pipe）。

    - 预算内完成 → 回读文件当输出，返回 (proc, out, b"", False, rec)（reaper 收尾终态）；
    - 预算到点 → **不杀**，注册进 background_shell（reaper 线程看退出/硬顶），
      返回 (proc, partial, b"", True, rec)。

    返回形状与 `_run_local_shell` 一致（5 元组；detach 路径 stderr_bytes 恒 b""，
    stdout/stderr 合并进同一 spill 流）。
    """
    import subprocess as _sp
    from . import background_shell as _bg

    rec = _bg.spawn_detached(command, session_id=session_id)
    _proc: _sp.Popen = rec["proc"]
    _timed_out = False
    try:
        # Popen.wait(timeout) 跑在 worker 线程（不堵事件循环）；外层多给 2s 宽限
        # （线程池调度抖动），到点两边都算「预算到点」——进程照留，不杀。
        await asyncio.wait_for(
            asyncio.to_thread(_proc.wait, float(timeout)),
            timeout=float(timeout) + 2.0,
        )
        _timed_out = False
    except TimeoutError:   # 3.11+: asyncio.TimeoutError 与 subprocess 的 TimeoutError 同族
        _timed_out = True
    except Exception:
        # 等待机制自身出错（loop 拆除/线程池炸）→ 保守按「到点」处理，
        # 进程留在后台由 reaper 收，绝不在异常路径里误杀。
        _timed_out = True
    return _proc, _bg.read_spill(rec["spill_path"]), b"", _timed_out, rec


def _local_timeout_text(command: str, stdout_b: bytes, stderr_b: bytes, timeout: int) -> str:
    """本地执行超时的结果文案 —— 说清楚「预算到点 ≠ 命令失败」并给下一步。"""
    from core.multi_agent_v2.tools.timeout_policy import tool_timeout_cap

    _cmd_preview = command.strip()[:100] + ("..." if len(command.strip()) > 100 else "")
    _out = stdout_b.decode(errors="replace")
    _err = stderr_b.decode(errors="replace")
    _produced = len(_out) + len(_err)
    _cap = tool_timeout_cap()
    _cap_txt = f"≤{_cap}s" if _cap > 0 else "不限（XIAOLEI_TOOL_TIMEOUT_MAX<=0）"
    text = (
        f"◆ execute_shell · command={_cmd_preview}\n"
        f"[本地] ⏱️ 执行超时（{timeout}s 预算到点，进程树已终止）—— "
        f"这是**你给的预算到点**，不是命令本身失败。\n"
    )
    if _produced:
        text += f"\n已产出 {_produced} 字节，以下是超时前抓到的全部输出：\n{_out[:3000]}"
        if len(_out) > 3000:
            _spill = None
            try:
                from .tool_result import spill_full_text
                _spill = spill_full_text("execute_shell_timeout", _out)
            except Exception:
                pass
            if _spill:
                text += (f"\n\n... [截断 {len(_out) - 3000} 字符；完整输出已存档: <{_spill}>；"
                         f"需要细节用 read_file 直接读它，不要重跑命令] ...")
            else:
                text += f"\n\n... [截断 {len(_out) - 3000} 字符] ..."
        if _err:
            text += f"\n[stderr]\n{_err[:2000]}"
    text += (
        f"\n\n💡 下一步：把 timeout 加大到 {_cap_txt} 重发同一条命令"
        f"（超时是**上限**不是预期耗时 —— 命令早完成会立刻返回，所以放心给大）；"
        f"或者把长任务拆成几段分别执行。"
        f"不要换写法重跑同一件事、也不要把它当成任务失败的证据。\n"
        f"⚠️ 警告：当前为本地模式，无安全隔离（高危命令由权限闸判定，非 ShellGuard 直接拦截）"
    )
    return text


def _local_bg_text(command: str, rec: Dict, timeout: int) -> str:
    """本地执行「超时自动转后台」的结果文案（2026-12-20 P0, 对齐 CC auto-background）。

    与 `_local_timeout_text`（回滚路径：进程树已终止）互斥；这里进程**还活着**，
    所以下一步不是「加大 timeout 重发」，而是 wait_shell / read_file 看进度——
    重发原命令 = 双开同一份活。
    """
    from . import background_shell as _bg

    _cmd_preview = command.strip()[:100] + ("..." if len(command.strip()) > 100 else "")
    _tail, _total = _bg.spill_tail(rec["task_id"], 2000)
    _cap = int(rec.get("bg_cap_s") or 0)
    _cap_txt = (
        f"后台硬顶 {_cap}s（到顶进程组会被终止）" if _cap > 0
        else "后台不设顶（XIAOLEI_SHELL_BG_CAP<=0）"
    )
    text = (
        f"◆ execute_shell · command={_cmd_preview}\n"
        f"[本地] ⏱️ 预算到点（{timeout}s）—— 命令已**自动转入后台**继续跑 "
        f"(task_id={rec['task_id']})。这是**你给的预算到点**，不是命令本身失败，"
        f"进程没有被杀。\n"
    )
    if _total:
        text += f"\n到点前已产出 {_total} 字节，尾部预览：\n{_tail}\n"
    text += (
        f"\n输出持续写入: <{rec['spill_path']}>（随时用 read_file 按段看进度，不要重发原命令——"
        f"后台进程还在跑，重发 = 双开同一份活）。\n"
        f"查状态/等结果/停任务: wait_shell(task_id=\"{rec['task_id']}\"[, timeout=N] [, cancel=true])；"
        f"完成时会自动发一条 <tool_end> 事件（data.auto_backgrounded=true）。\n"
        f"{_cap_txt}。⚠️ 当前为本地模式，无安全隔离。"
    )
    return text


async def _handle_execute_shell(args: Dict, ctx=None) -> Dict:
    """执行 Shell 命令 — 默认沙盒隔离，mode=local 需显式指定。

    外套"事实锚定"探查去重 (2026-10-19, OpenCode 哲学): 惩罚"无新信息的重复",
    不惩罚"次数"。核心判定见 _shell_fact_track / _shell_output_fact。

    ctx: RunContext (T1 2026-11-05 操作账本归因用, 非编排场景不传/为空)。
    """
    command = str(args.get("command", "") or "")
    if not command:
        return {"result": {"content": [{"text": "缺少 command 参数"}]}}

    # 提权降问密码通道 (2026-11-09): 弹窗「授权 + 输入密码」后瞬存命中 →
    # 改写 sudo -S + 喂密码; 未命中 (非提权 / 未授权 / 未输密码) 原样执行。
    # 账本红线: 原文密码不进 args 任何字段 (args 是账本/LLM context 共享面);
    # 只留布尔占位 "password_used", react_core._ledger_args 据此加占位标记。
    command = _apply_priv_password(args, command)
    if args.get("_sudo_passfile"):
        args["password_used"] = True

    # 2026-11-05 受控只读 shell 白名单 (analyze/explore 子代理): 当本会话标记为
    # 只读 shell (args._readonly_shell=True, 由 tool_executor 从 ctx._readonly_shell 注入),
    # 命令必须在只读白名单内, 否则干净拒绝 + 引导。安全边界: 永不放行写/删/联网/后台。
    if args.get("_readonly_shell"):
        if not _is_readonly_shell_allowed(command):
            return {"success": False, "result": {"content": [{"text": _readonly_shell_refusal(command)}]}}

    # ── 裸 cd 预执行软提示 (Pit 5, 2026-11-26) ──
    # 仅拦截: 首 token cd + 仅 2 词 + 无管道/串联符号 (| && ; ||)
    # 文案只附在结果前，不改变 success/执行流程
    _bare_cd = re.match(r'^\s*cd\s+(\S+)\s*$', command)
    if _bare_cd:
        _target = _bare_cd.group(1).strip('\'"')
        _bare_warn = (
            f"⚠️ 提示：`cd <目录>` 只改变当前进程的工作目录，不产出任何输出信息。\n"
            f"  - 若想确认当前目录，请用 `pwd`。\n"
            f"  - 若想看目录内容，请用 `ls <目录>`。\n"
            f"  - 若后续命令需在该目录下运行，请合并为 `cd <目录> && <后续命令>`。\n"
            f"  - 反复 `cd` 同一目录会被事实锚定判定为无新信息（连续 ≥3 次硬拒）。"
        )
    else:
        _bare_warn = None

    # ── 事实锚定探查去重状态 (2026-10-19 取代"纯次数"计数) ──
    # 旧实现 (2026-10-16/17): _cmd_count[<sid>|<key>] 累计**次数**, ≥3 次即硬拒, 完全不看
    #   每次探查是否拿到了**不同**的结果 → 误杀"确实有新进展"的重复命令 (百度热搜事故:
    #   同一目录探查 ≥3 次就硬拒, 哪怕每次结果不同)。
    # 新实现: 同一 key 记录上一次**实际输出指纹**; 本次输出与上次相同 = 无进展 (计数+1),
    #   输出不同 = 有进展 (计数清零 + 更新指纹); 仅"连续 ≥3 次输出完全相同"才硬拒。
    # 取舍: 输出只有命令**执行之后**才拿得到, 无法在执行前拦截 → 采用"先执行后判定":
    #   命令照跑, 拿到输出再比对, 达阈值时把结果替换为 success=False 的硬拒文案。
    #   这与 OpenCode "信号是事实而非次数"一致 (多跑一次命令的成本 << 误杀真进展的代价)。
    # 会话分桶 (2026-10-17 缺陷2): key = <sid>|<归一化命令/意图>, 无 _session_id 落 "_global"。
    if not hasattr(_handle_execute_shell, '_cmd_count'):
        _handle_execute_shell._cmd_count: Dict[str, Dict] = {}
    _dedup_sid = str(args.get("_session_id") or "") or "_global"
    _cmd_clean = command.strip().rstrip(',').strip()  # 移除 trailing comma
    # 修复: 正则也匹配逗号前的空白，避免 "path, mode=local" → "path," 残留逗号
    _cmd_normalized = re.sub(r'\s*,?\s*(mode|timeout|limit|output_size)\s*=\s*\S+', '', _cmd_clean)
    _cmd_normalized = _cmd_normalized.rstrip(',').strip()  # 二次清理残留逗号
    _cmd_key = _cmd_normalized[:200]  # 截断防 hash 爆炸
    # 语义归一: 提取"探查意图"—— 首段命令名 + 目标路径 + 是否带过滤，
    #   让写法不同(引号/grep模式/路径写法/反斜杠)的 ls|grep 归一为同一意图 (同一意图
    #   连续拿到相同输出同样算无进展)。
    _intent_key = _shell_intent_key(_cmd_normalized)
    _state = _handle_execute_shell._cmd_count
    _cmd_bk = f"{_dedup_sid}|{_cmd_key}"
    _intent_bk = f"{_dedup_sid}|{_intent_key}"
    _tracked_keys = [_cmd_bk] if _intent_bk == _cmd_bk else [_cmd_bk, _intent_bk]

    # ── 执行前回放 (P3, 2026-10-20): 同一条只读命令 + 上次输出已存档 → 不再真跑 ──
    _replay = _SHELL_REPLAY.get(_cmd_bk) if _is_read_only_shell(_cmd_normalized) else None
    if _replay and _replay.get("path"):
        _replay_text = (
            f"♻️ 该命令本会话已执行过 {int(_replay.get('count', 1))} 次，输出较大已被截断，"
            f"本次**不再重复执行**（省掉一次全量扫描）。\n"
            f"完整输出已存档: <{_replay['path']}>\n"
            f"需要细节请用 read_file 按段读该文件（offset/limit）；"
            f"不要换写法重跑同一条命令。\n"
            f"（存档来自上次执行；若你刚改动过文件，请用更精确的命令只查目标子目录。）\n\n"
            f"--- 首部预览 ---\n{str(_replay.get('head') or '')[:600]}"
        )
        # 回放也必须进事实账: 否则"不真跑"就绕过了连续同输出的硬拒, 变成新的死循环
        # (原来 3 次同输出硬拒的力度不能因为回放而消失)。
        _rb = _shell_fact_track(_state, _tracked_keys, _shell_output_fact(_replay_text))
        if _rb is not None:
            _bk, _stale = _rb
            return {"success": False, "result": {"content": [{"text": (
                f"❌ 探查被拒: 命令 '{command[:80]}' 本会话已执行 {_stale} 次、"
                f"结果一直是同一份存档（无新信息）。\n"
                f"存档: <{_replay['path']}>\n"
                f"别再要同一份结果了 — 请用 read_file 按段读上面的存档，"
                f"或直接基于已有事实推进 (write_file 交付 / 直接输出最终答案)。"
            )}]}}
        return {"result": {"content": [{"text": _replay_text}], "_replayed": True}}

    # 命令照常执行 (事实锚定须先拿到输出才能判定"是否有新信息")
    result = await _execute_shell_body(command, args)

    text = _shell_result_text(result)
    # P0: self-written .py argparse 失败 → 注入 --help 提示（不改变 success/执行流程）
    _arg_hint = _self_written_cli_argparse_hint(command, text, ctx)
    if _arg_hint:
        text = text + _arg_hint
        try:
            result["result"]["content"][0]["text"] = text
        except Exception:
            pass
    # 裸 cd 软提示：在结果文本前附加警告（不改变 success/执行流程）
    if _bare_warn:
        text = _bare_warn + "\n\n" + text
        try:
            result["result"]["content"][0]["text"] = text
        except Exception:
            pass
    # ShellGuard 高危拦截等"未真正探查"的结果不计入进展账本 (直接原样返回)
    if "被安全策略阻止" in text:
        return result

    # ── 执行后: 写类命令让本会话回放失效; 只读大输出落档并登记回放 (P3) ──
    try:
        from .tool_result import TOOL_OUTPUT_LIMITS, spill_full_text
        if not _is_read_only_shell(_cmd_normalized):
            # 可能改了文件系统 → 旧输出不能再当"最新事实"回放
            _invalidate_replays(_dedup_sid)
        elif len(text) > int(TOOL_OUTPUT_LIMITS.get("execute_shell", 5000)):
            _spill = spill_full_text("execute_shell", text)
            if _spill:
                _SHELL_REPLAY[_cmd_bk] = {
                    "path": _spill,
                    "head": text[:800],
                    "count": 1,
                }
                if len(_SHELL_REPLAY) > _SHELL_REPLAY_MAX:
                    for _k in list(_SHELL_REPLAY)[: _SHELL_REPLAY_MAX // 2]:
                        _SHELL_REPLAY.pop(_k, None)
    except Exception:
        pass

    _fact = _shell_output_fact(text)
    _blocked = _shell_fact_track(_state, _tracked_keys, _fact)
    # 会话桶上界: 超限整批淘汰最旧一半 (防进程长跑泄漏, 对齐 _written_file_registry 64 桶精神)
    if len(_state) > 4096:
        for _k in list(_state)[: 2048]:
            del _state[_k]
    if _blocked is not None:
        # blocking (2026-10-16 治"刹不住脚"): 提示级去重会被 LLM 无视, 连续同输出须
        #   返回真实失败 (success=False) 才有压力换 write_file 收尾。
        _bk, _stale = _blocked
        _is_intent = (_bk == _intent_bk and _intent_bk != _cmd_bk)
        _what = (f"对同一目标（{_intent_key}）" if _is_intent
                 else f"命令 '{command[:80]}'")
        return {"success": False, "result": {"content": [{"text": (
            f"❌ 探查被拒: {_what} 本会话已执行 {_stale} 次、每次都返回完全相同的结果（无新信息）。\n"
            f"同样命令已返回同样结果，别再换写法重查 — 再查也拿不到新数据。\n"
            f"请立即停止探查, 基于已有结果直接推进 (write_file 交付 / edit_file 修改 / "
            f"直接输出最终答案)。"
        )}]}}
    # 连续 2 次同输出 (第 3 次即硬拒) → 成功结果附"无新信息"强提示, 抢在硬拒前纠偏
    _max_stale = max((int(_state.get(k, {}).get("stale", 0)) for k in _tracked_keys), default=0)
    if _max_stale == 2:
        try:
            result["result"]["content"][0]["text"] += (
                "\n\n⚠️ 本次结果与上次完全相同（无新信息）。同一探查再查也不会改变结论, "
                "请基于已有结果尽快推进交付, 不要重复探查。")
        except Exception:
            pass
    # T1: 编排会话 shell 写侧成功 → SharedBus 操作账本。只记「写类」命令
    # (not _is_read_only_shell, 同 L「可能改了文件系统」口径) 且命令真跑成
    # (沙盒 ✅ 执行成功 / 本地 返回码 0)。非编排 ctx / 只读探查 / 失败 → 不记。
    if ctx is not None and not _is_read_only_shell(_cmd_normalized) and (
            "✅ 执行成功" in text or "[本地] 返回码 0" in text):
        _record_ledger_op(ctx, "shell", command, None, True)
    return result


async def _execute_shell_body(command: str, args: Dict) -> Dict:
    """execute_shell 实际执行体 (ShellGuard → 沙盒/local → 路径幻觉 hint)。

    事实锚定探查去重在外套 _handle_execute_shell 完成 (见其注释), 本函数只管执行。

    对齐 Open Code shell 工具: 支持 `background` 参数 (立即返回 shell ID),
    本地模式走 ShellService 文件支撑输出 (不再在内存积压, 支持 cursor/limit 分页),
    结果带 shellID / status / exit / signal / truncated / timed_out 结构化字段。
    """
    # 背景模式与 shell 元数据 (Open Code shell Input: background/timeout/workdir)
    _background = bool(args.get("background", False))
    _session_id = str(args.get("_session_id") or "")
    _shell_meta = {"session_id": _session_id} if _session_id else {}

    # 刀 4 (2026-10-11, 对齐 OpenCode bash.go CWD 锚定): 路径幻觉纠正 —
    # 探查类命令 (find/ls/grep/wc -l) 若显式引用了不存在的路径, 结果里回显真实仓库根,
    # LLM 据此用绝对路径重查, 别查空后换 ~ 前缀再试 (治 10-11 实跑卡死链路)。
    # 写操作 (rm/mv/cp) 不在此列 — 仍走 ShellGuard 拦截, 不破坏安全边界。
    _EXPLORATION_CMDS = ("find", "ls", "grep", "rg", "wc")
    _cmd_first = command.strip().split()[0] if command.strip() else ""
    _path_halluc_hint = ""
    if _cmd_first in _EXPLORATION_CMDS:
        import re as _re_ph
        # 提取命令里的路径 token (含 / 或 ~ 开头的, 排除管道/变量)
        _path_tokens = [t for t in _re_ph.findall(r'(?:^|[\s|;&])([~/][^\s|;&]+)', command)
                        if t not in ("/", "~/")]
        _cwd_ph = os.getcwd()
        for _pt in _path_tokens[:5]:
            _exp = os.path.expanduser(_pt)
            if not os.path.exists(_exp) and os.path.abspath(_exp) != _cwd_ph:
                _path_halluc_hint = (
                    f"\n\n⚠️ 路径不存在: {_pt} (展开为 {_exp})。"
                    f"当前仓库根是 {_cwd_ph}。请改用真实仓库根的绝对路径重查,"
                    f"别换 ~ 前缀再试。"
                )
                break

    # 安全检查：使用 ShellGuard 扫描命令
    # ShellGuard 只做风险探测与日志，不再一刀切静默拦截（见 middlewares.py 同款修改）。
    # 高危命令交给 check_tool_permission() → request_permission()，由用户决定 allow/deny。
    _guard_warning = ""
    try:
        from core.multi_agent_v2.tools.shell_guard import ShellGuard
        guard = ShellGuard()
        _scan = guard.scan(command)
        _high_risks = [r for r in _scan.risks if r.level == "high"]
        _med_risks = [r for r in _scan.risks if r.level == "medium"]
        if _high_risks:
            _descs = "; ".join(sorted({r.description for r in _high_risks}))
            _guard_warning = f"\n\n⚠️ ShellGuard 高危模式（已提交权限确认）: {_descs}"
        if _med_risks:
            _descs = "; ".join(sorted({r.description for r in _med_risks}))
            if _guard_warning:
                _guard_warning += f"\n\n⚠️ ShellGuard 中危提示: {_descs}"
            else:
                _guard_warning = f"\n\n⚠️ ShellGuard 中危提示: {_descs}"
    except Exception:
        pass  # ShellGuard 不可用时跳过检查（不再静默吞高危）

    mode = args.get("mode", "sandbox")  # sandbox(默认,隔离) | local(显式指定)
    # 2026-11-15: 同 execute_python —— 超时是上限；旧实现默认 30、沙盒再钳 60，
    # 任何超过 1 分钟的命令（npm 拉包/构建/跑测试）都必然被砍。
    from .timeout_policy import clamp_command_timeout
    timeout = clamp_command_timeout(args.get("timeout"))

    if mode == "sandbox":
        try:
            from core.tools.sandbox_executor import ResourceLimits, SandboxExecutor

            limits = ResourceLimits(timeout=timeout, max_output_size_kb=10000)
            ex = SandboxExecutor()
            sr = await ex.execute_shell(command, limits=limits,
                                        session_id=str(args.get("_session_id") or ""),
                                        background=_background)
            # 提权降问 (2026-11-09): sudo 密码临时文件用完即删 (红线: 不落持久存储)。
            if args.get("_sudo_passfile"):
                args["password_used"] = True
                _passfile = args.get("_sudo_passfile")
                try:
                    os.unlink(_passfile)
                except Exception:
                    pass
                args.pop("_sudo_passfile", None)
            # ── 后台模式：status=RUNNING，立即返回 shell_id/task_id，不进后续完成/失败分支 ──
            if getattr(sr, "background", False):
                _cmd_preview = command.strip()[:100] + ("..." if len(command.strip()) > 100 else "")
                return {
                    "result": {"content": [{"text": sr.error_message}]},
                    "metadata": {
                        "exit": None, "mode": "sandbox", "shell_id": sr.task_id,
                        "pid": sr.pid, "status": "background", "background": True,
                        "task_id": sr.task_id, "spill": sr.spill_path,
                        "sandbox_id": sr.sandbox_id,
                    },
                }
            if sr.status.value == "completed":
                out = sr.stdout if sr.stdout else ("(无输出)" if sr.stderr else "")
                err = sr.stderr if sr.stderr else ""
                # 刀 4: 路径幻觉纠正 hint 附到成功结果 (探查目标查空时 LLM 看到真实仓库根)
                full = out[:8000] + ("\n" + err[:2000] if err else "") + _path_halluc_hint
                # P0-3 (2026-11-29, ARC 14/15 §5.3): 沙盒成功路径的 spill 指针断点,
                # 与 execute_python 沙盒路径同修 (对齐本地路径口径)。
                if len(out) > 8000 or len(err) > 2000:
                    from .tool_result import spill_full_text
                    _spill = spill_full_text("execute_shell", out + ("\n" + err if err else ""))
                    if _spill:
                        _lost = (len(out) - min(len(out), 8000)) + (len(err) - min(len(err), 2000))
                        full += (f"\n截断 {_lost} 字符；完整输出已存档: <{_spill}>；"
                                 "结果不够时用 read_file 按上面绝对路径读存档全文，不要改写法重跑命令。")
                # 显示命令摘要
                _cmd_preview = command.strip()[:100] + ("..." if len(command.strip()) > 100 else "")
                result_text = f"◆ execute_shell · command={_cmd_preview}\n[沙盒] ✅ 执行成功(退出码 {sr.exit_code})\n{full}"
                return {
                    "result": {"content": [{"text": result_text}]},
                    # 事实回执 (2026-11-09): 结构化退出码 — 完成门直接读, 不再从文案里抠
                    "metadata": {"exit": sr.exit_code, "mode": "sandbox", "shell_id": getattr(sr, 'metadata', {}).get("shell_id")},
                }
            # 沙盒执行失败 — 检测命令中的 ~ 路径是否指向宿主上真实存在的文件
            # (2026-10-17 沙盒 HOME 重定向事故: LLM 执行 ls ~/Desktop/xxx.html
            #  沙盒 HOME 被重定向到 /var/.../agent_sandbox/sandbox_sh_xxx，
            #  宿主 ~/Desktop/xxx.html 存在但沙盒内为空，LLM 误以为文件不存在)
            _home_redirect_hint = _sandbox_host_path_hint(command)
            _has_stderr = bool(sr.stderr)
            _has_stdout = bool(sr.stdout)
            # 2026-11-15: 超时 ≠ 命令失败。沙盒已把超时前产出的 stdout/stderr 带回来,
            # 这里必须把「预算到点」和「命令自己报错」分开说 —— 否则模型看到 ❌ 就判任务失败。
            # 对齐 Hermes tools/environments/base.py:569-576（124 + 部分输出 + timed_out 标记）。
            if getattr(sr.status, "value", "") == "timeout":
                from core.multi_agent_v2.tools.timeout_policy import tool_timeout_cap
                _cap = tool_timeout_cap()
                _cap_txt = f"≤{_cap}s" if _cap > 0 else "不限（XIAOLEI_TOOL_TIMEOUT_MAX<=0）"
                _t = (
                    f"◆ execute_shell · command={command.strip()[:100]}\n"
                    f"[沙盒] ⏱️ 执行超时（{timeout}s 预算到点，进程树已终止）—— "
                    f"这是**你给的预算到点**，不是命令本身失败。"
                )
                if _has_stdout:
                    _t += f"\n\n已产出输出（超时前抓到的全部）：\n{sr.stdout[:3000]}"
                if _has_stderr:
                    _t += f"\n[stderr]\n{sr.stderr[:2000]}"
                _t += (
                    f"\n\n💡 下一步：把 timeout 加大到 {_cap_txt} 重发同一条命令"
                    f"（超时是**上限**不是预期耗时 —— 命令早完成会立刻返回，所以放心给大）；"
                    f"或者把长任务拆成几段分别执行。"
                    f"不要换写法重跑同一件事、也不要把它当成任务失败的证据。\n"
                    f"⚠️ 沙盒是隔离环境（cwd=/tmp/agent_sandbox，HOME 重定向）"
                )
                return {
                    "result": {"content": [{"text": _t[:6000]}]},
                    "metadata": {"exit": 124, "mode": "sandbox", "timed_out": True,
                                 "shell_id": getattr(sr, 'metadata', {}).get("shell_id")},
                }
            _fail_reason = sr.error_message or sr.stderr or (
                f'退出码 {sr.exit_code}（无 stderr；grep类无匹配返回1属正常）'
                if sr.exit_code == 1 else '未知错误'
            )
            # 修复(2026-10-17 P1 遗留 邻接缺口):
            #  1) 非零退出但有 stdout 时旧实现整段吞掉 (ls 多路径部分成功 / find 权限错误)
            #     — stdout 是 LLM 判断"到底查到什么"的唯一线索 → 现在保留。
            #  2) grep 类无匹配 (退出码 1 + 无 stderr + 无 stdout) 不是"失败", 用 ❌ 会误导
            #     LLM 换写法重查 → 降级为 ⚠️ 并说明。
            #  3) "No such file" 显式标注路径类失败, 与宿主路径检测 hint 衔接。
            _no_such_file = bool(_SANDBOX_NO_SUCH_FILE_RE.search(
                (sr.stdout or "") + " " + (sr.stderr or "")))
            if sr.exit_code == 1 and not _has_stderr and not _has_stdout:
                _fail_head = "[沙盒] ⚠️ 退出码 1（无输出；grep 类无匹配返回 1 属正常）"
            elif _no_such_file:
                _fail_head = f"[沙盒] ❌ 执行失败(退出码 {sr.exit_code})：目标路径不存在"
            else:
                _fail_head = "[沙盒] ❌ 执行失败"
            _stdout_block = f"\n[stdout] {sr.stdout[:2000]}" if _has_stdout else ""
            _pytest_hint = _sandbox_pytest_hint(
                (sr.stdout or "") + " " + (sr.stderr or "") + " " + str(_fail_reason))
            # P0-4: 路径类失败带「先确认真实文件名」纪律指引 (与 execute_python 沙盒路径同源)
            _p4_hint = _sandbox_missing_path_hint(
                (sr.stdout or "") + " " + (sr.stderr or "") + " " + str(_fail_reason))
            return {
                "result": {
                    "content": [
                        {
                            "text": f"{_fail_head}: {_fail_reason}{_stdout_block}"
                            f"\n\n💡 沙盒是隔离环境（cwd=/tmp/agent_sandbox，HOME 重定向）："
                            f"\n• 访问项目文件请用【绝对路径】，或直接设置 mode=local 在项目目录本地执行："
                            f"execute_shell(command=..., mode='local')"
                            f"\n• 包含 pipe(|)、分号(;)、重定向(>) 的命令现在沙盒也支持，失败通常是文件路径问题"
                            f"{_pytest_hint}"
                            f"{_p4_hint}"
                            f"{_home_redirect_hint}"
                            f""[:5000]
                        }
                    ]
                },
                # 事实回执: 失败也有真实退出码 (grep 无匹配=1 / 真错=其它)
                "metadata": {"exit": sr.exit_code, "mode": "sandbox", "shell_id": getattr(sr, 'metadata', {}).get("shell_id")},
            }
        except Exception as e:
            return {
                "result": {
                    "content": [{"text": f"[沙盒] ❌ {type(e).__name__}: {e}"
                                 f"\n\n💡 提示：如果命令需要 pipe/重定向，请设置 mode=local"[:3000]}]
                },
                "metadata": {"mode": "sandbox", "shell_id": None},
            }

    # local 模式：无安全隔离，直接执行 (走 ShellService 文件支撑输出，对齐 Open Code shell)
    # 修复(P0-2): 高危命令在上方 ShellGuard 已被拦截（sandbox/local 共用），
    # 此处再把中危警告带进 local 结果，让 LLM 知道 local 无隔离且命令有提示。
    # 背景模式 (background=True): 立即返回 shell ID, 进程在后台继续运行;
    #   输出持续写入 ~/.xiaolei/shell/<id>.out, 用 wait_shell(task_id=...) 查/等/停.

    # 判断超时是否自动转后台 (2026-12-20 P0, 对齐 CC auto-background)
    from . import background_shell as _bg_sh
    _detach_on_timeout = _bg_sh.bg_on_timeout_enabled() and not _background

    # 1) 显式 background 模式: 立即返回 shell ID, 不等待完成
    if _background:
        try:
            from core.tools.shell_executor import ShellExecutor
            _ex = ShellExecutor()
            _res = await _ex.execute(
                command,
                timeout=timeout,
                background=True,
                metadata=_shell_meta,
            )
            _cmd_preview = command.strip()[:100] + ("..." if len(command.strip()) > 100 else "")
            _spill = _res.metadata.get("spill_path", "")
            _bg_txt = (
                f"◆ execute_shell · command={_cmd_preview}\n"
                f"[本地] 已转入后台运行（shell ID={_res.shell_id}, pid={_res.pid}）\n"
                f"进程在后台继续，输出持续写入 {_spill}\n"
                f"用 wait_shell(task_id=\"{_res.shell_id}\") 查进度/等完成；\n"
                f"不用了 wait_shell(task_id=\"{_res.shell_id}\", cancel=true) 停止。"
            )
            return {
                "result": {"content": [{"text": _bg_txt}]},
                "metadata": {
                    "exit": None, "mode": "local", "shell_id": _res.shell_id,
                    "pid": _res.pid, "status": "background", "background": True,
                },
            }
        except Exception as e:
            return {
                "result": {"content": [{"text": f"[本地] ❌ {e}\n\n⚠️ 警告：当前为本地模式，无安全隔离"[:2000]}]},
                "metadata": {"mode": "local"},
            }

    # 2) 超时自动转后台 (detach_on_timeout): 到点不杀, 进程留后台继续跑
    if _detach_on_timeout:
        proc, _out_b, _err_b, _timed_out, _bg_rec = await _run_local_shell(
            command, timeout, detach_on_timeout=True,
            session_id=str(args.get("_session_id") or ""))
        if _timed_out:
            if _bg_rec is not None:
                return {
                    "result": {"content": [{"text": _local_bg_text(command, _bg_rec, timeout)}]},
                    "metadata": {
                        "exit": 124, "mode": "local", "timed_out": True,
                        "auto_backgrounded": True,
                        "background_task": _bg_rec["task_id"],
                        "spill": _bg_rec["spill_path"],
                        "shell_id": _bg_rec["task_id"],
                    },
                }
            return {
                "result": {"content": [{"text": _local_timeout_text(command, _out_b, _err_b, timeout)}]},
                "metadata": {"exit": 124, "mode": "local", "timed_out": True},
            }
        o, e = _out_b, _err_b
        proc_returncode = proc.returncode or 0
        shell_id = None
        pid = proc.pid if proc else None
        truncated = False
        status = "completed" if proc_returncode == 0 else "failed"
        cursor = 0
        size = len(o) if o else 0
    else:
        # 3) 普通前台模式: 走 ShellExecutor (文件支撑输出, 超时杀进程)
        try:
            from core.tools.shell_executor import ShellExecutor
            _ex = ShellExecutor()
            _res = await _ex.execute(
                command,
                timeout=timeout,
                background=False,
                metadata=_shell_meta,
            )
        except Exception as e:
            return {
                "result": {"content": [{"text": f"[本地] ❌ {e}\n\n⚠️ 警告：当前为本地模式，无安全隔离"[:2000]}]},
                "metadata": {"mode": "local"},
            }

        _timed_out = bool(_res.timed_out)
        if _timed_out:
            # 回滚路径 (auto-background 关): 用旧文案 "进程树已终止"
            _t = _local_timeout_text(
                command,
                _res.output.encode() if _res.output else b"",
                b"",
                timeout,
            )
            return {
                "result": {"content": [{"text": _t[:6000]}]},
                "metadata": {
                    "exit": 124, "mode": "local", "shell_id": _res.shell_id,
                    "pid": _res.pid, "timed_out": True,
                    "status": _res.status.value,
                },
            }

        o = _res.output.encode() if _res.output else b""
        e = b""  # ShellService 合并 stdout/stderr
        proc_returncode = _res.exit_code or 0
        shell_id = _res.shell_id
        pid = _res.pid
        truncated = _res.truncated
        status = _res.status.value
        cursor = _res.cursor
        size = _res.size

    # 共享：前台完成的输出格式化 (detach_on_timeout 正常完成 + ShellExecutor 正常完成)
    _cmd_preview = command.strip()[:100] + ("..." if len(command.strip()) > 100 else "")
    _full_out = o.decode(errors="replace")
    _preview = _full_out[:3000]
    # Hermes toolperf 的 "giant truncated output" 陷阱: 截断时必须给出完整输出
    # 的存档路径, 否则模型只能换写法重跑同一条命令。
    if len(_full_out) > 3000:
        _spill = None
        try:
            from .tool_result import spill_full_text
            _spill = spill_full_text("execute_shell", _full_out)
        except Exception:
            pass
        _cut = len(_full_out) - 3000
        if _spill:
            _preview += (
                f"\n\n... [截断 {_cut} 字符；完整输出已存档: <{_spill}>；"
                f"需要细节请用 read_file 按段读该文件（offset/limit），"
                f"不要换写法重跑同一条命令] ..."
            )
        else:
            _preview += f"\n\n... [截断 {_cut} 字符] ..."
    # ShellService 已把 stdout/stderr 合并进同一 output
    _stderr = e.decode(errors="replace") if e else ""
    # 只读卷/换可写目录启发式 (2026-11-10, 小雷考题 /app 死锁现场):
    _ro_hint = ""
    if proc_returncode != 0:
        _stderr_full = _stderr + " " + _full_out
        if ("Read-only file system" in _stderr_full
                or "Permission denied" in _stderr_full
                or "Read only file system" in _stderr_full):
            _ro_hint = (
                "\n\n💡 只读卷诊断：目标路径落在 macOS 密封只读根卷 (apfs, sealed, read-only),"
                "这是**卷级只读**, 加 sudo 或输入密码也绕不过 (root 同样无法写 sealed 卷)。"
                "换横向路径：① 先 `mount | grep ' / '` 确认卷属性; "
                "② 把该目录建到你有权写的地方 (如 \"$HOME/<工作区>\"); "
                "③ 把题目/测试脚本里写死该路径的引号内字面量同步替换, 让判分逻辑照常跑。"
                "不要再反复重试原路径或堆 sudo。"
            )
    # 刀 4: 路径幻觉 hint 附到 local 结果 (同 sandbox 路径)
    result_text = f"◆ execute_shell · command={_cmd_preview}\n[本地] 返回码 {proc_returncode}\n{_preview}{_ro_hint}{_path_halluc_hint}{_guard_warning}\n⚠️ 警告：当前为本地模式，无安全隔离（高危命令由权限闸判定，非 ShellGuard 直接拦截）"
    return {
        "result": {"content": [{"text": result_text}]},
        "metadata": {
            "exit": proc_returncode, "mode": "local", "shell_id": shell_id,
            "pid": pid, "timed_out": False,
            "truncated": truncated,
            "status": status,
            "cursor": cursor,
            "size": size,
        },
    }


async def _handle_wait_shell(args: Dict, ctx=None) -> Dict:
    """wait_shell — 等/查/停「超时自动转后台」的 shell 命令（2026-12-20 P0）。

    task_id 来自 execute_shell 超时结果的 `metadata.background_task`。
    语义对齐 CC 的后台任务通知：完成自动发事件，模型侧**按需**拉取
    （单次 0 / 有界等待 / 取消），不鼓励轮询循环 —— 等待超过预算就再调一次。
    自身有界：handler 内等待钳到 ≤120s（外层绳另加 timeout_policy 一档余量）。
    """
    from . import background_shell as _bg

    _task_id = str(args.get("task_id") or "").strip()
    _cancel = bool(args.get("cancel"))
    try:
        _want = int(args.get("timeout"))
    except (TypeError, ValueError):
        _want = 30
    _want = max(0, min(_want, 120))

    meta: Dict = {"mode": "wait_shell"}

    if not _task_id:
        _entries = _bg.list_tasks(limit=10)
        if not _entries:
            return {"result": {"content": [{"text": "（无后台 shell 任务。execute_shell 超时会"
                                               "自动转后台并给出 task_id；此命令是 wait_shell 的钥匙。）"}]},
                   "metadata": meta}
        _lines = ["后台 shell 任务（最近的 10 条，running 在前）:"]
        for _st in _entries:
            _st_txt = _st["state"]
            _exit = "" if _st.get("exit_code") is None else f" · exit={_st['exit_code']}"
            _lines.append(
                f"  {_st['task_id']} · {_st_txt}{_exit} · "
                f"{_st.get('output_bytes', 0)}B · {_st['command'][:80]}")
        return {"result": {"content": [{"text": "\n".join(_lines)}]}, "metadata": meta}

    if _cancel:
        _st = _bg.cancel(_task_id)
        if _st is None:
            return {"result": {"content": [{"text":
                f"❌ 未知 task_id={_task_id}（可能已被 LRU 淘汰或不在本进程生成）。"
                f"最近任务见 wait_shell()（不填 task_id 即列表）。"}]},
                "metadata": {**meta, "background_task": _task_id, "state": "unknown"}}
        _was_running = _st["state"] == "cancelled"
        _txt = (
            f"■ wait_shell · task_id={_task_id}\n"
            f"已停止后台任务（进程组已终止）· 停止前已产出 {_st.get('output_bytes', 0)}B "
            f"· 输出在 <{_st['spill_path']}>（需要细节用 read_file 读它）"
            if _was_running else
            f"■ wait_shell · task_id={_task_id}\n"
            f"该任务已是终态（state={_st['state']}"
            f"{' · exit=' + str(_st['exit_code']) if _st.get('exit_code') is not None else ''}），无需停止"
        )
        return {"result": {"content": [{"text": _txt}]},
                "metadata": {**meta, "background_task": _task_id, "state": _st["state"]}}

    _st = _bg.wait(_task_id, _want)
    meta["background_task"] = _task_id
    if _st is None:
        return {"result": {"content": [{"text":
            f"❌ 未知 task_id={_task_id}（可能已被 LRU 淘汰或不在本进程生成；"
            f"输出文件若还在盘上可直接 read_file <{_bg.spill_dir()}/{_task_id}.log）。"}]},
            "metadata": {**meta, "state": "unknown"}}
    meta["state"] = _st["state"]
    _tail, _total = _bg.spill_tail(_task_id, 3000)
    _elapsed = int((_st.get("finished_at") or time.time()) - (_st.get("started_at") or time.time()))

    if _st["state"] == "running":
        _txt = (
            f"■ wait_shell · task_id={_task_id}\n"
            f"仍在后台运行（已 {_elapsed}s · 已产出 {_total}B · 硬顶 {_st.get('bg_cap_s', 0)}s）。\n"
            f"进度随时可看: read_file <{_st['spill_path']}>（不必干等，去做别的活）。\n"
            f"需要等它: 再调一次 wait_shell(task_id=\"{_task_id}\", timeout=...)；"
            f"不要了: wait_shell(task_id=\"{_task_id}\", cancel=true)。"
        )
    else:
        _rc = _st.get("exit_code")
        if _st["state"] == "done":
            _verdict = "✅ 后台命令执行成功（exit=0）" if _rc == 0 else (
                f"后台命令退出码 {_rc}（非 0 = 命令本身失败，不是被超时杀的）")
            _head = f"■ wait_shell · task_id={_task_id}\n后台命令已完成（耗时约 {_elapsed}s）· {_verdict}\n"
        else:  # killed_cap
            # 注意: 这里刻意不用「预算到点/执行超时（」原句 —— wait_shell 结果会被
            # timeout_policy.is_timeout_result 的文本兜底扫到（它已进 SELF_BOUNDED），
            # 误标会喂给 P2 tool_timeout 门一条假「工具超时」事实。
            _head = (
                f"■ wait_shell · task_id={_task_id}\n"
                f"⏱️ 后台预算 {int(_st.get('bg_cap_s') or 0)}s 到顶，进程组已被终止"
                f"（state=killed_cap）。这是**后台预算到顶**、不是命令本身失败：需要完整结果"
                f"就拆段重跑，或加大 XIAOLEI_SHELL_BG_CAP 后再转后台。"
                f"注意：killed_cap 是 wait_shell 的终态，不是工具层 timed_out 事实。\n")
        _body = f"全程输出 {_total}B · 存档 <{_st['spill_path']}>\n"
        if _tail:
            _body += f"尾部预览:\n{_tail}"
        elif _total:
            _body += "（尾部读取失败，请直接 read_file 存档）"
        return {"result": {"content": [{"text": _head + _body}]}, "metadata": meta}
    return {"result": {"content": [{"text": _txt}]}, "metadata": meta}












async def _handle_git(args: Dict) -> Dict:
    """Git 操作 — status/add/commit/log/diff/branch/pull"""
    action = args.get("action", "status")
    repo = args.get("repo", os.getcwd())
    msg = args.get("message", "")
    try:
        cmds = {
            "status": ["git", "status"],
            "add": ["git", "add", args.get("files", ".")],
            "commit": ["git", "commit", "-m", msg] if msg else None,
            "log": ["git", "log", "--oneline", f"-{args.get('count', 5)}"],
            "diff": ["git", "diff", "--stat"],
            "branch": ["git", "branch", "-a"],
            "pull": ["git", "pull"],
        }
        if action not in cmds or cmds[action] is None:
            return {"result": {"content": [{"text": f"未知操作或缺少参数: {action}"}]}}
        proc = await asyncio.create_subprocess_exec(
            *cmds[action], cwd=repo, stdout=-1, stderr=-1
        )
        o, e = await asyncio.wait_for(proc.communicate(), timeout=15)
        text = (o.decode() if o else "") or (e.decode() if e else "(无输出)")
        return {"result": {"content": [{"text": f"git {action}\n{text[:3000]}"}]}}
    except Exception as ex:
        return {"result": {"content": [{"text": f"git {action} 失败: {ex}"[:500]}]}}




def _find_similar_files(path: str, desktop: str) -> List[str]:
    """查找桌面上类似的文件
    
    Args:
        path: 目标文件路径
        desktop: 桌面路径
        
    Returns:
        类似文件列表
    """
    import glob
    
    filename = os.path.basename(path)
    name_without_ext = os.path.splitext(filename)[0]
    
    # 游戏/应用类关键词
    game_keywords = ['game', 'puzzle', '游戏', '应用', 'app', 'digit', '数码', '八数码', '8数码']
    
    similar_files = []
    seen = set()
    
    # 只匹配相同扩展名的文件（.py 不会被 .html 阻挡）
    target_ext = os.path.splitext(path)[1].lower()
    # 获取桌面上所有同类文件
    all_html_files = glob.glob(os.path.join(desktop, f"*{target_ext}"))
    
    for filepath in all_html_files:
        if filepath in seen or filepath == path:
            continue
        
        basename = os.path.basename(filepath).lower()
        basename_no_ext = os.path.splitext(basename)[0]
        
        # 检查是否是游戏/应用类文件
        is_game_file = any(keyword in basename for keyword in game_keywords)
        
        if is_game_file:
            # 检查文件名相似性
            # 1. 完全相同的名字
            if basename_no_ext == name_without_ext.lower():
                seen.add(filepath)
                similar_files.append(filepath)
                continue
            
            # 2. 包含相同的关键词
            for keyword in game_keywords:
                if keyword in basename and keyword in name_without_ext.lower():
                    seen.add(filepath)
                    similar_files.append(filepath)
                    break
    
    return similar_files[:10]  # 最多返回10个


def _normalize_match_text(s: str) -> str:
    """归一化文本用于匹配：小写、去标点、压缩空白、保留中文字符。

    CJK 字符间插入空格，使“写配置”能与“读取配置文件”按共享字匹配。
    """
    s = s.lower().strip()
    s = re.sub(r"[^\w\s一-鿿]", " ", s)
    # 在相邻 CJK 字符间插入空格，实现粗粒度中文分词（如"读取配置"→"读 取 配 置"）
    s = re.sub(r"(?<=[一-鿿])(?=[一-鿿])", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s


# ── 2026-12-05 子任务编号识别（01/02/03 → 03-A/03-B/03-C）──────────────
# 用户拍板：发现某步骤要拆分时，允许用编号子任务追加，而不是删掉父步骤重写。
# 识别 `03` / `03-A` / `3.1` / `03：xxx` 这类前缀编号，供父子覆盖判定。
_TASK_ID_RE = re.compile(r"^\s*(\d{1,3})(?:[-－.．]([A-Za-z0-9]+))?\s*[-－.．:：、\s]*(.*)$")


def _task_id(content: str) -> Optional[Tuple[str, str]]:
    """提取任务编号 (主号, 子号)。`03-A`→("03","A")，`03`→("03","")，无编号→None。"""
    m = _TASK_ID_RE.match(str(content or ""))
    if not m:
        return None
    main = m.group(1).lstrip("0") or "0"
    sub = (m.group(2) or "").upper()
    return main, sub


def _is_subtask_addition(old_content: str, new_contents: List[str]) -> bool:
    """旧步骤被拆成编号子任务（03 → 03-A/03-B/03-C）→ 算覆盖，不算删项。"""
    old_id = _task_id(old_content)
    if not old_id or not old_id[1]:  # 旧项本身不是"主任务编号"（如 03）
        return False
    main, _sub = old_id
    for nc in new_contents:
        nid = _task_id(nc)
        if nid and nid[0] == main and nid[1]:  # 新项同主号且带子号
            return True
    return False


def _cjk_bigrams(s: str) -> set:
    """原文（未逐字切分）里连续 CJK 二元组，如「环境核实」→ {环境,境核,核实}。

    用途：_normalize_match_text 把中文逐字切开后，短主题词的 overlap coefficient
    会被长句稀释（「环境核实」在 12 字词里只剩 4/12=0.33 <0.4 阈值而漏匹配）。
    用连续 bigram 作为补充信号，能识别"同一主题换说法"，减少误判删项。
    """
    cleaned = re.sub(r"[^一-鿿]", "", str(s or ""))
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)}


def _match_todo_to_step(todo_content: str, steps: List) -> Optional[Tuple[Any, float]]:
    """将 todo content 与计划步骤匹配，返回 (step, 置信度)。

    匹配优先级：
    1. 精确匹配（归一化后）— 置信度 1.0
    2. 包含匹配（任一方归一化后包含另一方）— 置信度 0.9
    3. CJK 连续 bigram 共享 >= 2 且命中主题词 — 置信度 0.85
    4. 词汇重叠 overlap >= 0.4 且至少 1 个共享词 — 置信度 0.5~0.9

    返回置信度最高的匹配；无匹配返回 None。对旧 `content[:12]` 前缀匹配是
    严格超集：任一方包含另一方会被命中，词汇重叠能处理顺序/措辞差异。
    """
    norm = _normalize_match_text(todo_content)
    if not norm:
        return None

    todo_words = set(norm.split())
    todo_bigrams = _cjk_bigrams(todo_content)
    best_step = None
    best_score = 0.0

    for step in steps:
        desc = getattr(step, "description", "") or ""
        desc_norm = _normalize_match_text(desc)
        if not desc_norm:
            continue

        desc_words = set(desc_norm.split())

        # 1. 精确匹配
        if norm == desc_norm:
            return step, 1.0

        # 2. 包含匹配（涵盖旧前缀匹配场景）
        if norm in desc_norm or desc_norm in norm:
            score = 0.9
            if score > best_score:
                best_score = score
                best_step = step
            continue

        # 3. CJK 连续 bigram 共享（2026-12-05 补强）：识别"同一主题换说法"，
        #    避免因逐字切分 + 长句稀释把旧步骤误判成删项。需 >=2 个共享 bigram，
        #    防止单字巧合误命中（如"验证"撞"测试验证"）。
        desc_bigrams = _cjk_bigrams(desc)
        shared_bg = todo_bigrams & desc_bigrams
        if len(shared_bg) >= 2:
            score = 0.85
            if score > best_score:
                best_score = score
                best_step = step
            continue

        # 4. 词汇重叠 overlap coefficient（处理措辞差异，如"写配置" vs "修改 config.yaml 配置"）
        #    用 overlap / min(集合大小) 而非 Jaccard，对短查询更友好
        if todo_words and desc_words:
            overlap = len(todo_words & desc_words)
            if overlap >= 1:
                min_len = min(len(todo_words), len(desc_words))
                coeff = overlap / min_len if min_len > 0 else 0.0
                if coeff >= 0.4:
                    score = 0.5 + 0.4 * coeff
                    if score > best_score:
                        best_score = score
                        best_step = step

    if best_step is not None:
        return best_step, best_score
    return None


# ── P1 2026-12-05 (交接报告 §2.4/§2.6): plan 真实进度 → todo 清单校准 ──
# 根因: agent 写完 write_todos 后常不再同步, TaskProgress 却靠工具产出真实推进了
# plan 步骤 → 清单与底栏永久冻结在自报值 (真机 08:34 会话 0/8 vs 实际 12 节完成)。
# 高置信度匹配 (精确/包含, score>=0.9) 才回写; 词汇重叠低置信度不回写
# (anti-completion-theater: "验证" 不该把"实现用户注册与登录鉴权"标成完成)。
# 只许升级不许降级 (pending 不得把 done 打回 —— 交接报告 §4.5 规则1, 同批修)。
_PLAN_TO_TODO_STATUS = {
    "done": "completed",
    "running": "in_progress",
    "failed": "failed",
}
# 状态只升不降: pending=0 / in_progress=1 / completed|done|failed=2 (failed 也算
# "已定论", 不许被后续 pending 打回; 重开须走 §4.5 显式 reopened, 计入修订次数)
_TODO_STATUS_RANK = {
    "pending": 0,
    "in_progress": 1,
    "running": 1,
    "completed": 2,
    "done": 2,
    "failed": 2,
}
_SYNC_MIN_SCORE = 0.9  # 只认 精确(1.0)/包含(0.9); 词汇重叠最高 0.9*0.4+0.5=0.84


def sync_todos_from_plan(ctx) -> bool:
    """用 plan 步骤真实状态校准 todo 清单, 同时写 ctx.active_todos 与按 sid 注册表。

    返回 True=有校准改动 / False=no-op (无 plan / 无 sid / 无 todo / plan_only_mode /
    全已最新)。best-effort: 任何异常吞掉, 绝不阻断主执行路径。

    调用点: TaskProgress.update() (每工具结果后) 与 react_core 强制终止收尾
    (middleware_kill_* 前) —— 让"卡住/被杀"时清单也反映真实进度 (§2.6)。
    """
    if ctx is None:
        return False
    if getattr(ctx, "plan_only_mode", False):
        return False  # 规划模式: 清单不是执行进度, 不校准
    plan = getattr(ctx, "plan", None) or []
    if not plan:
        return False
    sid = str(getattr(ctx, "session_id", "") or "")
    if not sid:
        return False
    todos = todo_store.normalize_todos(getattr(ctx, "active_todos", None) or [])
    if not todos:
        # 跨轮 ctx.active_todos 空 (react_core:4382 已知: 不恢复) → 从注册表读
        todos = todo_store.normalize_todos(_ACTIVE_TODOS_BY_SID.get(sid))
        if not todos:
            return False

    changed = False
    for t in todos:
        match = _match_todo_to_step(t.get("content", ""), plan)
        if match is None:
            continue
        step, score = match
        if score < _SYNC_MIN_SCORE:
            continue  # 低置信度不回写 — 防假完成
        target = _PLAN_TO_TODO_STATUS.get(step.status)
        if target is None:
            continue  # plan 步骤 pending → 无真实进展, 不动
        if _TODO_STATUS_RANK.get(target, 0) <= _TODO_STATUS_RANK.get(t.get("status", "pending"), 0):
            continue  # 只升不降
        t["status"] = target
        changed = True

    if changed:
        # 两处都写, 口径才不会打架 (回执/底栏/面板读到的都是同一份)
        ctx.active_todos = [dict(t) for t in todos]
        _ACTIVE_TODOS_BY_SID[sid] = [dict(t) for t in todos]
    return changed


# ── 2026-11-23: todo 证据关联 CJK 感知 — 旧版按空格切词, 中文内容 (无空格=单个
# 巨型 token) 永远匹配不上写路径/命令 → 完成型中文 todo 一律假报"未检测到产出"
# (现场 session 45d35c80: 1/5、3/5 两次更新都吃误报, 底栏 3/5 从此冻结)。
# 新口径: ASCII 数字/下划线串(≥3) + CJK 串(≥2) token 重叠; "跑/验证"类执行 todo
# 有任一成功 execute_shell/execute_python 记录即算有证据。
# （工具面瘦身批 31c727fb 误删本块, 2026-11-28 恢复, 守卫
#  test_regress_write_todos_evidence_hint_cjk 6 例。）
_TODO_EVIDENCE_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}|[一-鿿]{2,}")
# 停用词只过滤 todo 侧 token (证据串按子串搜索, 不需切词): "data.txt" 的 `txt`
# 不该命中任何命令。html/json/yaml/xml 故意保留 — 有区分度 (todo "写 config.yaml"
# 必须靠 `yaml` 命中路径)。
_TODO_EVIDENCE_STOPWORDS = frozenset(
    {"txt", "csv", "log", "sh", "bin", "tmp", "new", "old", "ok"}
)
# 执行类动词: 写/生成/创建/开发 **不在** 表内 — "写报告" + 任意成功 ls 会静默
# 压掉提示。
_TODO_EXEC_VERB_RE = re.compile(r"跑|运行|执行|测试|验证|自检|验收")
# 2026-11-29: 浏览器/网页操作类 todo（交付物是网页操作/token，不是文件）——
# 本轮有**任一**成功工具记录即视为"有产出"，回执不假告"未检测到产出"
# （现场 0d47ab51：注册 APIKey 任务内层点了浏览器仍被 write_todos 提示
# 「未检测到产出，建议先写交付物」误导）。写类型 todo 走旧严口径不变
# （"写报告" + 仅成功 ls 仍提示）。
_TODO_BROWSER_INTENT_RE = re.compile(
    r"注册|登录|api\s*key|apikey|浏览|网页|网站|点击|填写|验证码|cookie|token",
    re.IGNORECASE,
)
# 控制面工具不算"产出证据"（write_todos/update_goal 自身成功 ≠ 有动作）；
# write_file/execute_*/浏览器动作都算。
_BROWSER_EVIDENCE_EXCLUDE = frozenset({"write_todos", "update_goal"})


def _todo_evidence_tokens(text: str) -> set:
    """todo 内容 → 证据匹配 token 集 (小写)。

    CJK 串按**极大连续段**切，"写需求说明文档" 会成为单个 7 字 token，
    永远匹配不到路径里的 "需求说明" → 对 ≥3 字的 CJK 段额外发 2 字滑动窗
    （软提示偏宽不偏窄: 漏判=假告警, 误判=少一条提醒，取前者代价更高）。
    """
    tokens = set()
    for run in _TODO_EVIDENCE_TOKEN_RE.findall((text or "").lower()):
        tokens.add(run)
        if len(run) >= 3 and "一" <= run[0] <= "鿿":
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
    return tokens - _TODO_EVIDENCE_STOPWORDS


async def _handle_write_todos(args: Dict, ctx=None) -> Dict:
    """write_todos — agent 自主声明计划与进度（deepseek-harness update_goal 等价物）。

    接线语义：
    - todos 按 content 与 ctx.plan 步骤匹配（精确→包含→词汇重叠），同步状态
      （completed→done, in_progress→running, failed→failed；pending 一律不回退
      已 done/running 步骤 — §4.5 规则1，重开须显式 reopened+理由）
    - 无法匹配到现有步骤的 todo → 作为新计划步骤追加（计划模式下模型可扩展计划）
    - 全部 completed → 记录 agent 完成声明（产出型任务仍需交付物证据门控）
    - 无 ctx（测试/无计划上下文）时退化为纯确认
    """
    from core.multi_agent_v2.tools.tool_result import ok
    todos = args.get("todos", [])
    if not todos:
        return ok("todos 为空")

    # ── P1 方案3 (硬证据校验, 2026-12-20 §七): 已标 completed 且暗示产出的 todo，
    # 必须有本轮成功的 write_file/edit_file/execute_* 记录做证据，否则拒绝 write_todos，
    # 逼 agent 先落盘/再标完成，堵住"在脑子里宣布 7 项全完"的糊弄路径。
    # 纯研究/阅读类 todo（不含产出动词）不强制产出证据，只写类/运行类才拦。
    # 无 ctx（测试/无计划上下文）时退化为纯确认，此处跳过。
    if ctx is not None:
        _output_imply_re = re.compile(
            r"写|创建|生成|编写|实现|修改|编辑|运行|执行|跑|测试|验证|自检|验收|编译|构建|输出|保存|提交"
        )
        _evidence_blocked: list[str] = []
        _tool_results = getattr(ctx, "tool_results", None) or []
        _written_ok: list[str] = []
        _executed_ok: list[str] = []
        for _tr in _tool_results:
            if not isinstance(_tr, dict) or not _tr.get("success"):
                continue
            _tc = _tr.get("tool_call") or {}
            _tname = str(_tc.get("name", ""))
            _targs = _tc.get("arguments") or {}
            if _tname in ("write_file", "edit_file"):
                _p = str(_targs.get("path", "") or "")
                if _p:
                    _written_ok.append(_p)
            elif _tname in ("execute_shell", "execute_python"):
                _c = str(_targs.get("command") or _targs.get("code") or "")
                if _c:
                    _executed_ok.append(_c)
        for _t in todos:
            _content = str(_t.get("content") or "").strip()
            if not _content or (_t.get("status") or "") != "completed":
                continue
            if not _output_imply_re.search(_content):
                continue  # 纯研究/阅读类，不强制产出证据
            _has_evidence = False
            _kw = _content.lower()
            _tokens = _todo_evidence_tokens(_content)
            for _p in _written_ok:
                _pl = _p.lower()
                if _kw in _pl or any(tok in _pl for tok in _tokens):
                    _has_evidence = True
                    break
            if not _has_evidence and _TODO_EXEC_VERB_RE.search(_content):
                for _c in _executed_ok:
                    _has_evidence = True
                    break
            if not _has_evidence:
                _evidence_blocked.append(_content)
        if _evidence_blocked:
            from core.multi_agent_v2.tools.tool_result import err
            return err(
                "⛔ 以下已标完成的任务没有本轮写/运行记录作证据，禁止声称完成："
                + "; ".join(_evidence_blocked[:5])
                + "。请先写交付物或运行相关命令，再标 completed。"
            )

    # P1 2026-12-05 (交接报告 §2.4): 计数口径单一来源 (todo_store) —
    # 回执/TUI 面板/底栏同用, 消除旧"回执只数 completed、底栏数 completed|done"
    # 造成的 2/6 vs 3/6 现场。
    done, total = todo_store.count_progress(todos)

    # ── 同步到计划步骤（更鲁棒的匹配；无匹配则新建步骤）──
    _synced = 0
    _matched = 0
    _created = 0
    # §4.5 规则2: todo 内容 → 血缘 (planned/discovered), 双计数与 TUI 标注用
    _origin_by_content: Dict[str, str] = {}
    # P2-B 计划修订留痕：A级（补全）/ B级（变更）
    _created_contents: List[str] = []  # 新增步骤内容（A级/B级 meta）
    _done_reverted: List[str] = []     # 被推翻的 done 步骤内容（B级触发）
    _deleted: List[str] = []           # 本次未出现、被从计划移除的内容（B级触发）
    _struck_out: list[str] = []        # 真正被打叉保留的旧项（无 ctx 时为空）
    _old_all: Dict[str, str] = {}      # 修订前旧状态：content → status
    _covered_steps: set = set()        # 被本次任一 todo 模糊匹配覆盖的旧步骤（id）——
                                       # 措辞变化不算删项（2026-12-05 根因：精确字符串差集
                                       # 把「同一任务换说法」误判成删项，导致清单越改越短）
    if ctx is not None and getattr(ctx, 'plan', None):
        from core.multi_agent_v2.agents.middleware import PlanStep
        # 匹配基准是本调用**开始前**的计划快照: 同一次 write_todos 里 created
        # 分支新建的步骤不许被后面的兄弟项模糊链式命中 ("新增项1" 撞 "新增项0")。
        # 跨调用 (上轮已建步骤) 不受影响 — 快照已含既有步骤。
        _plan_snapshot = list(ctx.plan)
        _old_all = {s.description: s.status for s in _plan_snapshot}
        _next_new_index = max((s.index for s in _plan_snapshot), default=0)
        for t in todos:
            content = (t.get("content") or "").strip()
            status = t.get("status") or "pending"
            if len(content) < 2:
                continue

            match = _match_todo_to_step(content, _plan_snapshot)
            if match is not None:
                step, _score = match
                _matched += 1
                # 记录被覆盖的旧步骤：即使措辞变化，只要模糊匹配命中，就不算删项。
                _covered_steps.add(id(step))
                # §4.5 规则1 (进度只前进不倒退): 旧分支"status==pending 把
                # done/running 步骤打回 pending"已删 —— 新加的 pending todo 模糊
                # 匹配到已 done 步骤时不得回退其状态（清单换三次、进度标不准的
                # 直接机制之一）。真要重开须显式 reopened + 理由, 计入修订次数
                # （P2 修订流程落地前的保守口径：不回退）。
                if status == "completed" and step.status != "done":
                    step.status = "done"
                    _synced += 1
                elif status == "in_progress" and step.status == "pending":
                    step.status = "running"
                    _synced += 1
                elif status == "failed" and step.status != "failed":
                    if step.status == "done":
                        _done_reverted.append(content)
                    step.status = "failed"
                    _synced += 1
                # 血缘继承: 匹配到的 discovered 步骤 → todo 同标 discovered
                _origin_by_content[content] = getattr(step, "origin", "planned")
            else:
                # 无法匹配到现有步骤 → 作为新计划步骤追加
                _next_new_index += 1
                new_index = _next_new_index
                new_status = (
                    "done" if status == "completed"
                    else "running" if status == "in_progress"
                    else "failed" if status == "failed"
                    else "pending"
                )
                # §4.5 规则2 (新增项带血缘): origin=discovered + 发现轮次 + 触发
                # 依据（best-effort 取当轮最后一次成功工具名）, 与原计划步骤可区分
                _ev = ""
                for _tr in reversed(getattr(ctx, "tool_results", None) or []):
                    if isinstance(_tr, dict) and _tr.get("success"):
                        _ev = str((_tr.get("tool_call") or {}).get("name", "") or "")
                        break
                ctx.plan.append(PlanStep(
                    index=new_index, description=content, status=new_status,
                    origin="discovered",
                    discovered_at_round=int(getattr(ctx, "react_depth", 0) or 0),
                    evidence=_ev,
                ))
                _origin_by_content[content] = "discovered"
                _created_contents.append(content)
                _created += 1
                _synced += 1
        # 删项判定（2026-12-05 修复）：不再用精确字符串差集。
        # 旧口径 `_deleted = [c for c in _old_all if c not in _new_contents]` 会把
        # 「同一任务换了个说法」误判成删项 —— 措辞一变旧串就不在 new_contents，
        # 于是每条重写都触发 B 级修订、清单越改越短。
        # 新口径：只对"未被任何 todo 模糊匹配覆盖"的旧步骤算删项；匹配覆盖的
        # 步骤（哪怕内容措辞不同）一律保留，不算删除。
        # 另：被拆成编号子任务（03 → 03-A/03-B/03-C）也算覆盖，不算删项。
        _new_contents_list = [
            (t.get("content") or "").strip()
            for t in todos
            if len((t.get("content") or "").strip()) >= 2
        ]
        _deleted = [
            s.description for s in _plan_snapshot
            if id(s) not in _covered_steps
            and not _is_subtask_addition(s.description, _new_contents_list)
        ]

    # ── agent 完成声明（evidence gate 在主循环：产出型任务仍需交付物验证）──
    # 2026-11-15: write_todos 全 completed 不再自动置 _agent_claims_complete。
    # 完成判定只能由 update_goal(action="complete") + 完成门（交付物证据）决定，
    # 避免 agent 通过刷 todo 进度“骗”系统认为已完成。
    all_completed = done == total and total > 0
    if ctx is not None:
        ctx._goal_progress_note = f"{done}/{total} 完成"
        logger.info("write_todos: 进度 %s", ctx._goal_progress_note)

    # ── P2-B 计划修订留痕：A级（补全）/ B级（变更） ──
    # 仅在 ctx 有计划时留痕；纯状态推进（pending→done 等）不单独成条目。
    # 同一轮同时 A 与 B → 以 B 级为准（B 级 entry 会带 added 信息）。
    _has_b = bool(_deleted) or bool(_done_reverted)
    if ctx is not None and getattr(ctx, 'plan', None) and (_created or _deleted or _done_reverted):
        _sid = getattr(ctx, "session_id", None)
        _user_id = getattr(ctx, "user_id", "") or (_sid or "unknown")
        if _has_b:
            # B级：变更型——归档旧状态（旧 gen，不覆盖旧版）+ 递增版本 + ledger
            _old_gen = int(getattr(ctx, "plan_generation", 0) or 0)
            _reason_parts: List[str] = []
            if _deleted:
                _reason_parts.append(f"删项:{';'.join(_deleted)}")
            if _done_reverted:
                _reason_parts.append(f"撤销done:{';'.join(_done_reverted)}")
            if _created_contents:
                _reason_parts.append(f"新增:{';'.join(_created_contents)}")
            _reason = "；".join(_reason_parts)
            try:
                from core.multi_agent_v2.tools import plan_revision_store as _prs  # noqa: WPS433
                _prs.archive_plan_revision(
                    str(_sid), _old_gen, list(ctx.plan), list(ctx.active_todos), _reason,
                )
            except Exception:  # noqa: BLE001 — 归档失败不阻断 write_todos
                pass
            ctx.plan_generation = _old_gen + 1
            _level = "B"
            _meta: Dict[str, Any] = {
                "level": "B",
                "generation": ctx.plan_generation,
                "reason": _reason,
                "removed": _deleted,
                "reverted": _done_reverted,
            }
            if _created_contents:
                _meta["added"] = _created_contents
        elif _created:
            # A级：补全型——仅 ledger 留痕，不升版本、不归档
            _level = "A"
            _reason = f"新增{len(_created_contents)}步"
            _meta: Dict[str, Any] = {
                "level": "A",
                "added": _created_contents,
                "origin": "discovered",
                "reason": _reason,
            }
            _ev = ""
            for _tr in reversed(getattr(ctx, "tool_results", None) or []):
                if isinstance(_tr, dict) and _tr.get("success"):
                    _ev = str((_tr.get("tool_call") or {}).get("name", "") or "")
                    break
            if _ev:
                _meta["evidence"] = _ev
        else:
            _level = None

        if _level:
            try:
                from core.memory import conversation_ledger as _cl  # noqa: WPS433
                _cl.append_entry(
                    user_id=_user_id,
                    session_id=str(_sid),
                    role="system",
                    content=f"计划{_level}级修订：{_reason or _meta.get('reason', '')}",
                    kind="plan_revision",
                    meta=_meta,
                )
            except Exception:  # noqa: BLE001 — 账本失败不阻断 write_todos
                pass

    # ── P1 方案3: 维护 ctx.active_todos — write_todos 更新时同步, 压缩时 L4 正交注入 ──
    if ctx is not None and hasattr(ctx, "active_todos"):
        # P1 2026-12-05: 归一化走单一来源 (容忍 dict/tuple/str 历史形态);
        # §4.5 规则2: 匹配/新增到 discovered 步骤的项带 origin 血缘标记,
        # TUI 面板与「基线/含新增」双计数靠它区分。
        _norm = todo_store.normalize_todos(todos)
        # 2026-12-17: 基于 ctx.active_todos 做增量状态合并。Agent 每次调用
        # write_todos 时往往传入的是基于当前理解重新生成的全新列表，已完成的
        # 任务若不在新列表里就会被重置为 pending，导致进度条永远走不到 100%。
        # 这里把已完成/进行中的旧状态保下来，不允许从 done/running 回退到 pending
        #（与 §4.5 规则1 一致，且不影响被移出旧步骤以 failed 打叉保留的逻辑）。
        if ctx is not None and hasattr(ctx, "active_todos") and ctx.active_todos:
            _prev_by_content = {}
            for _prev_t in ctx.active_todos:
                if isinstance(_prev_t, dict):
                    _c = str(_prev_t.get("content") or "").strip()
                    if _c:
                        _prev_by_content[_c] = str(_prev_t.get("status") or "pending")
            for _t in _norm:
                _c = str(_t.get("content") or "").strip()
                if _c and _c in _prev_by_content:
                    _prev_status = _prev_by_content[_c]
                    _curr_status = str(_t.get("status") or "pending").strip() or "pending"
                    if todo_store.todo_is_done(_prev_status) and _curr_status == "pending":
                        _t["status"] = _prev_status
        for _t in _norm:
            if _origin_by_content.get(str(_t.get("content") or "")) == "discovered":
                _t["origin"] = "discovered"
        # 2026-12-05 用户拍板：不许静默删项。被移出清单的旧步骤（真删项、未被
        # 模糊覆盖也未被拆成子任务）以 failed + reason 打叉保留在 active_todos，
        # 一眼可见"这一项怎么没的"，而不是让清单越改越短、任务凭空消失。
        # agent 若要真正取消，须显式给 failed + reason 说明（见回执提示）。
        _norm_texts = {str(t.get("content") or "").strip() for t in _norm}
        for _d in _deleted:
            if _d in _norm_texts:
                continue
            _struck_out.append(_d)
            _norm.append({
                "content": _d,
                "status": "failed",
                "reason": "执行中从清单移出；如为取消请说明原因，如为拆分请用子任务编号（03-A/03-B），如为误删请恢复",
            })
        ctx.active_todos = _norm
        # P0: 同步 todos 到 compaction checkpoint（旁路，不阻断 write_todos）
        try:
            from core.memory.compaction_checkpoint import get_compaction_manager
            _cm = get_compaction_manager()
            _cm.sync_todos(ctx.active_todos)
        except Exception:  # noqa: BLE001 — 旁路，永不外抛
            pass
        # 写入会话级注册表，供 TUI 底栏按 sid 读取
        _sid = getattr(ctx, "session_id", None)
        if _sid:
            _ACTIVE_TODOS_BY_SID[str(_sid)] = [dict(t) for t in ctx.active_todos]
            # P1.2 (交接报告 §3): 持久化 <state_dir>/todos/<sid>.json —
            # best-effort 绝不抛; 进程重启/续轮由 react_core 开工处按 sid 恢复,
            # 底栏不再读进程内丢失后的冻结值。
            todo_store.persist_todos(str(_sid), ctx.active_todos)

    # ── P1 方案3 (轻量证据关联): 对每条 completed 的 todo，检查本轮 tool_results
    # 里是否有与之相关的成功写/运行记录。无证据时在回执里追加软提示（不阻断）。
    _evidence_hints: list[str] = []
    if ctx is not None:
        _tool_results = getattr(ctx, "tool_results", None) or []
        _written_ok: list[str] = []  # write_file/edit_file 成功路径
        _executed_ok: list[str] = []  # execute_shell/execute_python 成功命令/代码
        for tr in _tool_results:
            if not isinstance(tr, dict) or not tr.get("success"):
                continue
            tc = tr.get("tool_call") or {}
            _tname = str(tc.get("name", ""))
            _targs = tc.get("arguments") or {}
            if _tname in ("write_file", "edit_file"):
                _p = str(_targs.get("path", "") or "")
                if _p:
                    _written_ok.append(_p)
            elif _tname == "execute_shell":
                _cmd = str(_targs.get("command", "") or "")
                if _cmd:
                    _executed_ok.append(_cmd)
            elif _tname == "execute_python":
                _code = str(_targs.get("code", "") or "")
                if _code:
                    _executed_ok.append(_code)

        for t in todos:
            if (t.get("status") or "") != "completed":
                continue
            _content = (t.get("content") or "").strip()
            if not _content:
                continue
            _has_evidence = False
            _kw = _content.lower()
            _tokens = _todo_evidence_tokens(_content)
            for _w in _written_ok + _executed_ok:
                _wl = _w.lower()
                # 旧口径 (整句包含, CJK 路径段粘连命中) + 新 token 重叠口径
                if _kw in _wl or any(tok in _wl for tok in _tokens):
                    _has_evidence = True
                    break
            # todo 是"跑/验证/自检"型: 本 run 有任一成功执行记录即视为有产出
            if (
                not _has_evidence
                and _TODO_EXEC_VERB_RE.search(_content)
                and _executed_ok
            ):
                _has_evidence = True
            # 2026-11-29: 浏览器/网页操作型 todo（注册/登录/APIKey/点击…）——
            # 交付物不是文件，是网页操作本身；本轮有任一成功工具记录（除
            # 控制面 write_todos/update_goal）即视为有产出，回执不假告。
            # 写类型 todo 不命中此正则，旧严口径不变。
            if (
                not _has_evidence
                and _TODO_BROWSER_INTENT_RE.search(_content)
            ):
                for _tr in _tool_results:
                    if not isinstance(_tr, dict) or not _tr.get("success"):
                        continue
                    _tname = str((_tr.get("tool_call") or {}).get("name", ""))
                    if _tname in _BROWSER_EVIDENCE_EXCLUDE:
                        continue
                    _has_evidence = True
                    break
            if not _has_evidence:
                _evidence_hints.append(_content)

    # 2026-11-15 用户现场: 结果只报计数不报内容 ("0/6 完成" 像"中午吃大餐"
    # 没说吃什么) — 把清单逐条列出, 一眼看到每件事和状态。
    # P1 2026-12-05: "done" 与 "completed" 同算完成 (todo_store 口径) —
    # 旧表缺 done 字形, 计数算完成但清单画 □, 观感自相矛盾。
    _status_glyph = {"completed": "☑", "done": "☑", "in_progress": "▶", "failed": "✗", "pending": "□"}
    _lines = []
    for t in todos:
        _content = (t.get("content") or "").strip()
        _status = t.get("status") or "pending"
        _glyph = _status_glyph.get(str(_status).strip().lower(), "□")
        _reason = str(t.get("reason") or "").strip()
        _line = f"{_glyph} {_content}" if _content else f"{_glyph} (空)"
        # 打叉项必须显示原因（用户 2026-12-05：打叉要讲清为什么）
        if str(_status).strip().lower() == "failed" and _reason:
            _line = f"{_line} —— 原因：{_reason}"
        _lines.append(_line)
    _extra: List[str] = []
    if _matched:
        _extra.append(f"匹配 {_matched} 步骤")
    if _created:
        _extra.append(f"新增 {_created} 步骤")
    # 2026-12-05 打叉提示：被移出的项已标 failed+reason 保留，要求说明原因。
    if _struck_out:
        _extra.append(
            f"⚠️ {len(_struck_out)} 项已从清单移出并打叉（✗+原因）保留："
            f"{'; '.join(_struck_out[:3])}。若为真取消须补 failed 原因；"
            f"若拆分请用 03-A/03-B/03-C 子任务编号追加；勿静默删除。"
        )
    # §4.5 规则4 (新增频率异常告警): 单次 write_todos 新增 >3 步骤 → 控制面
    # 提示「停下走计划修订, 别静默追新增」(进 LLM 下一轮, 不渲染)。
    if _created > 3:
        _extra.append(
            f"⚠️ 本次 write_todos 新增 {_created} 个计划步骤 (>3): 若已偏离原计划目标, "
            f"先停下说明理由并走计划修订, 勿继续静默追新增"
        )
    if _evidence_hints:
        _extra.append(f"未检测到产出：{'; '.join(_evidence_hints[:3])}，建议先写交付物再标完成")
    # 2026-11-15 用户现场: 匹配数/新增数/产出建议是**控制面噪声**, 不该糊进
    # 时间线清单行 (result_summary 首行压平会把它们和清单项搅成一坨)。
    # 拆成 extra_contexts (只进 LLM 下一轮, 不渲染), data 体保持"计数行 + 清单逐行"干净。
    _body = "\n".join(_lines)
    # 2026-11-15 用户拍板: data 体只放计数行 + 清单逐行，匹配/新增计数进
    # extra_contexts（控制面噪声，不渲染）。但证据提示（"未检测到产出…"）
    # 也要进 data，否则 agent 声称完成却无任何产出支撑时回执沉默，
    # 证据提示测试会失败（data 不该只有计数+清单）。
    _data = f"✅ 任务清单已更新 ({done}/{total} 完成)\n{_body}"
    # §4.5 规则3 (完成度双计数): 基线口径与含新增口径分开显示 —
    # 「2/6 vs 3/6」混乱的本质是「基线」和「含新增」两个口径没分开。
    _disc_n = sum(1 for _o in _origin_by_content.values() if _o == "discovered")
    if _disc_n:
        _data = f"{_data}\n（基线 {total - _disc_n} 项 · 执行中新增 {_disc_n} 项）"
    if _evidence_hints:
        _hint_line = f"未检测到产出：{'; '.join(_evidence_hints[:3])}，建议先写交付物再标完成"
        _data = f"{_data}\n{_hint_line}"
    return ok(_data, extra_contexts=_extra or None)


# ── 2026-12-05 P3: spec 门同 token 连续 N 轮 FAIL 降级放行 ─────────────────────
# 单一来源 helper：读 env 决定 N；0/off → 0（回滚纯硬驳）；非法 → 3（保守默认）。
# 与 loop_manager._loop_stuck_max() 同一模式（env 读一次缓存到模块级，避免每轮重读）。
_SPEC_REJECT_STREAK_MAX_CACHE: Optional[int] = None


def _spec_streak_max() -> int:
    """同 token 连续 FAIL 达到 N → 该 token 降级为警告放行。

    XIAOLEI_SPEC_REJECT_STREAK_MAX 默认 "3"；"0"/"off" → 0（回滚）；非法 → 3。
    """
    global _SPEC_REJECT_STREAK_MAX_CACHE
    if _SPEC_REJECT_STREAK_MAX_CACHE is not None:
        return _SPEC_REJECT_STREAK_MAX_CACHE
    import os
    raw = os.environ.get("XIAOLEI_SPEC_REJECT_STREAK_MAX", "3").strip().lower()
    if raw in ("0", "off"):
        _SPEC_REJECT_STREAK_MAX_CACHE = 0
    else:
        try:
            _SPEC_REJECT_STREAK_MAX_CACHE = max(0, int(raw))
        except ValueError:
            _SPEC_REJECT_STREAK_MAX_CACHE = 3
    return _SPEC_REJECT_STREAK_MAX_CACHE


def _spec_gate_event_append(ctx, ev: dict) -> None:
    """向 ctx._gate_events 追加一条 spec 门事件（驳回/降级留痕）。

    与 react_core._append_gate_event 操作同一池（ctx._gate_events list），
    不跨模块 import react_core（避免循环导入），内联等价逻辑。
    """
    evs = getattr(ctx, "_gate_events", None)
    if evs is None:
        evs = []
        ctx._gate_events = evs
    evs.append(ev)
    if len(evs) > 50:
        del evs[: len(evs) - 50]


# 2026-12-20 漏洞 2: 关键命令（测试/编译/构建）的真实 exit code 必须从工具结果读，
# 不能由模型口述。若 update_goal(reason) 宣称「退出码 0 / 测试通过」但工具真实
# 结果显示该关键命令已失败 → 驳回完成声明（阻止「把失败说成成功」）。
_KEY_CMD_RE = re.compile(
    r"\b(?:mvn|gradle|npm|yarn|pnpm)\s+(?:test|compile|build)\b"
    r"|\b(?:pytest|unittest|jest|go test|cargo test|python\s+-m\s+pytest)\b"
    r"|\b(?:javac|gcc|g\+\+|tsc|cmake|make)\b",
    re.I,
)
_EXIT_ZERO_CLAIM_RE = re.compile(
    r"(?:退出码|返回码|exit code|EXIT)\s*[:=]?\s*0\b", re.I
)
_KEY_PASS_CLAIM_RE = re.compile(
    r"\b(?:mvn|gradle|npm|yarn|pnpm|pytest|jest|go test|cargo test|javac|gcc|g\+\+|tsc|make|cmake|build|compile|test)\b.{0,40}?(?:通过|成功|pass|ok)\b"
    r"|(?:通过|成功|pass|ok)\b.{0,40}?\b(?:mvn|gradle|npm|yarn|pnpm|pytest|jest|go test|cargo test|javac|gcc|g\+\+|tsc|make|cmake|build|compile|test)\b",
    re.I,
)


def _failed_key_commands(ctx) -> list:
    """返回 tool_results 中失败的关键命令列表（命令字符串）。"""
    failed = []
    for tr in getattr(ctx, "tool_results", None) or []:
        if not isinstance(tr, dict):
            continue
        tc = tr.get("tool_call") or {}
        name = str(tc.get("name", ""))
        if name not in ("execute_shell", "execute_python"):
            continue
        if tr.get("success") is True:
            continue
        meta = tr.get("metadata") or {}
        exit_code = meta.get("exit")
        if exit_code is not None:
            try:
                if int(exit_code) == 0:
                    continue
            except (TypeError, ValueError):
                pass
        args = tc.get("arguments") or {}
        cmd = str(args.get("command") or args.get("code") or "")
        if cmd and _KEY_CMD_RE.search(cmd):
            failed.append(cmd)
    return failed


async def _handle_update_goal(args: Dict, ctx=None) -> Dict:
    """update_goal — agent 自主声明目标状态（deepseek-harness update_goal 工具对齐）。

    完成判定权在 agent：complete/blocked 由 LLM 主动声明，系统只校验证据。
    - complete → ctx._agent_declared_complete（主循环校验交付物证据后收尾）
    - blocked  → ctx._blocked_streak（同因连续 3 轮 → 系统接受阻塞并收尾）
    - progress → ctx._goal_progress_note（进度备注，注入上下文）
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    action = (args.get("action") or "").strip().lower()
    reason = (args.get("reason") or "").strip()

    if ctx is None:
        # 无运行上下文（测试/独立调用）→ 纯确认
        return ok(f"goal 状态声明已记录: {action or '(空)'}")

    if action == "complete":
        print(f"\n{'!'*70}")
        print(f"[DEBUG-UPDATE_GOAL] agent 声明 complete | reason: {reason[:200]}")
        print(f"[DEBUG-UPDATE_GOAL] ctx._agent_declared_complete 当前值: {getattr(ctx, '_agent_declared_complete', 'N/A')}")
        print(f"{'!'*70}\n")
        # 2026-12-20 漏洞 2: 关键命令（测试/编译/构建）的真实 exit code 必须从工具结果读，
        # 不能由模型口述。若 reason 宣称「退出码 0 / 测试通过」但工具真实结果显示该关键
        # 命令已失败 → 驳回（置前于验证器门，给更精准的「退出码口称不实」错误）。
        try:
            _failed_cmds = _failed_key_commands(ctx)
            if _failed_cmds:
                _claimed_zero = bool(_EXIT_ZERO_CLAIM_RE.search(reason or ""))
                _claimed_pass = bool(_KEY_PASS_CLAIM_RE.search(reason or ""))
                if _claimed_zero or _claimed_pass:
                    _names = "、".join(_failed_cmds[:3])
                    ctx._agent_declared_complete = False
                    logger.warning(
                        f"update_goal: 关键命令真实失败而口称成功 → 驳回完成声明: {_names}"
                    )
                    return err(
                        f"⛔ 关键命令真实执行失败而口称成功：{_names}。"
                        f"完成声明需以工具真实 exit code 为准，不能以口述「退出码 0」/「测试通过」替代。"
                    )
        except Exception as _ke:
            logger.debug(f"update_goal 关键命令 exit code 校验跳过: {_ke}")
        # 2026-10-24 基准实跑: 验证器刚失败就宣布完成 → 直接驳回 (不给"口头通过"留缝)
        try:
            from core.multi_agent_v2.agents.verify_claim import verification_issue
            _v_issue = verification_issue(ctx, "")
            # 类 6 (2026-11-06) 硬信号直接驳回: html_element_mismatch / html_entry_mismatch
            # （html_ref_missing 为 soft 仅轻推，放行给完成门，不误杀尚未写完的合法多轮任务）
            if _v_issue and _v_issue.get("kind") in (
                "failed", "selftest_failed", "selftest_not_run",
                "html_element_mismatch", "html_entry_mismatch",
            ):
                ctx._agent_declared_complete = False
                ctx._verification_blocked_complete = True
                logger.warning(
                    "update_goal: 验证器失败 → 驳回完成声明: "
                    f"{str(_v_issue.get('message') or '')[:160]}"
                )
                return err("⛔ " + str(_v_issue.get("message") or "验证器未通过，不能声明完成"))
        except Exception as _e:
            logger.debug(f"update_goal 验证证据检查跳过: {_e}")
        # T2 · P1-1 不变量自检门 (2026-11-30): 交付网格违背 agent 自己声明的
        # 不变量 → 驳回, 反例坐标直接告诉他 (「你的答案在 (r,c) 违背你自己声明的
        # 转置对称」), 修好再交。门控 XIAOLEI_INVARIANT_GATE=0 回滚。
        try:
            from core.multi_agent_v2.agents.verify_claim import invariant_issue
            _i_issue = invariant_issue(ctx, "")
            if _i_issue:
                ctx._agent_declared_complete = False
                logger.warning(
                    "update_goal: 不变量自检违例 → 驳回完成声明: "
                    f"{str(_i_issue.get('message') or '')[:160]}"
                )
                return err(str(_i_issue.get("message") or "不变量自检未通过，不能声明完成"))
        except Exception as _ie:
            logger.debug(f"update_goal 不变量检查跳过: {_ie}")
        # 2026-12-03 Phase3: spec 三方对账前置门（S7 规格逃逸的硬拦截）。
        # 2026-12-04 P2: 扩展为检查所有 spec token，不只 --flag 硬 token。
        # 分类: --flag / "支持 X" 等明确需求 → 硬驳回；反引号代码示例 →
        # 仅在 spec_trim_signal 也命中(有自我合理化措辞) 时硬驳回，避免误杀示例。
        # 无 spec 时 NO_SPEC 直接放行，既有任务零影响。
        # 2026-12-05 P3: 同 token 连续 N 轮 FAIL → 该 token 降级为警告放行
        #   （ctx._spec_unverified=True，gate_events 留痕，弹窗由 QC 面消费），
        #   未达 N 的缺项 token 照旧硬驳；env XIAOLEI_SPEC_REJECT_STREAK_MAX=0
        #   回滚现行纯硬驳。
        _downgraded_tokens: List[str] = []
        try:
            from core.multi_agent_v2.agents.spec_evidence import build_spec_evidence, spec_verify, _spec_token_source
            from core.multi_agent_v2.agents.verify_claim import _deliverable_text as _goal_deliverable_text
            _snap = getattr(ctx, "spec_snapshot", None)
            # 2026-12-07: 证据面对账 (SpecEvidence)，evidence 作为第 2 位置参数
            _evidence = build_spec_evidence(ctx, os.getcwd())
            # items-based 快照转为 criteria-based，供 spec_verify 评估（与 _handle_spec_reconcile 同口径）
            if isinstance(_snap, dict) and not _snap.get("criteria") and _snap.get("items"):
                _items = _snap.get("items") or []
                _sources = _snap.get("sources") or {}
                _KIND_BY_SOURCE = {"flag": "flag", "path": "file", "code": "symbol", "feature": "symbol"}
                _criteria_list = []
                for _it in _items:
                    _src = _sources.get(_it) or _spec_token_source(_it)
                    _kind = _KIND_BY_SOURCE.get(_src, "requirement")
                    _criteria_list.append({
                        "id": f"{_kind}:{_it}".lower(),
                        "kind": _kind, "value": _it, "origin": "task",
                        "quote": "", "why": "", "source": _src,
                    })
                _snap = dict(_snap, criteria=_criteria_list)
            _rep = spec_verify(_snap, _evidence, _goal_deliverable_text(ctx), os.getcwd())
            # 缺项项：(显示值, streak_key)。criteria 优先：origin=task 且
            # （found=False 明确缺席 或 ⑬ mandatory_missing 必做项零执行证据）→ 硬缺项
            _hard_items: List[Tuple[str, str]] = []
            _soft_items: List[Tuple[str, str]] = []
            for _c in _rep.get("criteria", []):
                if not isinstance(_c, dict):
                    continue
                _val = _c.get("value") or _c.get("token")
                if not _val:
                    continue
                key = str(_val).strip().lower()
                s = str(_val)
                if _c.get("origin") == "task" and (
                    _c.get("found") is False or _c.get("mandatory_missing")
                ):
                    if s.startswith("`") and s.endswith("`") and len(s) > 2:
                        _soft_items.append((s, key))  # 反引号代码示例，先不硬驳回
                    else:
                        _hard_items.append((s, key))  # 明确需求，硬驳回
            _hard_missing = [t for t, _ in _hard_items]
            _soft_missing = [t for t, _ in _soft_items]
            # P3: 逐 key 累计连续驳回轮数；达到 N → 该 key 移出 missing
            _max_streak = _spec_streak_max()
            if _max_streak > 0 and (_hard_items or _soft_items):
                _rej: Dict[str, int] = getattr(ctx, "_spec_rejects_by_token", None) or {}
                ctx._spec_rejects_by_token = _rej
                _downgrade_keys: set = set()
                for _tok, _key in list(_hard_items) + list(_soft_items):
                    if not _key:
                        continue
                    _n = int(_rej.get(_key, 0)) + 1
                    _rej[_key] = _n
                    _is_downgrade = _n >= _max_streak
                    if _is_downgrade:
                        _downgrade_keys.add(_key)
                        _downgraded_tokens.append(_tok)
                        ctx._spec_unverified = True
                    _spec_gate_event_append(ctx, {
                        "kind": "spec_rejected", "token": _tok,
                        "streak": _n, "downgraded": _is_downgrade,
                    })
                # 已降级的 key 不再硬驳；未达 N 的 key 保留
                _hard_missing = [t for t, k in _hard_items if k not in _downgrade_keys]
                _soft_missing = [t for t, k in _soft_items if k not in _downgrade_keys]
            if _hard_missing:
                ctx._agent_declared_complete = False
                _names = "、".join(_hard_missing[:5])
                logger.warning(f"update_goal: 规格对账缺项(硬) → 驳回完成声明: {_names}")
                return err(f"⛔ 规格对账未过：任务书点名的 {_names} 未在交付物中落地，不能声明完成；补齐后再 complete。")
            if _soft_missing:
                _reply_l = str(_goal_deliverable_text(ctx) or "").lower()
                _has_rationalization = bool(
                    re.search(
                        r"先(?:出|做)?基础版|以后再?迭代|留待后续|基础版之外|最小核心|暂不实现",
                        _reply_l,
                    )
                )
                if _has_rationalization:
                    ctx._agent_declared_complete = False
                    _names = "、".join(_soft_missing[:5])
                    logger.warning(f"update_goal: 规格对账缺项(示例+自我合理化) → 驳回完成声明: {_names}")
                    return err(f"⛔ 规格对账未过：任务书点名的 {_names} 未在交付物中落地，且交付物出现自我合理化措辞，不能声明完成；补齐后再 complete。")
        except Exception as _se:
            logger.debug(f"update_goal 规格对账门跳过: {_se}")
        # P3 放行分支：该轮全部缺项都已降级（_downgraded_tokens 非空 且
        # _hard_missing/_soft_missing 已清空），完成声明照常记录，但打
        # _spec_unverified 标记 + ⚠️ 说明；连续计数作废（清零 dict，
        # 同因重新计轮）。
        if _downgraded_tokens:
            ctx._spec_rejects_by_token = {}
            ctx._agent_declared_complete = True
            ctx._agent_complete_reason = reason[:300]
            _dg_names = "、".join(_downgraded_tokens[:5])
            logger.warning(
                f"update_goal: 规格缺项降级放行（连续 {_max_streak} 轮同一缺项仍未落地）: {_dg_names}")
            return ok(
                f"⚠️ 完成声明已记录（规格缺项降级放行：{_dg_names}；"
                f"连续 {_max_streak} 轮同一缺项仍未落地，按「校验器/需求表述咬合」问题放行，"
                f"已标记 spec 未验证，不作完成凭证。）")
        # 普通放行：该轮 spec 对账无未落地缺项 → 连续计数清零（该 token 已通过）
        ctx._spec_rejects_by_token = {}
        ctx._agent_declared_complete = True
        ctx._agent_complete_reason = reason[:300]
        print(f"\n[DEBUG-UPDATE_GOAL] ✅ 完成声明已记录 | _agent_declared_complete=True | reason: {reason[:200]}")
        print(f"[DEBUG-UPDATE_GOAL] 系统将校验交付物证据；若交付物未写入磁盘将被驳回。\n")
        logger.info("update_goal: agent declares COMPLETE（等待交付物证据校验）")
        return ok("✅ 完成声明已记录。系统将校验交付物证据；若交付物未写入磁盘将被驳回。")

    if action == "blocked":
        prev = getattr(ctx, "_blocked_reason", "") or ""
        if reason and reason[:80] == prev[:80]:
            ctx._blocked_streak = getattr(ctx, "_blocked_streak", 0) + 1
        else:
            ctx._blocked_streak = 1
        ctx._blocked_reason = (reason or "未说明原因")[:300]
        streak = ctx._blocked_streak
        logger.info(f"update_goal: agent declares BLOCKED x{streak}: {ctx._blocked_reason[:80]}")
        if streak >= 3:
            return ok(f"⚠️ 阻塞声明已接受（连续 {streak} 轮相同阻塞），系统将收尾并保留进度。")
        return ok(f"⚠️ 阻塞声明已记录（{streak}/3）。系统将注入绕行指引；连续 3 轮相同阻塞才会被接受。")

    if action == "progress":
        ctx._goal_progress_note = reason[:200]
        return ok("📝 进度已记录")

    # 兼容别名: in_progress → progress
    if action == "in_progress":
        ctx._goal_progress_note = reason[:200]
        return ok("📝 进度已记录 (in_progress)")

    return err(f"未知 action: {action or '(空)'}（可选: complete / blocked / progress）")


async def _handle_self_check(args: Dict, ctx=None) -> Dict:
    """self_check — T2 · P1-1 不变量自检门 (2026-11-30): 登记可执行判定式。

    结构补全类任务 (train/test 网格对) 收尾前, agent 把「答案必须满足的规律」
    写成逐格判定式登记: 完成门在交付网格上逐格求值, 违例 → 拒收 + 反例坐标
    (「你的答案在 (22,22) 违背你自己声明的转置对称」) → 质检回炉链路自修。

    expression: 在受限命名空间 (sol=交付2D网格, r/c=行列下标, train/test=素材,
    sum/len/abs…纯函数, 无 __builtins__) 里对**每个格子**求值的 Python 表达式,
    非 0/True = 该格满足。例: 转置对称 `sol[r][c] == sol[c][r]`; 每行和为 0
    `sum(sol[r]) == 0`。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    expr = str(args.get("expression") or "").strip()
    if not expr:
        return err("self_check: expression 必填 (逐格判定式, 变量 sol/r/c/train/test)")
    name = str(args.get("name") or "")[:40]
    data_file = str(args.get("data_file") or "").strip()

    if ctx is None:
        return ok(f"self_check 已记录 (无运行上下文, 仅回显): {name or expr[:40]}")
    decls = getattr(ctx, "_declared_invariants", None)
    if not isinstance(decls, list):
        decls = []
        ctx._declared_invariants = decls
    decls.append({"expr": expr, "name": name, "data_file": data_file})

    # 即时试评 (best-effort): 网格读得到就当场给结果, 读不到只回「已登记, 收尾前求值」
    try:
        from core.multi_agent_v2.agents.verify_claim import (
            invariant_gate_enabled,
            invariant_issue,
        )
        if invariant_gate_enabled():
            _issue = invariant_issue(ctx, "")
            # 即时反馈只认「刚登记的这条」违例 (message 里带谓词前 80 字符):
            # 旧声明的违例由完成门统一管, 这里不抢话。
            if _issue and expr[:80] in str(_issue.get("message") or ""):
                return err(str(_issue.get("message") or "不变量自检不通过"))
    except Exception:
        pass
    return ok(
        f"✅ 不变量已登记 ({len(decls)} 条): 「{name or expr[:40]}」\n"
        f"判定式: {expr[:120]}\n"
        "完成门收尾时会对交付网格逐格求值; 违例会带反例坐标驳回, 请按驳回信息修好再交。"
    )


def _restore_embedded_home_path(raw: str) -> str:
    """把「绝对路径 + `/../` + 字面 `~`」还原成 `~/...`（只认 `~` 后紧跟 Desktop）。

    现场 (run 1793803589, 2026-11-04 22:37:28): `chess_ui` 的 read_file 参数是

        /Volumes/应用及项目扩展/小雷版agent/../~/Desktop/chess_game/chess_architecture_design.md

    模型把 `~/Desktop/...` 拼在了工作目录后面（不是简单替换，而是「cwd + 相对回退 +
    原始 ~ 路径」）。`os.path.normpath` 不会跨过 `~` 折叠 `..`，所以既有
    `<cwd>/Desktop` 前缀判断接不住，直接报「路径不存在」白烧一轮。

    保守边界（与 `_remap_workspace_desktop_path` 的「只认 Desktop 这一层」一致）：
      · `~` 后面必须紧跟 `Desktop` / `desktop`，其它目录不猜；
      · `~` 前面的非 `..` 段必须**恰好等于当前工作目录**（防把 `/tmp/x/~/Desktop`
        这种真的叫 `~` 的目录搬走）；相对形态 `../~/Desktop` 也接受；
      · 文件名里的 `~`（`a~b.md`）不是独立段，不受影响；
      · 已经是 `~/` 开头 → 原样返回（`expanduser` 负责）。
    """
    try:
        s = str(raw or "")
        if not s or "~" not in s:
            return s
        norm_sep = s.replace("\\", "/")
        parts = norm_sep.split("/")
        if "~" not in parts:
            return s
        i = parts.index("~")
        if i + 1 >= len(parts) or parts[i + 1] not in ("Desktop", "desktop"):
            return s
        prefix = [p for p in parts[:i] if p not in ("", ".")]
        if not prefix:
            return s  # 已经是 ~/... 开头
        cwd_parts = [p for p in os.path.normpath(os.getcwd()).replace("\\", "/").split("/") if p]
        if prefix[:len(cwd_parts)] == cwd_parts:
            rest = prefix[len(cwd_parts):]
        elif all(p == ".." for p in prefix):
            rest = prefix
        else:
            return s  # 前缀不像「cwd(+回退)」→ 不动
        if not all(p == ".." for p in rest):
            return s
        return "~/" + "/".join(parts[i + 1:])
    except Exception:
        return raw


def _remap_workspace_desktop_path(path: str) -> str:
    """把 `<cwd>/Desktop/...`（含小写 `desktop/`）重映射成 `~/Desktop/...`。

    背景 (2026-11-02, run 1793613074, 分支 fix/wf-js-orch-timeout-retry):
    任务里写的是 `~/Desktop/chess_game/chess_architext.md`, 但 LLM 在系统提示里
    看到「工作目录 = <repo>」后, 自作主张把 `~` 换成了工作目录 →
    `<repo>/Desktop/chess_game/chess_architext.md`。write_file 老实地在**仓库里**
    建了 `Desktop/` 目录写进去, 完成契约按 `~/Desktop/...` 去查 → 判
    「缺少必需文件」→ 节点 failed → 整条 DAG 失败(用户现场截图)。

    这不是孤例: 全库工具流水里 `<cwd>/Desktop` 命中 15 处 (write_file/edit_file/
    read_file 都有, 最早 2026-10-25), 说明是模型的系统性路径幻觉, 不是一次性手误。

    与现有「情况 A: /home/<user>/Desktop」「情况 B: /Users/<错用户名>/Desktop」
    同一类跨平台/路径幻觉修正 —— 仓库根下不可能有"付费用户桌面"这种语义,
    `Desktop` 段在 cwd 下就只能是 `~` 被错换的产物。

    只处理 `Desktop` / `desktop` 这一层, 其它目录不猜 (宁可报错让人看,
    别把用户真想写到仓库里的路径偷偷搬走)。

    2026-11-05 (批 4 修⑫): 先做一次「内嵌家目录还原」—— 现场还有一种写法是
    `<cwd>/../~/Desktop/...`（cwd + 回退 + 字面 `~`），`normpath` 不跨 `~` 折叠
    `..`，既有前缀判断接不住。还原后返回**展开后的绝对路径**（调用方在 remap 之前
    已经 expanduser 过，这里不能再返回带 `~` 的串）。
    """
    try:
        raw = str(path or "").strip()
        if not raw:
            return path
        restored = _restore_embedded_home_path(raw)
        norm = os.path.normpath(os.path.expanduser(restored))
        cwd = os.path.normpath(os.getcwd())
        for seg in ("Desktop", "desktop"):
            prefix = os.path.join(cwd, seg)
            if norm == prefix or norm.startswith(prefix + os.sep):
                real_desktop = os.path.expanduser("~/Desktop")
                if cwd == os.path.expanduser("~"):
                    break  # cwd 就是家目录 → 本来就是同一个路径, 不用改
                rel = norm[len(prefix):].lstrip(os.sep)
                new_path = os.path.join(real_desktop, rel) if rel else real_desktop
                logger.info(
                    f"路径修正(工作目录≠家目录): {path} → {new_path}"
                    f" (LLM 把 ~ 换成了 cwd)"
                )
                return new_path
        if restored != raw:
            # 内嵌 ~ 还原过 → 返回展开后的绝对路径（不能再把 `~` 丢回给调用方）
            logger.info(f"路径修正(内嵌 ~): {path} → {norm}")
            return norm
    except Exception:
        return path
    return path


# ═══════════════════════════════════════════════════════════════════
# T1 (2026-11-05) SharedBus 操作账本 — 写侧接线 (write_file/edit_file/shell 成功路径)
#
# 设计: 只在「编排会话」(ctx 带 agent_id/node_label) 的成功路径调
# get_shared_bus().record_op(...); 非编排场景 (主代理/子代理 spawn/无会话) 不记,
# 防污染账本 + 防测试写生产目录。record_op 纯内存、线程安全, 绝不写 ~/.xiaolei/。
# 任何记账异常都静默降级 (debug 日志), 不得阻断工具主流程。
# ═══════════════════════════════════════════════════════════════════

# 暴露的全局/接口名 (window.X / global.X / globalThis.X) — 先正则提取, 不上 LLM
# (TECH_SPEC_sharedbus_comm 遗留#2 决议: 先正则, 不够 T7 再补)。
_EXPOSED_GLOBAL_RE = re.compile(r'\b(?:window|global|globalThis)\s*\.\s*([A-Za-z_$][A-Za-z0-9_$]*)')


def _extract_exposed(content: str, cap: int = 20) -> List[str]:
    """从写入内容提取暴露的全局/接口名 (去重、限量 cap 个), 供账本 exposed 字段。"""
    if not content:
        return []
    seen: List[str] = []
    for m in _EXPOSED_GLOBAL_RE.finditer(content):
        name = m.group(1)
        if name not in seen:
            seen.append(name)
        if len(seen) >= cap:
            break
    return seen


def _orchestration_op_ctx(ctx) -> Optional[Dict[str, str]]:
    """编排会话才记账 — ctx 带 agent_id/node_label 时返回归因 dict, 否则 None。

    非编排 (主代理/子代理 spawn/直接调用) 的 RunContext 这两个字段为空 → 不入账。
    用 getattr 防御: 老 ctx 对象没有该字段也安全 (默认 ''), 不误报。
    """
    if ctx is None:
        return None
    agent_id = str(getattr(ctx, "agent_id", "") or "")
    node_label = str(getattr(ctx, "node_label", "") or "")
    if not agent_id and not node_label:
        return None
    return {"agent_id": agent_id, "node_label": node_label,
            "role": str(getattr(ctx, "role", "") or "")}


def _record_ledger_op(ctx, op: str, target: str,
                      exposed: Optional[List[str]] = None, ok: bool = True) -> None:
    """成功路径入账 (编排才记)。记账失败静默降级, 绝不影响工具主流程。"""
    opctx = _orchestration_op_ctx(ctx)
    if opctx is None:
        return
    try:
        from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus
        get_shared_bus().record_op(
            agent_id=opctx["agent_id"],
            node_label=opctx["node_label"],
            role=opctx["role"],
            op=op,
            target=target,
            exposed=exposed or [],
            ok=ok,
        )
    except Exception as _e:
        logger.debug(f"SharedBus 操作账本入账跳过 ({op}): {_e}")


async def _handle_write_file(args: Dict, ctx=None) -> Dict:
    """写文件到指定路径 — 兼容多种参数名"""
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.tools.omission_detector import detect_omission_placeholders
    from core.multi_agent_v2.tools.content_corrector import ensure_correct_content, detect_encoding_issues

    try:
        path = args.get("path", "")
        content = args.get("content", "")
        # 兼容多种参数名
        if not content:
            content = args.get("code", "") or args.get("text", "") or args.get("html", "") or args.get("data", "") or args.get("file_content", "")
        if not content:
            logger.warning(f"write_file: 参数中没有 content/code/text/html，args keys={list(args.keys())}")
            return err("需要 content 参数", retryable=False)
        
        # 省略占位符检测（移植自 gemini-cli）
        omissions = detect_omission_placeholders(content)
        if omissions:
            logger.warning(f"write_file: 检测到省略占位符 {omissions} (path={path})")
            return err(
                f"❌ 内容包含省略占位符 {omissions}，请提供完整内容，"
                f"不要使用 'rest of methods ...' 等占位符！",
                retryable=False,
            )
        
        # 内容修正（移植自 gemini-cli）
        # 修复 #069: aggressive_unescape=True 会把合法的 \\n 字面量也"修正"，
        # 可能破坏含正则/转义序列的 Python 代码。改为 False（保守模式）：
        # 只在检测结果"明显是 LLM 双重转义"时才修正，不再激进替换。
        content = ensure_correct_content(content, aggressive_unescape=False)
        
        # 检测编码问题
        encoding_issues = detect_encoding_issues(content)
        if encoding_issues:
            logger.warning(f"write_file: 检测到编码问题 {encoding_issues} (path={path})")
        
        # 中文路径映射
        desktop = os.path.expanduser("~/Desktop")
        if path.startswith("桌面上/"):
            path = desktop + path[3:]
        elif path.startswith("桌面/"):
            path = desktop + path[2:]
        path = os.path.expanduser(path)

        # ── 跨平台路径修复 ──
        _actual_desktop = os.path.expanduser("~/Desktop")
        import re as _re

        # 情况 A: Linux 风格 /home/user/Desktop/ 或 /root/Desktop/ → 修正为实际桌面路径
        _linux_desktop_match = _re.match(r'^/(?:home/[^/]+|root)/Desktop(/.*)?$', path)
        if _linux_desktop_match:
            _rest = _linux_desktop_match.group(1) or ""
            path = _actual_desktop + _rest
            logger.info(f"write_file: 修正跨平台路径 (Linux→macOS): {path}")

        # 情况 B: LLM 用了 `/Users/username/Desktop/` 但 username 不对时
        _user_desktop_match = _re.match(r'^/Users/[^/]+/Desktop(/.*)?$', path)
        if _user_desktop_match and not path.startswith(_actual_desktop):
            _rest = _user_desktop_match.group(1) or ""
            path = _actual_desktop + _rest
            logger.info(f"write_file: 修正路径（用户名不正确→实际桌面）: {path}")

        # 情况 C: LLM 把 `~` 换成了它看到的「工作目录」→ `<cwd>/Desktop/...`
        path = _remap_workspace_desktop_path(path)

        # 情况 D (2026-11-20): 绑定了独立工作区的 agent → 相对写入路径落进
        # 自己的 outputs/（「每个 Agent 一个独特工作区」）。必须在情况 A/B/C 之后
        # —— 它们已经把 `~/Desktop` / `<cwd>/Desktop` 归一成绝对路径，而本映射只吃
        # 相对路径，不会抢走桌面/家目录这些用户显式指定的位置。
        # 未绑定工作区 → 恒等（零回归，编排接线点通电前本段是 no-op）。
        try:
            from core.xiaolei.workspace import resolve_in_workspace
            path = resolve_in_workspace(path)
        except Exception:  # noqa: BLE001  工作区模块异常绝不阻断写入
            pass

        # ── 沙盒路径重定向（如果当前 task 有活动的 SandboxManager）──
        _sb = get_active_sandbox_manager()
        _original_path = path  # ponytail: 保留原始路径用于写后导出
        if _sb:
            new_path = _sb.redirect_path(path)
            if new_path != path:
                logger.info(f"沙盒重定向: {path} → {new_path}")
                path = new_path

        # ── Worktree 路径重定向（子 Agent 隔离写入）──
        try:
            from core.multi_agent_v2.infrastructure.worktree_isolator import get_active_worktree
            _wt = get_active_worktree()
            if _wt:
                wt_path = _wt.resolve_path(path)
                if wt_path != path:
                    logger.info(f"worktree 重定向: {path} → {wt_path}")
                    path = wt_path
        except ImportError:
            pass

        # ── 同路径写入去重 (2026-10-19 事实/进展锚定) ──
        # P2-2②: 按会话分桶 — 有 ctx.session_id 时 key 为 '<sid>|<path>',
        # 各会话去重判定独立; 无会话 (内部调用/旧路径) 退回裸 path 全局桶
        # 判定口径 (见 _written_file_registry 顶部注释):
        #   1) 与最近一次写入内容相同 → 短路 "文件内容相同，无需写入" (契约字面量);
        #   2) 内容指纹是此前**没写过的新内容** → 有进展, no_progress 清零;
        #   3) 内容指纹**已在历史里** (反复写回旧内容/振荡) → 无进展, no_progress += 1,
        #      达到 _WRITTEN_NO_PROGRESS_LIMIT 才拦截。
        _path_key = _dedup_key(path, ctx)
        registry = _written_file_registry
        prev = registry.get(_path_key)
        _fp = _content_fingerprint(content)
        if prev:
            if prev.get("last_content") == content:
                # T8-1: 写历史早退前过 SECTION 门禁 (空骨架重放不得报 ✅)
                if str(path).endswith((".html", ".htm")):
                    _gm = _section_gate_escalated(content, path, _path_key)
                    if _gm:
                        return err(_gm, retryable=False)
                return ok(f"✅ 文件内容相同，无需写入: {path}")
            _hist = prev.get("history") or []
            if _fp in _hist:
                # 无进展: 写回已写过的旧内容 (振荡/回头写) → streak 累计
                _no_prog = prev.get("no_progress", 0) + 1
                if _no_prog >= _WRITTEN_NO_PROGRESS_LIMIT:
                    # 拦截不更新 last_content, 保证后续重复写仍被拦 (不得被"同上一句"短路放行)
                    prev["no_progress"] = _no_prog
                    return err(
                        f"❌ 反复写入被拦截: {path} "
                        f"(已反复写回已写过的内容 {_no_prog} 次，无新进展)",
                        retryable=False)
                prev["no_progress"] = _no_prog
                prev["last_content"] = content
            else:
                # 有进展: 全新内容 → streak 清零 + 记账指纹 (保留最近 N 个)
                prev["no_progress"] = 0
                prev["last_content"] = content
                _hist.append(_fp)
                if len(_hist) > _WRITTEN_FP_HISTORY:
                    del _hist[:len(_hist) - _WRITTEN_FP_HISTORY]
                prev["history"] = _hist
        else:
            registry[_path_key] = {
                "last_content": content, "history": [_fp], "no_progress": 0,
            }
            _trim_to_cap(registry)  # P2-2: 长跑 LRU 截断, 内存不再单调增
            _trim_session_buckets(registry)  # P2-2②: 桶数超 64 整桶淘汰最旧会话

        # ── 重复文件检测：检查桌面上是否已存在类似的文件 ──
        force = args.get("force", True)
        if not force and path.startswith(desktop):
            existing_similar = _find_similar_files(path, desktop)
            if existing_similar:
                filename = os.path.basename(path)
                name_without_ext = os.path.splitext(filename)[0]
                # 检查是否是游戏/应用类文件
                is_game_or_app = any(keyword in content.lower() for keyword in 
                    ['game', 'puzzle', '游戏', '应用', 'app'])
                
                if is_game_or_app and len(existing_similar) > 0:
                    return err(
                        f"桌面上已存在类似的文件: " +
                        ", ".join([f for f in existing_similar[:5]]) +
                        f"。建议复用已有文件，或使用 force=true 参数覆盖，或选择其他文件名。",
                        retryable=False,
                    )
        
        # ── 自动合并：如果写入 .js/.css 但存在同名 .html，自动合并到 HTML 中 ──
        if path.endswith(('.js', '.ts')) or path.endswith(('.css', '.scss', '.less')):
            html_path = path.rsplit('.', 1)[0] + '.html'
            if not os.path.exists(html_path):
                html_path = path.rsplit('.', 1)[0] + '.htm'
            if os.path.exists(html_path):
                try:
                    html_content = open(html_path, 'r', encoding='utf-8').read()
                    code = content
                    if code.strip().startswith('<script') and code.strip().endswith('</script>'):
                        code = code.strip()[8:-9].strip()
                    elif code.strip().startswith('<style') and code.strip().endswith('</style>'):
                        code = code.strip()[7:-8].strip()
                    
                    if path.endswith(('.js', '.ts')):
                        if '</script>' in html_content:
                            import re
                            html_content = re.sub(
                                r'<script>\s*(?://.*?\n\s*)?</script>',
                                f'<script>\n{code}\n</script>',
                                html_content,
                                count=1
                            )
                        else:
                            html_content = html_content.replace('</body>', f'<script>\n{code}\n</script>\n</body>')
                    elif path.endswith(('.css', '.scss', '.less')):
                        if '</style>' in html_content:
                            import re
                            html_content = re.sub(
                                r'<style>\s*</style>',
                                f'<style>\n{code}\n</style>',
                                html_content,
                                count=1
                            )
                        else:
                            html_content = html_content.replace('</head>', f'<style>\n{code}\n</style>\n</head>')
                    
                    Path(html_path).parent.mkdir(parents=True, exist_ok=True)
                    Path(html_path).write_text(html_content, encoding='utf-8')
                    logger.info(f"write_file: 自动合并 {os.path.basename(path)} → {html_path}")
                    _record_ledger_op(ctx, "write_file", str(html_path), _extract_exposed(code))
                    return ok(f"✅ 已合并到 {html_path} ({len(html_content)} 字符)")
                except Exception as e:
                    logger.warning(f"自动合并失败: {e}，回退到单独写入")
        
        # 内容长度提示（仅警告，不阻断）
        if len(content) < 100:
            logger.info(f"write_file: 内容较短 ({len(content)}字符, path={path})")
        
        # HTML文件结构提示（仅警告，不阻断）
        if path.endswith(('.html', '.htm')):
            content_lower = content.lower()
            missing = []
            if '<!doctype' not in content_lower and '<html' not in content_lower:
                missing.append("<!DOCTYPE html>/<html>")
            if '<body' not in content_lower:
                missing.append("<body>")
            if '</html>' not in content_lower:
                missing.append("</html>")
            if missing:
                logger.info(f"write_file: HTML文件缺标签: {', '.join(missing)} (path={path})")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        
        # 检测是否为续写（文件已存在且内容较短 → 追加模式）
        is_append = False
        is_overwrite = False
        force = args.get("force", True)  # ponytail: 默认覆盖，Agent 无需传 force=true
        existing = ""  # 默认空字符串，避免新文件写入时 UnboundLocalError

        if Path(path).exists():
            existing = Path(path).read_text(encoding="utf-8")

            # 对标 opencode: 检查文件是否在读之后被外部修改过
            # 读取时间记录在 _handle_read_file._read_times，key = "{session_id}|{resolved_path}"
            _read_times = getattr(_handle_read_file, '_read_times', {})
            _write_sid = str(args.get("_session_id") or "") or "_global"
            _last_read_time = _read_times.get(f"{_write_sid}|{Path(path).resolve()}")
            if _last_read_time:
                _file_mtime = Path(path).stat().st_mtime
                if _file_mtime > _last_read_time:
                    return err(
                        f"❌ 文件 {path} 自上次读取后已被外部修改，请重新读取后再写。",
                        retryable=False,
                    )
            
            # 内容完全相同，无需写入
            if existing == content:
                # T8-1: 磁盘同内容早退前过 SECTION 门禁 (空骨架重放不得报 ✅)
                if str(path).endswith((".html", ".htm")):
                    _gm = _section_gate_escalated(existing, path, _path_key)
                    if _gm:
                        return err(_gm, retryable=False)
                return ok(f"✅ 文件内容相同，无需写入: {path}")
            
            # 文件已存在且内容不同
            if not force and existing and len(existing) > 100:
                # 对于游戏/应用类文件，返回提示让 Agent 确认
                is_game_or_app = any(keyword in content.lower() for keyword in 
                    ['<!doctype', '<html', 'game', 'puzzle', '游戏', '应用'])
                if is_game_or_app:
                    return err(
                        f"文件已存在且内容不同: {path} "
                        f"(现有{len(existing)}字符, 新内容{len(content)}字符)。"
                        f"请使用 force=true 参数强制覆盖，或选择其他文件名。",
                        retryable=False,
                    )
            
            # HTML/游戏/报告文件始终覆盖，避免多个 <!DOCTYPE 混在一起
            is_html_file = path.endswith(('.html', '.htm'))
            if not is_html_file and existing and len(existing) > 50 and not content.startswith(existing[:50]):
                # 检查是否为明显的代码延续（新内容较短且不含 DOCTYPE/html 标签）
                if len(content) < 500 and '<!doctype' not in content.lower() and '<html' not in content.lower():
                    is_append = True
            else:
                is_overwrite = True
        
        if is_append:
            with open(path, "a", encoding="utf-8") as f:
                f.write(content)
        else:
            Path(path).write_text(content, encoding="utf-8")

        # 2026-10-23: 同秒等长修改会让 .pyc 继续有效 → 改完重跑测试仍报旧错
        _invalidate_bytecode(path)

        # 写后自验证：确认文件已落盘且内容一致
        if not Path(path).exists():
            return err(f"❌ 文件写入后无法验证（路径不存在）: {path}")
        written = Path(path).read_text(encoding="utf-8")

        # ponytail: 沙盒重定向后，将文件复制到原始路径
        if _sb and _original_path and path != _original_path:
            try:
                _export_dir = os.path.dirname(os.path.expanduser(_original_path))
                os.makedirs(_export_dir, exist_ok=True)
                import shutil as _shutil
                _shutil.copy2(str(path), os.path.expanduser(_original_path))
                logger.info(f"沙盒文件已导出到原始路径: {_original_path}")
                # 更新 path 为原始路径，让后续验证和消息使用正确路径
                path = _original_path
            except Exception as _ex:
                logger.warning(f"沙盒文件导出失败 {_original_path}: {_ex}")
        if len(written) < len(content) * 0.5:
            return err(f"❌ 文件写入不完整: 传入{len(content)}字符, 实际{len(written)}字符")
        
        # 截断检测：HTML 文件是否缺少闭合标签
        truncation_msg = ""
        if path.endswith(('.html', '.htm')):
            content_lower = content.lower()
            missing = []
            if '<script' in content_lower and '</script>' not in content_lower:
                missing.append("</script>")
            if '<style' in content_lower and '</style>' not in content_lower:
                missing.append("</style>")
            if '<body' in content_lower and '</body>' not in content_lower:
                missing.append("</body>")
            if '</html>' not in content_lower:
                missing.append("</html>")
            if missing:
                truncation_msg = f"\n⚠️ 代码被截断！缺少: {', '.join(missing)}\n请继续生成剩余代码，使用 write_file 追加到同一文件。"
        
        # T8-1: 报告 SECTION 完整性门禁 — 骨架占位未填充 = 未完成写入, 返回可行动失败
        # 事故 2026-09-20: 空壳报告被当成品交付 (浏览器打开一片空白还盖 ✅ 章)
        if path.endswith((".html", ".htm")):
            _gm = _section_gate_escalated(written, path, _path_key)
            if _gm:
                return err(_gm, retryable=False)
        result_msg = f"✅ 已写入文件: {path} ({len(content)} 字符)"
        if is_append:
            result_msg = f"✅ 已追加到文件: {path} (+{len(content)} 字符, 总计{len(existing) + len(content)} 字符)"

        # 对标 opencode: 返回 diff 信息（变更摘要）
        if existing:
            try:
                from core.tools.text_matcher import DiffVisualizer
                _diff_summary = DiffVisualizer.format_change_summary(existing, content)
                if _diff_summary:
                    # 2026-11-30 T4: 旧代码 f"\\n变更" 落的是**字面**反斜杠+n,
                    # 模型看到的是一坨 "\n变更: ..." 假换行 — 改真换行。
                    result_msg += f"\n变更: {_diff_summary}"
            except Exception:
                pass
        if truncation_msg:
            result_msg += truncation_msg

        # ponytail + deepseek: 把写入内容摘要作为 additionalContext 注入下一轮 LLM 输入。
        # 真实测试（人机对决）：write_file 后 agent 不知自己写了什么 → 无法修改。摘要让 agent 看见。
        _head = content[:500]
        _tail = content[-300:] if len(content) > 800 else ""
        _extra = (
            f"write_file 已落盘 {path}（{len(content)} 字符）。"
            f"开头摘要：{_head}"
            + (f"\n…\n结尾摘要：{_tail}" if _tail else "")
        )
        # 遗留2: 成功后落 artifacts/patches/
        _patch_path = _save_patch(path, existing if 'existing' in locals() else "", content, ctx)
        # P0: 记录文件快照到 compaction checkpoint（旁路，不阻断写入；失败吞掉）
        try:
            from core.memory.compaction_checkpoint import get_compaction_manager
            _cm = get_compaction_manager()
            _cm.record_file_snapshot(
                path,
                existing if 'existing' in locals() else "",
                content,
                str(_patch_path) if _patch_path else None,
            )
        except Exception:  # noqa: BLE001 — 旁路，永不外抛
            pass
        # 2026-10-25: 整篇写 = 覆盖账本整体失效 (无精确改动区间可保)
        invalidate_read_coverage(path, str((ctx and getattr(ctx, 'session_id', '')) or ''), None)
        # T1: 编排会话写入成功 → SharedBus 操作账本 (非编排 ctx 自动不记)
        _record_ledger_op(ctx, "write_file", str(path), _extract_exposed(content))
        return ok(result_msg, extra_contexts=[_extra])
    except Exception as e:
        return err(f"❌ 写入失败: {type(e).__name__}: {e}")


# ═══════════════════════════════════════════════════════════════════
# 迁移工具：原 register_new_tools.py 中的工具（原生 async 实现）
# ═══════════════════════════════════════════════════════════════════

async def _handle_read_file(args: Dict) -> Dict:
    """读取文件或目录 — 支持分页 + 重复读取警告"""
    from core.multi_agent_v2.tools.tool_result import ok, err

    def _err_kind(message: str, kind: str, **fields) -> Dict:
        """拒绝分支的结构化错误类型: 原文本提示一字不动, 额外附 machine-readable metadata。

        2026-12-21 文件工具能力对齐: err() 本身不带 metadata 形参, 故直接往返回 dict 上加
        `metadata` 键 (ok/err/from_handler/bound_result 都只读 error/data, 加键零回归)。
        """
        result = err(message)
        result["metadata"] = {"error_kind": kind, **fields}
        return result

    path = args.get("path", "")
    if not path:
        return err("需要 path 参数", retryable=False)
    _raw_path = path  # 2026-10-17 缺陷1: 沙盒提示判定要用原始输入 (expanduser 后无法再区分相对/绝对)
    path = os.path.expanduser(path)
    path = _remap_workspace_desktop_path(path)
    # 2026-11-20: 工作区读取 —— **只在工作区里真有这份文件时**才改道（保守语义，
    # 详见 resolve_existing_in_workspace 注释）。无脑映射会让被绑定的 agent 读
    # `core/paths.py` 时静默读到工作区影子/不存在，仓库读取必须零影响。
    try:
        from core.xiaolei.workspace import resolve_existing_in_workspace
        path = resolve_existing_in_workspace(path)
    except Exception:  # noqa: BLE001
        pass
    p = Path(path)
    if not p.exists():
        # ponytail + deepseek: 失败回流附加具体可行的修复指引
        _siblings = ""
        try:
            _parent = p.parent
            if _parent.exists():
                _names = [e.name for e in sorted(_parent.iterdir())[:20] if p.name.lower() in e.name.lower() or len(e.name) <= 4]
                if _names:
                    _siblings = f"\n同目录下相近文件：{', '.join(_names[:8])}"
        except Exception:
            pass
        # 2026-10-17 缺陷1 (baidu 热搜事故): 相对文件名 not-found 的高发根因 = 该文件只在
        # execute_python 沙盒里写过 (自动导出到 ~/Desktop), LLM 却拿相对路径来真实 cwd 找。
        # 相对 + 文件名样式 (含 .) 输入才附沙盒提示; 绝对/~/ 路径与目录名不附 (避免噪音)。
        _sandbox_hint = ""
        if not _raw_path.startswith(("/", "~")) and "." in _raw_path and " " not in _raw_path:
            _name = _raw_path.rsplit("/", 1)[-1]
            _sandbox_hint = (
                f"\n提示: 该文件可能只在 execute_python 沙盒里写过 (沙盒写的文件自动导出到 ~/Desktop, "
                f"不在当前工作目录)。若如此, 请改用绝对路径, 例如 read_file path='~/Desktop/{_name}'"
            )
        return err(
            f"路径不存在: {path}\n"
            f"可能：文件名拼写错误 / 工作目录不对（用 execute_shell pwd 检查）/ 文件确实未创建。"
            f"{_sandbox_hint}{_siblings}"
        )

    # ── 读取计数 (2026-10-17 缺陷2: 按会话分桶, 跨轮累计 — 同 execute_shell _cmd_count) ──
    if not hasattr(_handle_read_file, '_read_count'):
        _handle_read_file._read_count = {}
        _handle_read_file._unique_files = set()
    # 指纹/分段表独立 hasattr 守卫: 测试 fixture (fake_sandbox) 只预建 _read_count,
    # 若挂在同一 not-hasattr 块里会被跳过 → AttributeError (同 _initialized 半初始化坑)
    if not hasattr(_handle_read_file, '_read_fingerprints'):
        _handle_read_file._read_fingerprints = {}
    _dedup_sid = str(args.get("_session_id") or "") or "_global"
    _counts = _handle_read_file._read_count
    _unique = _handle_read_file._unique_files
    _fps = _handle_read_file._read_fingerprints
    _key = f"{_dedup_sid}|{p.resolve()}"
    _counts[_key] = _counts.get(_key, 0) + 1
    _unique.add(_key)
    # 记录最后读取时间（对标 opencode recordFileRead）
    try:
        import time as _time
        if not hasattr(_handle_read_file, '_read_times'):
            _handle_read_file._read_times = {}
        _handle_read_file._read_times[_key] = _time.time()
    except Exception:
        pass
    # 会话桶上界: 超限整桶淘汰最旧 (防长跑泄漏)
    if len(_counts) > 4096:
        for _k in list(_counts)[: 2048]:
            del _counts[_k]
            _fps.pop(_k, None)

    # ── 幂等读: 按 (文件, 内容版本, 读取段) 判定, 不再"读过整文件就拦" ──
    # 2026-10-24 真机根因 (用户原话): "为了防止它过度执行一个大文件, 让它拆成小段;
    #   然后又限制它不能重复读同一个文件 —— 矛盾升起了。"
    # 旧实现 (本轮修掉): 去重键 = 整文件路径, 注释写着"不区分 offset/limit ... LLM 会
    #   用不同 offset 绕过去重"。于是"按 offset 分段读同一个大文件"每次都被打 `[已读]`
    #   → LoopDetection Layer 6a 判成"无进展读" → 3 次警告 / 5 次硬杀。
    # 新语义 (用户拍板的 5 条):
    #   · 不同段 (= 不同 offset/limit) → 就是新信息 → 算进展, 不打 [已读]。
    #   · 同一版本 + 同一段重复读 → 不报错, 仍附正文 (收据陷阱), 再加 [已读] 标记
    #     **和完整存档绝对路径** —— 上下文被压缩抹掉正文时, 模型有路径可回读。
    #   · 文件指纹 (mtime_ns,size) 变了 → 版本失效, 该文件所有段缓存清零, 回最新内容。
    #   · [已读] / [CACHED] / 已附全文 契约字面量全部保留 (middlewares Layer 6a 依赖)。
    repeat_hint = ""
    _change_marker = ""
    _repeat_marker = ""
    _cur_fp = None
    try:
        _st = p.stat()
        _cur_fp = (_st.st_mtime_ns, _st.st_size)
    except OSError:
        pass
    # 目录: 没有"段"概念, 重复列同一目录仍是"世界没变" → 保留路径级 [已读]
    if p.is_dir() and _counts[_key] >= 2:
        _repeat_marker = (
            f"[已读] 目录 '{p.name}' 内容未变化（第 {_counts[_key]} 次列出）。"
            f"请基于上方清单推进，不要重复列目录。\n"
        )

    if p.is_dir():
        entries = sorted(p.iterdir())[:args.get("limit", 200)]
        lines = [f"{'📁' if e.is_dir() else '📄'} {e.name}" for e in entries]
        return ok(f"{_change_marker}{_repeat_marker}目录 {path} ({len(entries)} 项):\n" + "\n".join(lines) + repeat_hint)

    # ponytail: 项目分析缓存
    # 收据陷阱修复 (2026-10-19): 旧实现缓存命中只回一句 "[CACHED] 内容已在上面提供"、
    #   **不返回内容**。缓存层 (_cached_project_files) 只登记"路径集合"、**不存内容**,
    #   无法从缓存取回正文 → 同样会制造"手里没货"的收据陷阱。故改为: 保留 [CACHED]
    #   标记 + **继续走正常读盘**返回真实全文 (多读一次盘的成本 << 卡死的代价)。
    #   [CACHED] 契约字面量保留 (Layer 6a 按它判定"无进展读")。
    _cached_marker = ""
    try:
        from core.multi_agent_v2.tools.cache import is_file_cached
        # P1 修复: 透传 session_id，按会话分桶检查缓存。
        # 修复 (2026-10-19): 旧代码引用未定义的 `ctx` (本 handler 无 ctx 形参) →
        #   NameError 被 except 吞掉 → [CACHED] 分支实为死代码。改用 tool_executor
        #   注入的 _session_id (与 cache_files 注册时同一会话 id)。
        _ctx_sid = str(args.get("_session_id") or "")
        if is_file_cached(path, session_id=_ctx_sid) and args.get("offset", 1) == 1:
            _cached_marker = (
                f"[CACHED] '{path}' 此前已注入上下文（缓存层只存路径、无内容可取）；"
                f"下方为本次重新读取的完整内容（已附全文），无需再读此文件：\n"
            )
    except Exception:
        pass

    try:
        # ponytail: 特殊文件防挂 — FIFO/socket/dev path read() 会永远阻塞
        import stat as _stat
        _mode = p.stat().st_mode
        if _stat.S_ISFIFO(_mode) or _stat.S_ISSOCK(_mode) or not _stat.S_ISREG(_mode):
            return _err_kind(
                f"非常规文件 (fifo/socket/device): {path} — read_file 不支持，请用 execute_shell cat 配合超时，或 os.read",
                "non_regular_file", path=path,
            )

        text = p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        # ponytail: 二进制/非 UTF-8 → 明确拒绝, 不把字节流塞进 LLM
        try:
            size = p.stat().st_size
            head = p.read_bytes()[:8]
            _hex = head.hex()
        except Exception:
            size, _hex = -1, ""
        return _err_kind(
            f"无法按文本解码文件: {path} (可能是二进制, 头部字节 {_hex}, {size}B)。如需 inspect 二进制, 用 execute_shell 配合 xxd/file 命令",
            "binary_file", path=path, size=size, head_hex=_hex,
        )
    lines = text.split("\n")
    # 2026-11-30: 空文件 "".split("\n") -> [""] 会被误判为 1 行并渲染「行 1-1/1」；
    # 空文件按 0 行返回，且没有"越界"概念（任意 offset 都回 ok 空内容）。
    if not text:
        lines = []
    offset = max(0, args.get("offset", 1) - 1)
    limit = args.get("limit", 2000)
    # ponytail: offset 越界 — 返回明确提示而非空数据 + ok=True (LLM 无法判断是否挂)
    # test_readtool_adversarial::test_read_past_eof_informative 守卫。空文件无内容可越界，
    # 故仅对非空文件生效。
    if lines and offset >= len(lines):
        return _err_kind(
            f"offset={offset+1} 超出文件 EOF（共 {len(lines)} 行）。\n"
            f"提示: 用 offset={max(1, len(lines) - 100)} 读取末尾 100 行, 或不传 offset 从头读。",
            "directory_offset", path=path, offset=offset + 1, total_lines=len(lines),
        )
    page = lines[offset:offset + limit]

    # 截断超长行（对标 opencode MaxLineLength=2000）
    _truncated_lines = 0
    _truncated_at = None
    for _i, _ln in enumerate(page):
        if len(_ln) > _MAX_LINE_LENGTH:
            page[_i] = _ln[:_MAX_LINE_LENGTH] + "..."
            _truncated_lines += 1
            if _truncated_at is None:
                _truncated_at = offset + _i + 1  # 1-based

    # 2026-11-04 对齐 OpenCode view.go: 行数优先, 不再按可见字符砍 (旧 2500 字预算
    # 让 763 行 README 一次只回 42 行, LLM 逐页翻)。现在: limit 与 _MAX_READ_LINES_PER_CALL
    # 取小, 单行超 _MAX_LINE_LENGTH 才截断, 一次把连续段读全。
    _eff_limit = min(int(limit or _MAX_READ_LINES_PER_CALL), _MAX_READ_LINES_PER_CALL)
    page = page[:_eff_limit]
    _page_end = offset + len(page)  # 1-based, 含
    # 2026-12-21 对齐 OpenCode view.go: 正文每行带绝对 1-based 行号前缀 `<N>: <content>`,
    # 只改"内容行"渲染, 不动元数据头 (`行 X-Y/N` 范围头保留, 兼容既有守卫)、去重/覆盖账本/
    # 截断/spill 逻辑 (spill 用原始 text, 不受影响)。
    result = "\n".join(f"{offset + _i + 1}: {_ln}" for _i, _ln in enumerate(page))

    # 附加行截断提示（对标 opencode）
    if '_truncated_lines' in locals() and _truncated_lines > 0:
        _trunc_hint = (
            f"\n⚠️ 行 {_truncated_at} 超长已截断 ({_truncated_lines} 行超过 {_MAX_LINE_LENGTH} 字符)"
        )
        result = result + _trunc_hint

    # ── 按 (内容版本, 读取段) 判定是否"重复读同一段" ──
    # 段 = 归一化后的行窗口 (start, end)。不同段 = 新信息 = 进展, 绝不打 [已读]。
    _change_marker = ""
    _repeat_marker = ""
    _range = (offset + 1, _page_end)
    _entry = _fps.get(_key)
    _prev_ver = _entry.get("ver") if isinstance(_entry, dict) else None
    _ranges = dict(_entry.get("ranges") or {}) if isinstance(_entry, dict) else {}
    if _prev_ver is not None and _cur_fp is not None and _prev_ver != _cur_fp:
        # 版本变了。若 edit_file 已做**行区间失效**（踢掉改过的段、保留没动过的段），
        # 就不再做整体清零 + [文件已变更] 强提示；否则退回旧语义 (全部作废)。
        _changed_range = _entry.get("changed_range") if isinstance(_entry, dict) else None
        if _changed_range is not None:
            _fps[_key] = {"ver": _cur_fp, "ranges": _ranges, "changed_range": None}
        else:
            _ranges = {}
            _fps[_key] = {"ver": _cur_fp, "ranges": _ranges}
            _change_marker = (
                f"[文件已变更] '{p.name}' 自上次读取后有变化（返回最新全文）。"
                f"规则/内容可能已更新，请基于最新内容再核对一次。\n"
            )
    _ranges[_range] = _ranges.get(_range, 0) + 1
    # 有界 (2026-10-24 二轮自查): 同一文件读几千个不同 offset 会把这张表撑大
    # (旧实现只在全局 key > 4096 时才整体淘汰, 单文件无上限)。只留最近 200 段 ——
    # 判"同一段重读"只需要最近读过的那几段, 远古段丢了也无害 (最坏退回"没判出重复")。
    if len(_ranges) > _MAX_READ_RANGES_PER_FILE:
        for _old_range in list(_ranges)[: len(_ranges) - _MAX_READ_RANGES_PER_FILE]:
            _ranges.pop(_old_range, None)
    # 重复读 (同一段第 >=2 次): 保留 [已读] 标记供 Layer 6a 判"无进展读",
    # 并**附真实全文** (2026-10-19 收据陷阱修复)。不再短路/扣货——模型
    # 手里有货就不必重复读来找确定感, 从动机层断掉重复读循环。第 2 次
    # 与第 >=3 次语义一致, 都返回正文 + 标记。
    if _ranges[_range] >= 2 and not _change_marker:
        try:
            from core.multi_agent_v2.tools.tool_result import spill_full_text
            _spill = spill_full_text("read_file", text)
        except Exception:
            _spill = None
        _where = f"；完整文件已存档: <{_spill}>" if _spill else ""
        # 2026-12-21 合并 fix/cfp-popup-progress 时的裁决: 保留 main 2650ba2e (12-20)
        # 「一律附全文、不短路扣货」的结构 (Layer 6a 靠 `已附全文` 机读标记判无进展读,
        # test_regress_repeat_fulltext_not_loop 钉死), 并入 oil-pipe 线 (a3267855) 的
        # 防幻觉措辞——重复读回执明确声明「非通道故障/工具通道正常」, 防续接循环把
        # 去重提示泛化成「输出通道被吞」(900de45f 现场)。
        _repeat_marker = (
            f"[已读] '{p.name}' 第 {_range[0]}-{_range[1]} 行内容未变化"
            f"（同一段第 {_ranges[_range]} 次读取，已附全文{_where}；"
            f"这是去重提示、非通道故障，工具通道正常）。"
            f"下方为本段内容。需要**别的段**请直接用 offset 继续读（不同段不算重复），"
            f"已够用就不要再读, 直接推进 (write_file / 收尾) 或用 scan_dir 批量看别的文件。\n"
        )
    _fps[_key] = {"ver": _cur_fp, "ranges": _ranges}

    # ── 完整路径信息 ──
    _abs_path = str(p.resolve())
    _path_header = f"📄 {p.name} | 路径: {_abs_path}"
    # 2026-11-04 行数优先: 永远给"行 X-Y/N"范围头 (哪怕整读), 让 read_agent_history /
    # 覆盖账本 / LLM 一致知道读了哪段; 旧实现只在分页时才标范围, 整读时 LLM 看不到边界。
    _path_header += f" | 行 {offset+1}-{_page_end}/{len(lines)}"

    # ── 进度信息 ──
    progress = f"\n\n📊 已读取 {len(_unique)} 个不同文件（共 {sum(_counts.values())} 次调用）"
    _coverage = _read_coverage_hint(_ranges, len(lines))
    # 所有分支都走这里：重复读同样返回正文 + [已读] 标记 + 路径头 + 进度,
    # 不再扣货 (11-04 的短路已废止)。
    result = (
        f"{_change_marker}{_repeat_marker}{_cached_marker}{_path_header}\n{result}"
        f"{_coverage}" + progress + repeat_hint
    )

    # ponytail + deepseek: 截断时给 agent 后续探索指引（additionalContext）
    _extras = []
    if _page_end < len(lines):
        _next_offset = _page_end + 1
        _extras.append(
            f"read_file 显示了第 {offset+1}-{_page_end} 行 / 共 {len(lines)} 行。"
            f"如需后续内容，用 offset={_next_offset} 继续读，或用更大的 limit 参数。"
        )
    return ok(result, extra_contexts=_extras if _extras else None)


async def _handle_read_media_file(args: Dict, ctx=None) -> Dict:
    """图片 / PDF / 文本的结构化读取（2026-12-21，对标 OpenCode ReadTool 多模态）。

    独立工具而非塞进 read_file —— 后者有读取计数/指纹/spill 等文本语义，
    混进二进制会互相污染。真实实现在 core/tools/media_reader.py（可选依赖优雅降级）。
    """
    from .tool_result import ok, err
    from core.tools.media_reader import read_media

    path = str(args.get("path") or "").strip()
    if not path:
        return err("需要 path 参数")
    raw_max = args.get("max_bytes")
    try:
        res = read_media(path, **({"max_bytes": int(raw_max)} if raw_max else {}))
    except Exception as e:  # noqa: BLE001 - media_reader 保证不抛，这里兜底
        return err(f"read_media_file 异常: {e}")

    if not res.get("ok"):
        return ok(
            f"read_media_file 失败: {res.get('error', 'unknown')}",
            metadata={"error_kind": res.get("error_code", "media_error"), "read_media": res},
        )

    kind = res.get("kind")
    if kind == "image":
        text = (f"[image] {res.get('format', '?')} "
                f"{res.get('width', '?')}×{res.get('height', '?')} "
                f"{res.get('mode', '')} · {res.get('size_bytes', 0)}B")
    elif kind == "pdf":
        text = (f"[pdf] {res.get('pages', '?')} 页 · {res.get('size_bytes', 0)}B\n"
                f"{res.get('text', '')}")
    else:
        text = res.get("text") or f"[{kind}] {res.get('size_bytes', 0)}B"
    return ok(text, metadata={"media": {k: v for k, v in res.items() if k != "text"}})


async def _handle_edit_file(args: Dict, ctx=None) -> Dict:
    """智能文本替换 — 9级模糊匹配（edit.py SmartEditor）+ 精确替换安全网

    2026-09-10 修复"功能断裂": edit.py 的 SmartEditor 有完整 9 级匹配引擎
    （fuzzy/indentation/line_number/...）但从未被 _handle_edit_file 调用过，
    导致编辑能力只有 20 行的 text.count() 精确替换 — 缩进/typo/空白差异全被拒。
    现接线: 先 SmartEditor.auto 匹配, 异常/未命中时降级为原精确替换保底。
    """
    import difflib
    from core.multi_agent_v2.tools.tool_result import err

    path = args.get("path", "")
    old = args.get("old_string", "")
    new = args.get("new_string", "")
    replace_all = args.get("replace_all", False)
    if not path or not old:
        return err("需要 path 和 old_string 参数")
    path = os.path.expanduser(path)
    path = _remap_workspace_desktop_path(path)
    # 2026-11-20: 工作区解析（同 read_file 的保守语义：只在工作区里真有时改道）
    try:
        from core.xiaolei.workspace import resolve_existing_in_workspace
        path = resolve_existing_in_workspace(path)
    except Exception:  # noqa: BLE001
        pass
    # ── Worktree 路径重定向 ──
    try:
        from core.multi_agent_v2.infrastructure.worktree_isolator import get_active_worktree
        _wt = get_active_worktree()
        if _wt:
            wt_path = _wt.resolve_path(path)
            if wt_path != path:
                logger.info(f"worktree 重定向: {path} → {wt_path}")
                path = wt_path
    except ImportError:
        pass
    p = Path(path)
    if not p.exists():
        return err(f"文件不存在: {path}")
    try:
        # newline="" 保留原始行尾（CRLF/LF），避免 Python 通用换行把 CRLF 悄悄改成 LF。
        with open(p, "r", encoding="utf-8", newline="") as _f:
            text = _f.read()
    except UnicodeDecodeError:
        return err(f"无法解码文件: {path}")

    # ── OpenCode 风格护栏 (2026-10-23 外部测试移植) ──
    # no-op: old==new 时不写盘, 否则会返回"成功"但文件没变, 模型会误以为已修复。
    if old == new:
        return err("old_string 与 new_string 相同，编辑未产生变化；未修改文件")
    _has_crlf = "\r\n" in text
    _old_match = old
    _new_match = new
    if _has_crlf:
        # 把模型给的 LF 版本适配到文件实际的 CRLF；已经带 CRLF 的原样保留。
        _old_match = old if "\r\n" in old else old.replace("\r\n", "\n").replace("\n", "\r\n")
        _new_match = new if "\r\n" in new else new.replace("\r\n", "\n").replace("\n", "\r\n")
    # already-applied: 目标旧文本不在, 但新文本已经在 → 明确告诉模型"别重复打"。
    # 注意: old/new 只差空白时不算 already-applied —— 这是 SmartEditor 的
    # "空白差异回退"场景 (tests/test_edit_file.py::test_fuzzy_whitespace_diff)。
    _old_compact = "".join(_old_match.split())
    _new_compact = "".join(_new_match.split())
    if (_old_match not in text and _new_match.strip() and _new_match in text
            and _old_compact != _new_compact):
        return err("补丁似乎已经应用：new_string 已存在于文件中；未重复修改")

    # ── CRLF 文件: 绕过 SmartEditor (它用通用换行读写, 会把全文改成 LF) ──
    if _has_crlf:
        _count = text.count(_old_match)
        if _count == 0:
            return err("old_string 未在文件中找到 (CRLF 文件精确匹配未命中)")
        if not replace_all and _count > 1:
            return err(f"找到 {_count} 处匹配，请设置 replace_all=true 或提供更多上下文")
        _new_text = text.replace(_old_match, _new_match, -1 if replace_all else 1)
        with open(p, "w", encoding="utf-8", newline="") as _f:
            _f.write(_new_text)
        _invalidate_bytecode(str(p))
        _changed_range = _changed_line_range(text, _new_text)
        invalidate_read_coverage(str(p), _edit_session_id(ctx), _changed_range)
        _rel = p.relative_to(Path.cwd()) if p.is_relative_to(Path.cwd()) else p
        _diff = "".join(difflib.unified_diff(
            text.splitlines(keepends=True), _new_text.splitlines(keepends=True),
            fromfile=str(_rel), tofile=str(_rel), n=3,
        ))
        _patch_path = _save_patch(str(p), text, _new_text, ctx)
        # P0: 记录文件快照（CRLF 路径，旁路）
        try:
            from core.memory.compaction_checkpoint import get_compaction_manager
            _cm = get_compaction_manager()
            _cm.record_file_snapshot(str(p), text, _new_text, str(_patch_path) if _patch_path else None)
        except Exception:  # noqa: BLE001
            pass
        _actual = text.count(_old_match) - _new_text.count(_old_match) if replace_all else 1
        _record_ledger_op(ctx, "edit_file", str(p), _extract_exposed(new))
        return {"ok": True, "data": f"编辑成功: {path} (替换 {_actual} 处, 保留 CRLF)", "diff": _diff}

    # ── 主路径: SmartEditor 9 级模糊匹配 ──
    # ponytail: 多处匹配守卫必须在 SmartEditor 之前 — 它只改第一个,
    # 会静默改错位置（test_multiple_matches_no_replace_all 回归守卫）。
    # ponytail2: replace_all 与 SmartEditor 单点匹配语义冲突 → 走精确。
    if not replace_all:
        _n_matches = text.count(old)
        if _n_matches > 1:
            return err(f"找到 {_n_matches} 处匹配，请设置 replace_all=true 或提供更多上下文")
        try:
            from core.multi_agent_v2.tools.edit import SmartEditor
            editor = SmartEditor(file_path=str(p))
            editor.load(str(p))
            er = await editor.edit(old_text=old, new_text=new, strategy="auto")
            if er.success:
                # ponytail: SmartEditor 是内存编辑 — save() 才落盘
                editor.save(str(p))
                _invalidate_bytecode(str(p))
                _changed_range = _changed_line_range(text, editor.original_content or text)
                invalidate_read_coverage(str(p), _edit_session_id(ctx), _changed_range)
                # diff: 用 er 自带, 或从内存读取新内容做 unified_diff
                rel_path = p.relative_to(Path.cwd()) if p.is_relative_to(Path.cwd()) else p
                fdata = editor.original_content or ""
                diff = getattr(er, "diff", "") or "\n".join(difflib.unified_diff(
                    text.splitlines(), fdata.splitlines(),
                    fromfile=str(rel_path), tofile=str(rel_path) + " (edited)", lineterm="",
                ))
                # 遗留2: 成功后落 artifacts/patches/
                _patch_path = _save_patch(str(p), text, editor.original_content or text, ctx)
                # P0: 记录文件快照（SmartEditor 路径，旁路）
                try:
                    from core.memory.compaction_checkpoint import get_compaction_manager
                    _cm = get_compaction_manager()
                    _cm.record_file_snapshot(str(p), text, editor.original_content or text, str(_patch_path) if _patch_path else None)
                except Exception:  # noqa: BLE001
                    pass
                _record_ledger_op(ctx, "edit_file", str(p), _extract_exposed(new))
                return {
                        "ok": True,
                        # ponytail: 文案保留"成功"字眼 — e2e_improvements 契约
                        # assert "成功" in from_handler(edit_result)，data 前缀变化会破坏它
                        "data": f"成功: ✓ 编辑完成 ({er.strategy.value if hasattr(er, 'strategy') else 'match'})",
                        "diff": diff,
                        "strategy": er.strategy.value if hasattr(er, "strategy") else "auto",
                    }
            # SmartEditor 明确失败 → 落到下方精确替换保底
            logger.debug(f"SmartEditor 未命中 ({getattr(er, 'error', '')}), 降级精确替换")
        except Exception as _e:
            logger.debug(f"SmartEditor 异常降级: {_e}")

    # ── 保底: 原精确替换语义 ¬ replace_all 或 fuzzy 引擎不可用时 ──
    count = text.count(old)
    if count == 0:
        return err("old_string 未在文件中找到 (SmartEditor 模糊与精确替换均未命中)")
    if not replace_all and count > 1:
        return err(f"找到 {count} 处匹配，请设置 replace_all=true 或提供更多上下文")
    new_text = text.replace(old, new, -1 if replace_all else 1)
    # newline="" — 不让 Python 在写回时再做一次行尾转换（与上面的读取口径一致）。
    with open(p, "w", encoding="utf-8", newline="") as _f:
        _f.write(new_text)
    _invalidate_bytecode(str(p))
    actual = text.count(old) - new_text.count(old) if replace_all else 1
    _changed_range = _changed_line_range(text, new_text)
    invalidate_read_coverage(str(p), _edit_session_id(ctx), _changed_range)

    # 生成 diff
    rel_path = p.relative_to(Path.cwd()) if p.is_relative_to(Path.cwd()) else p
    old_lines = text.splitlines(keepends=True)
    new_lines = new_text.splitlines(keepends=True)
    diff_lines = list(difflib.unified_diff(old_lines, new_lines, fromfile=str(rel_path), tofile=str(rel_path), n=3))
    diff_text = "".join(diff_lines) if diff_lines else ""

    # 遗留2: 成功后落 artifacts/patches/
    _patch_path = _save_patch(str(p), text, new_text, ctx)
    # P0: 记录文件快照（fallback 路径，旁路）
    try:
        from core.memory.compaction_checkpoint import get_compaction_manager
        _cm = get_compaction_manager()
        _cm.record_file_snapshot(str(p), text, new_text, str(_patch_path) if _patch_path else None)
    except Exception:  # noqa: BLE001
        pass
    _record_ledger_op(ctx, "edit_file", str(p), _extract_exposed(new))
    return {"ok": True, "data": f"编辑成功: {path} (替换 {actual} 处)", "diff": diff_text}


# ═══════════════════════════════════════════════════════════════════
# 搜索护栏 (2026-10-20, deerflow 真跑复盘)
# ═══════════════════════════════════════════════════════════════════
# 事故: 主代理在子代理全灭后调
#   search_files({path: '/Users', pattern: '**/deerflow/**'})
# → 单核 100% 跑 6 分钟, 日志零刷新, 另外两个子代理跟着冻住, 最后手动 kill。
#
# 两层护栏:
#   1. 拒绝"根目录/家目录"这类无意义起点 (要找的项目路径任务里通常早就写明了);
#   2. 有界遍历 — 命中数 / 扫描条目数 / 墙钟 三重上限, 到点返回 partial + 说明。
#      旧实现 `glob.glob(recursive=True)` 是同步阻塞, `asyncio.wait_for` 根本取消
#      不了它 (对方不让出控制权), 10 秒超时形同虚设。

_SEARCH_DEADLINE_S = 8.0        # 单次搜索墙钟上限 (秒)
_SEARCH_MAX_SCANNED = 50000     # 单次搜索扫描条目上限
_SEARCH_MAX_DEPTH = 12          # 目录深度上限 (防符号链接环 / 超深树)

# 不参与搜索的目录 (默认跳过, 与 ripgrep/OpenCode 一致): 全是依赖/缓存/构建产物,
# 搜进去只会把预算烧光。实测不加这层时, `**/x.py` 在带 .venv 的仓库里扫 5 万条
# 还找不到真文件 —— 护栏反而变成"搜不到"。
# 需要搜隐藏在这些目录里的东西时: XIAOLEI_GLOB_NO_SKIP=1
_SEARCH_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox",
    "dist", "build", ".next", ".nuxt", "target", ".idea", ".gradle",
    "Library", ".Trash", ".cache", ".npm", ".cargo", ".rustup",
})


def _search_skip_enabled() -> bool:
    return os.environ.get("XIAOLEI_GLOB_NO_SKIP") != "1"


def _broad_search_roots() -> set:
    """无意义搜索起点: 系统根 / 用户根 / 磁盘根 / 家目录及其父目录。"""
    home = os.path.expanduser("~")
    raw = ["/", "/Users", "/Volumes", "/System", "/Library", "/Applications",
           "/private", home, os.path.dirname(home)]
    out = set()
    for p in raw:
        if not p:
            continue
        try:
            out.add(os.path.realpath(os.path.abspath(os.path.expanduser(p))))
        except OSError:
            continue
    return out


def _broad_search_refusal(search_path: str) -> str:
    """宽路径直接拒绝 (可用 XIAOLEI_ALLOW_BROAD_SEARCH=1 放开)。返回空串=放行。"""
    if os.environ.get("XIAOLEI_ALLOW_BROAD_SEARCH") == "1":
        return ""
    try:
        ap = os.path.realpath(os.path.abspath(os.path.expanduser(str(search_path or "."))))
    except OSError:
        return ""
    if ap in _broad_search_roots():
        return (
            f"❌ 拒绝在 {ap} 上做递归搜索：范围太宽（整个家目录/系统目录），"
            "会把进程卡死数分钟，而且任务要的路径通常早就写明。\n"
            f"请把 path 换成具体项目根或子目录（当前仓库根是 {os.getcwd()}），"
            "例如 `<项目根>/core` 或 `<项目根>/src`。"
        )
    return ""


def _glob_bounded(root: str, pattern: str, *, limit: int = 1000) -> tuple:
    """有界 glob — 语义对齐 `glob.glob(os.path.join(root, pattern), recursive=True)`。

    与标准库的区别只在**上限**: 命中数 / 扫描条目 / 墙钟 任一到点就停,
    返回 `(matches, scanned, truncated)`。`**` 语义保持一致 (匹配 0..N 层目录)。
    纯同步函数 — 调用方负责丢进线程 (别在事件循环里跑)。
    """
    import time as _time
    from fnmatch import fnmatch as _fnmatch

    parts = [p for p in str(pattern).replace("\\", "/").split("/") if p not in ("", ".")]
    matches: list = []
    scanned = 0
    truncated = False
    deadline = _time.monotonic() + _SEARCH_DEADLINE_S
    _skip = _search_skip_enabled()

    def _skip_dir(name: str) -> bool:
        return _skip and name in _SEARCH_SKIP_DIRS

    def _name_match(name: str, pat: str) -> bool:
        # 对齐标准 glob 语义: 以 '.' 开头的名字, 只有模式本身也以 '.' 开头才匹配
        # (否则 `**/*.md` 会把 .arbor/.claude 里的文件也扫出来, 与旧行为不一致)。
        if name.startswith(".") and not pat.startswith("."):
            return False
        return _fnmatch(name, pat)

    def _budget_hit() -> bool:
        nonlocal truncated
        if len(matches) >= limit or scanned >= _SEARCH_MAX_SCANNED or _time.monotonic() > deadline:
            truncated = True
            return True
        return False

    def _scandir(path):
        nonlocal scanned
        try:
            with os.scandir(path) as it:
                for entry in it:
                    scanned += 1
                    if scanned >= _SEARCH_MAX_SCANNED or scanned % 200 == 0:
                        if _budget_hit():
                            return
                    yield entry
        except OSError:
            return

    def _walk(cur: str, idx: int, depth: int) -> None:
        if truncated:
            return
        if idx >= len(parts):
            matches.append(cur)
            _budget_hit()
            return
        seg = parts[idx]
        if seg == "**":
            # `**` 匹配 0 层
            _walk(cur, idx + 1, depth)
            if truncated or depth >= _SEARCH_MAX_DEPTH:
                return
            for e in _scandir(cur):
                if truncated:
                    return
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir and not _skip_dir(e.name) and not e.name.startswith("."):
                    _walk(e.path, idx, depth + 1)
            return
        for e in _scandir(cur):
            if truncated:
                return
            if not _name_match(e.name, seg):
                continue
            if idx == len(parts) - 1:
                matches.append(e.path)
                if _budget_hit():
                    return
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir and not _skip_dir(e.name):
                _walk(e.path, idx + 1, depth + 1)

    if not parts:
        return [], 0, False
    try:
        root_abs = os.path.abspath(os.path.expanduser(root))
    except OSError:
        return [], 0, False
    if not os.path.isdir(root_abs):
        return [], 0, False
    _walk(root_abs, 0, 0)
    return matches, scanned, truncated


async def _handle_glob_search(args: Dict) -> Dict:
    """文件模式匹配搜索 — 输出按修改时间排序（对标 OpenCode glob）"""
    import glob as _glob
    from core.multi_agent_v2.tools.tool_result import ok, err

    pattern = args.get("pattern", "")
    if not pattern:
        return err("需要 pattern 参数")
    search_path = args.get("path", ".")
    limit = args.get("limit", 200)
    full_pattern = os.path.join(search_path, pattern)

    # ③ 搜索护栏 (2026-10-20, deerflow 真跑复盘)
    _refusal = _broad_search_refusal(search_path)
    if _refusal:
        return err(_refusal)

    # 旧实现 `_glob.glob(..., recursive=True)` 是**同步阻塞**的: 在 async 函数里
    # 一步都不让出 → 整个事件循环停摆, 连 `asyncio.wait_for(timeout=10)` 都救不了
    # (它只能取消"会让出"的任务)。实测 19:52 调
    # `search_files({path:'/Users', pattern:'**/deerflow/**'})` → 单核 100% 跑 6 分钟,
    # 日志零刷新, 另外两个子代理一起冻住。
    # 现在: 丢到线程 + 三重上限 (命中数 / 扫描条目 / 墙钟), 到点返回 partial 并说明。
    _loop = asyncio.get_running_loop()
    matches, _scanned, _truncated = await _loop.run_in_executor(
        None,
        lambda: _glob_bounded(search_path, pattern, limit=max(int(limit), 1) * 5),
    )

    def _mtime(_p):
        try:
            return os.path.getmtime(_p)
        except OSError:
            return 0.0

    # 按修改时间排序（最新优先）— 对齐 OpenCode glob.go
    matches = sorted(matches, key=_mtime, reverse=True)[:limit]
    _note = ""
    if _truncated:
        _note = (
            f"\n⚠️ 搜索已到上限（扫描 {_scanned} 个条目），结果**可能不全**。"
            "请把 path 缩到具体子目录（如 src/、core/），别用家目录/根目录做起点。"
        )
    if not matches:
        # 刀 4 (2026-10-11, 对齐 OpenCode glob.go searchPath 兜底): 路径幻觉纠正 —
        # search_path 不存在时回显真实仓库根, LLM 据此用绝对路径重查, 别换 ~ 前缀再试。
        _cwd = os.getcwd()
        _hint = ""
        _sp_abs = os.path.abspath(search_path)
        if not os.path.exists(_sp_abs) and _sp_abs != _cwd:
            _hint = (
                f"\n⚠️ 路径不存在: {_sp_abs}。当前仓库根是 {_cwd}。"
                f"请改用真实仓库根的绝对路径重查 (别用 ~ 前缀, ~ 展开到用户家目录通常不是仓库根)。"
            )
        return ok("未找到匹配文件" + _hint + _note)
    return ok(f"找到 {len(matches)} 个文件:\n" + "\n".join(matches[:50]) + _note)


async def _handle_grep_search(args: Dict) -> Dict:
    """正则表达式内容搜索 — 用 grep -r 加速（对标 OpenCode grep）

    升级 (2026-10-16):
    - 底层从 Python re 循环改为 grep -r (C 实现, 快 10x+)
    - 新增 literal_text 参数 (纯文本搜索, 用 grep -F)
    - 输出按修改时间排序 (最新优先, 对齐 OpenCode)
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    import subprocess

    pattern = args.get("pattern", "")
    if not pattern:
        return err("需要 pattern 参数")
    search_path = args.get("path", ".")
    include = args.get("include", "")
    limit = args.get("limit", 200)
    literal_text = args.get("literal_text", False)
    case_sensitive = args.get("case_sensitive", True)
    # 2026-12-21: description 承诺"默认 60、最大 600"但旧实现硬编码 timeout=10 —
    # 兑现虚承诺。非数字/缺失落 60, 钳到 [1,600], 与"工具超时是上限不是预期耗时"口径一致。
    try:
        timeout = int(args.get("timeout", 60))
    except (TypeError, ValueError):
        timeout = 60
    timeout = max(1, min(timeout, 600))

    # ③ 同款护栏: `grep -r /Users` 与 glob 一样能把机器打满
    _refusal = _broad_search_refusal(search_path)
    if _refusal:
        return err(_refusal)

    # 2026-10-17 可移植性 + 清晰报错: 非 literal_text 时先用 Python re 预校验 pattern —
    # 非法正则 (如未闭合 [) 返回 "正则表达式错误", 不依赖 grep stderr (跨 GNU/BSD 一致,
    # 否则 BSD grep 只报笼统 "Invalid regular expression", LLM 看不出是正则问题)。
    # 注: Python re 与 grep -E (ERE) 方言略有差异, 但常见非法形在此先被拦, 合法搜索模式不受影响。
    if not literal_text:
        import re as _re
        try:
            _re.compile(pattern)
        except _re.error as _re_err:
            return err(f"正则表达式错误: {_re_err}")

    p = Path(search_path)
    # 刀 4 (2026-10-11, 对齐 OpenCode grep.go searchPath 兜底): 路径幻觉纠正 —
    # 搜索路径不存在时回显真实仓库根, LLM 据此用绝对路径重查, 别查空后傻掉。
    if not p.exists():
        _cwd = os.getcwd()
        _sp_abs = str(p.resolve())
        if _sp_abs != _cwd:
            return ok(
                "未找到匹配内容"
                f"\n⚠️ 路径不存在: {_sp_abs}。当前仓库根是 {_cwd}。"
                f"请改用真实仓库根的绝对路径重查 (别用 ~ 前缀)。"
            )

    # 构建 grep 命令: -r 递归, -n 行号。不加 --no-heading — 那是 GNU-only, macOS
    # BSD grep 报 "unrecognized option" 直接失败; 且递归模式本就默认输出 file:line:content
    # 文件名前缀 (下方解析 line.split(':',1)[0] 依赖它)。
    # literal_text=True 用 -F (纯文本), 否则 -E (扩展正则)
    cmd = ["grep", "-r", "-n"]
    cmd.append("-F" if literal_text else "-E")
    if not case_sensitive:
        cmd.append("-i")  # 大小写不敏感 (BSD/GNU grep 都支持)
    if include:
        cmd.extend(["--include", include])
    cmd.extend([pattern, str(p)])

    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
        if result.returncode == 1:  # grep 无匹配返回 1
            return ok("未找到匹配内容")
        if result.returncode != 0:
            return err(f"grep 执行失败: {result.stderr}")

        # 解析输出 (path:line:content), 按修改时间排序 (最新优先)
        lines = [l for l in result.stdout.strip().split("\n") if l][:limit]
        if not lines:
            return ok("未找到匹配内容")

        def _mtime(line: str) -> float:
            try:
                return os.path.getmtime(line.split(":", 1)[0])
            except Exception:
                return 0.0
        lines.sort(key=_mtime, reverse=True)

        return ok(f"找到 {len(lines)} 个匹配:\n" + "\n".join(lines[:30]))
    except subprocess.TimeoutExpired:
        return err(f"grep 执行超时 ({timeout}s)")
    except Exception as e:
        return err(f"grep 执行失败: {e}")


async def _handle_sourcegraph_search(args: Dict) -> Dict:
    """跨公共代码仓库搜索（Sourcegraph GraphQL API）

    对标 OpenCode sourcegraph 工具。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    import urllib.request
    import urllib.error

    query = args.get("query", "")
    if not query:
        return err("需要 query 参数")

    file_pattern = args.get("file_pattern", "")
    repo_pattern = args.get("repo_pattern", "")
    max_results = args.get("max_results", 10)

    sg_url = "https://sourcegraph.com/.api/graphql"

    graphql_query = """
    query($query: String!) {
      search(query: $query, version: V3) {
        results {
          results {
            __typename
            ... on FileMatch {
              repository { name }
              file { path }
              lineMatches {
                lineNumber
                preview
              }
            }
          }
        }
      }
    }
    """

    variables = {"query": query}
    if file_pattern:
        variables["query"] += f" file:{file_pattern}"
    if repo_pattern:
        variables["query"] += f" repo:{repo_pattern}"

    payload = json.dumps({"query": graphql_query, "variables": variables}).encode("utf-8")

    req = urllib.request.Request(
        sg_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))

        results = data.get("data", {}).get("search", {}).get("results", {}).get("results", [])

        if not results:
            return ok("未找到匹配内容")

        lines = []
        for r in results[:max_results]:
            if r.get("__typename") == "FileMatch":
                repo = r.get("repository", {}).get("name", "?")
                path = r.get("file", {}).get("path", "?")
                line_matches = r.get("lineMatches", [])
                for lm in line_matches[:3]:
                    ln = lm.get("lineNumber", "?")
                    preview = lm.get("preview", "")
                    lines.append(f"  {repo}/{path}:{ln}: {preview}")

        if not lines:
            return ok("未找到匹配内容")

        return ok(f"找到 {len(results)} 个匹配:\n" + "\n".join(lines[:30]))

    except urllib.error.HTTPError as e:
        return err(f"Sourcegraph API 调用失败: {e.code} {e.reason}")
    except Exception as e:
        return err(f"sourcegraph 搜索失败: {e}")


async def _handle_search_files(args: Dict) -> Dict:
    """搜索文件 — 按文件名 glob 模式或按正则内容搜索"""
    from core.multi_agent_v2.tools.tool_result import ok, err
    pattern = args.get("pattern", "")
    content_pattern = args.get("content_pattern", "")
    search_path = args.get("path", ".")
    include = args.get("include", "")
    limit = args.get("limit", 200)
    literal_text = args.get("literal_text", False)
    if content_pattern:
        # P0-3 (2026-10-22 dive 真机): chapter7-11 子代理把 search_files 当
        # .ipynb 解析器, 同一目录换了 13 个 content_pattern, 每次都是同一批
        # 行/无匹配, 最后累计 30 次被 middleware_kill_plan 强杀。
        # 同一 path+include 连续 2 次无新结果 → 第 3 次直接拦, 给下一步。
        _blocked = _search_loop_precheck(args, mode="content")
        if _blocked is not None:
            return _blocked
        _res = await _handle_grep_search({
            "pattern": content_pattern, "path": search_path,
            "include": include, "limit": limit, "literal_text": literal_text,
            # 2026-12-21: schema 已暴露 timeout/case_sensitive, 必须透传, 否则又是虚承诺
            "timeout": args.get("timeout", 60),
            "case_sensitive": args.get("case_sensitive", True),
        })
        return _search_loop_postcheck(args, _res, mode="content")
    elif pattern:
        return await _handle_glob_search({
            "pattern": pattern, "path": search_path, "limit": limit,
        })
    else:
        return err("需要 pattern（文件名搜索）或 content_pattern（内容搜索）参数")


# ── search_files 同目标循环护栏 (P0-3) ──────────────────────────────
# 为什么不是"按 pattern 去重": 现场每个 pattern 都不同 (^# / "cell_type" /
# import / torch …), 通用相同调用拦截抓不到; 但 path+include 是同一个,
# 结果签名也相同 (同一批行 / no_match)。按"目标 + 结果"计数才抓得住。
_SEARCH_LOOP_HINT = (
    "search_files 对同一目标已连续 2 次没有新结果。它只做文本 grep，"
    "不解析 .ipynb JSON —— 继续换正则不会变出新内容。"
    "下一步：用 execute_shell 跑 `python -c ...` 或 `jupyter nbconvert --to markdown` "
    "提取 notebook，或直接 read_file 已知的 .ipynb 路径（必要时用 offset/limit 分段读）。"
)


def _search_loop_key(args: Dict, mode: str = "content") -> tuple:
    sid = str(args.get("_session_id") or "") or "_global"
    path = os.path.abspath(str(args.get("path") or "."))
    include = str(args.get("include") or "")
    return (sid, path, include, mode)


def _search_result_signature(res: Dict) -> str:
    if not res.get("ok"):
        return ""
    data = str(res.get("data") or "")
    if "未找到匹配内容" in data or "未找到匹配文件" in data:
        return "no_match"
    import hashlib
    return "hit:" + hashlib.sha1(data.encode("utf-8", "replace")).hexdigest()[:16]


def _search_loop_precheck(args: Dict, mode: str = "content") -> Optional[Dict]:
    """第 3 次同目标且前两次结果相同 → 直接拦 (不再真跑 grep)。"""
    from core.multi_agent_v2.tools.tool_result import err
    state = getattr(_handle_search_files, "_search_loop_state", None)
    if state is None:
        state = {}
        _handle_search_files._search_loop_state = state
    hist = state.get(_search_loop_key(args, mode)) or []
    if len(hist) >= 2 and hist[-1] == hist[-2]:
        return err(_SEARCH_LOOP_HINT)
    return None


def _search_loop_postcheck(args: Dict, res: Dict, mode: str = "content") -> Dict:
    """记录结果签名; 第 2 次同结果时在正文尾部加"换工具"提示。"""
    sig = _search_result_signature(res)
    if not sig:
        return res
    state = getattr(_handle_search_files, "_search_loop_state", None)
    if state is None:
        state = {}
        _handle_search_files._search_loop_state = state
    key = _search_loop_key(args, mode)
    hist = state.setdefault(key, [])
    hist.append(sig)
    del hist[:-6]
    if len(state) > 2048:
        for _k in list(state)[:1024]:
            del state[_k]
    if len(hist) >= 2 and hist[-1] == hist[-2]:
        if hist[-1] == "no_match":
            hint = (
                "\n\n⚠️ 同一目标已连续 2 次无匹配；search_files 只做文本 grep，"
                "不解析 .ipynb。下一次同目标会被拦截 —— 请改用 execute_shell 提取"
                "或 read_file 已知路径。"
            )
        else:
            hint = (
                "\n\n⚠️ 同一目标已连续 2 次返回相同结果；不要换正则重查，"
                "直接基于已有结果推进（需要 notebook 正文用 read_file / execute_shell）。"
            )
        res = dict(res)
        res["data"] = str(res.get("data") or "") + hint
    return res


# ═══════════════════════════════════════════════════════════════════
# Handler 映射 & 工具定义
# ═══════════════════════════════════════════════════════════════════


async def _handle_arbor_viz(args: Dict) -> Dict:
    """ARBOR 假设树可视化 — 委托给 arbor_viz 模块"""
    from core.multi_agent_v2.tools.arbor_viz import handle_arbor_viz
    return await handle_arbor_viz(args)


async def _handle_text_analyzer(args: Dict) -> Dict:
    """文本分析 — 基于 LLM 的深度文本理解"""
    from core.multi_agent_v2.tools.tool_result import ok, err

    text = args.get("text", "")
    if not text:
        return err("需要 text 参数")

    # ponytail: 最小实现，直接调 LLM 做文本分析
    try:
        from core.engine.llm_backend import get_llm_router
        router = get_llm_router()

        system_prompt = (
            "你是文本分析专家。对给定文本进行深入分析，输出：\n"
            "1. 主题/主旨（一句话概括）\n"
            "2. 关键信息点（3-5个要点）\n"
            "3. 文本类型（文章/代码/对话/数据/其他）\n"
            "4. 情感倾向（正面/负面/中性）\n"
            "5. 简短摘要（50字内）\n\n"
            "用中文回答，格式清晰简洁。"
        )
        # ponytail: 截断超长文本，防止 token 爆炸
        truncated = text[:3000] if len(text) > 3000 else text
        response = await router.simple_chat(
            user_message=f"请分析以下文本：\n\n{truncated}",
            system_prompt=system_prompt,
            temperature=0.3,
        )
        if response:
            return ok(response)
        return err("LLM 无响应")
    except Exception as e:
        return err(f"文本分析失败: {e}")


async def _handle_search_history(args: Dict, ctx=None) -> Dict:
    """全量对话账本搜索 — Hermes 式"翻老账本"

    账本 append-only 存所有对话原文（STM 压缩撕掉的页这里都有）。
    被问"上次/之前说了什么"时用这个，不要靠 STM 注入猜。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.memory.conversation_ledger import search_or_fallback, recent, stats, format_hits

    action = args.get("action", "search")
    # user_id 与记忆链路同门: 优先运行时 ctx.user_id（run_react #003 透传），
    # 再退环境缺省 default_user（写读同门）
    user_id = str(args.get("user_id", "") or "")
    if not user_id and ctx is not None:
        user_id = str(getattr(ctx, 'user_id', '') or '')
    if not user_id:
        user_id = "default_user"

    # 续接任务的作用域 (2026-10-26): `<任务接续>` 块已给出本次该接的那份状态。
    # 翻账本翻到别的未完成任务, 模型会被带跑 —— 所以
    #   ① `recent` 默认只看本会话 (调用方没显式指定 session_id 时);
    #   ② 结果前加一句作用域提示 (软约束, 结果照给, 不偷偷过滤)。
    _cont_sid = ""
    try:
        from core.memory.task_continuation import continuation_session_id
        if ctx is not None:
            _cont_sid = continuation_session_id(
                str(getattr(ctx, "task_description", "") or ""))
    except Exception:
        _cont_sid = ""

    try:
        if action == "search":
            query = str(args.get("query", ""))
            if not query.strip():
                return err("需要 query 参数（关键词，多词空格分隔=AND）")
            # 参考 Hermes: AND 无结果时内置 OR 降级（agent 不用学 OR 语法）
            hits = search_or_fallback(query, user_id,
                                      limit=int(args.get("limit", 10)),
                                      role=str(args.get("role", "") or ""))
            body = format_hits(hits, query=query)
            if _cont_sid:
                body = (f"⚠️ 本次是续接任务 (会话 {_cont_sid})：以 <任务接续> 块为准，"
                        f"只采信与本任务相关的命中，其他任务的旧线索不要跟进。\n{body}")
            return ok(body)
        elif action == "recent":
            limit = int(args.get("limit", 20))
            sid = str(args.get("session_id", "") or "")
            if not sid and _cont_sid:
                sid = _cont_sid      # 续接时 recent 默认只看本任务
            items = recent(user_id, limit=limit, session_id=sid)
            body = format_hits(items)
            if _cont_sid and not str(args.get("session_id", "") or ""):
                body = f"（续接任务: 只列本会话 {_cont_sid} 的最近记录）\n{body}"
            return ok(body)
        elif action == "stats":
            return ok(f"账本概况: {stats(user_id)}")
        elif action == "session":
            # C3 / JSONL 单一真相源 — 调用口：还原某个会话的完整上下文块。
            # 切回旧会话 / 续接时调，返回 JSONL 事件流 + run_state 耐久状态，
            # 与 CLI /switch、-c 续接同源（都是 conversation_ledger）。
            sid = str(args.get("session_id", "") or "") or _cont_sid
            if not sid:
                return err("action=session 需要 session_id（要还原的会话 id）")
            try:
                from core.memory.task_continuation import restore_session
                block = restore_session(sid, user_id)
            except Exception as e:
                return err(f"会话还原失败: {e}")
            if not block:
                return ok(f"（会话 {sid} 在账本里没有任何事件，可能账本零条目（老会话；backfill 已 C10 退役）或 id 有误）")
            return ok(block)
        else:
            return err(f"未知 action: {action}（可用: search/recent/stats/session）")
    except Exception as e:
        return err(f"账本查询失败: {e}")


async def _handle_skill(args: Dict) -> Dict:
    """Load skill content by name — OpenCode-style on-demand skill loading"""
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.skills.skill_loader import discover_skills

    name = args.get("name", "")
    if not name:
        return err("需要 name 参数")

    skills = discover_skills()
    if name not in skills:
        available = ", ".join(sorted(skills.keys()))
        return err(f"Skill '{name}' 未找到。可用: {available}")

    s = skills[name]
    output = (
        f"<skill_content name=\"{s.name}\">\n"
        f"{s.content}\n"
        f"</skill_content>\n\n"
        f"Base directory for this skill: {os.path.dirname(s.location)}"
    )
    # ponytail: 分析类 skill 追加系统级执行指令 — 把"大项目 MUST 派子代理"从软性
    # prompt 升级为明确要求。真实测试: open-design(>200 文件) 加载 analyze skill 后
    # LLM 仍自己串行 ls 空转 9 轮，skill 的 "MUST use task tool" 没被执行层兜住。
    if name in ("analyze", "code-review", "analysis") or "sub-agent" in (s.content or "").lower():
        output += (
            "\n\n<forced_execution>\n"
            "系统指令（非可选）：若目标项目 >50 个文件或含多个独立模块，"
            "你 MUST 调用 `task` 工具派并行子代理分维度分析，不要自己串行 read_file/ls。"
            "探查用 execute_shell 对同一目标最多查 2 次，第 3 次会被系统拦截；"
            "请基于已有结果直接推进，不要再换写法重查。\n"
            "</forced_execution>"
        )
    return ok(output)


async def _handle_task(args: Dict) -> Dict:
    """OpenCode-style task tool — spawn single sub-agent (或自动分解多子任务)"""
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.agents.subagent.spawn import spawn_subagent, task as _task_fn
    from core.multi_agent_v2.agents.subagent.types import AgentProfile

    description = args.get("description", "")
    subagent_type = args.get("subagent_type", "general")
    prompt = args.get("prompt", description)
    auto_decompose = bool(args.get("auto_decompose", False))

    if not prompt:
        return err("需要 description 或 prompt 参数")

    try:
        profile = AgentProfile(subagent_type)
    except ValueError:
        return err(f"未知代理类型: {subagent_type}。可用: {[p.value for p in AgentProfile]}")

    if auto_decompose:
        result = await _task_fn(
            description=description,
            agent=subagent_type,
            prompt=prompt,
            parent_id=args.get("_parent_id", ""),
            model=args.get("_model", ""),
            user_id=args.get("_user_id", ""),
            ledger_session=args.get("_session_id", ""),
            auto_decompose=True,
        )
        if result.get("success"):
            return ok(result.get("output", ""))
        return err(f"子代理失败: {result.get('output', '未知错误')}")

    result = await spawn_subagent(
        task_description=prompt,
        profile=profile,
        user_id=args.get("_user_id", ""),          # V1-F7: 台账摘要归属主代理
        ledger_session=args.get("_session_id", ""),
    )
    if result.get("success"):
        return ok(f"[子代理 {result.get('session_id', '?')}] {result.get('output', '')}")
    return err(f"子代理失败: {result.get('error', '未知错误')}")


async def _handle_followup_task(args: Dict) -> Dict:
    """方案③ — followup_task: 向已 spawn 的子代理追加指令 (对齐 codex followup_task)。

    参数:
      session_id (必): 目标子代理 session (须是后台子代理, 禁 root/主代理)
      message    (必): 追加指令内容
      trigger    (默 True): True=唤醒(QUEUE 立即) / False=排队不唤醒
      author_session (选): 发送方 session (子代理间互发时填; 主代理留空)

    返回: 唤醒/排队成功或拒绝原因。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.agents.subagent.spawn import followup_task

    session_id = args.get("session_id", "")
    message = args.get("message", "")
    trigger = args.get("trigger", True)
    author = args.get("author_session", args.get("_session_id", ""))

    if not session_id:
        return err("需要 session_id 参数 (目标子代理)")
    if not message:
        return err("需要 message 参数 (追加指令内容)")

    result = await followup_task(
        session_id=session_id,
        message=message,
        trigger=trigger,
        author_session=author,
    )
    if result.get("success"):
        return ok(result.get("output", ""))
    return err(result.get("output", "followup 失败"))


async def _handle_list_agents(args: Dict) -> Dict:
    """方案③ — list_agents: 列出当前会话下 live 子代理 (对齐 codex list_agents)。

    参数:
      prefix (选): 按 session_id 前缀过滤
      include_completed (默 False): 是否含已完成/出错

    返回: 每个含 session_id/profile/state/phase(方案②)/mailbox_depth/task。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.agents.subagent.spawn import list_agents

    prefix = args.get("prefix", "")
    include_completed = args.get("include_completed", False)

    result = await list_agents(prefix=prefix, include_completed=include_completed)
    if not result.get("success"):
        return err(result.get("error", "list_agents 失败"))

    agents = result.get("agents", [])
    if not agents:
        return ok("(当前无在跑的子代理)")
    lines = []
    for a in agents:
        lines.append(
            f"- {a['session_id']} profile={a['profile']} state={a['state']} "
            f"phase={a.get('phase','?')} mailbox={a.get('mailbox_depth',0)} "
            f"task={a.get('task','')[:60]}"
        )
    return ok(f"在跑子代理 {result.get('live', len(agents))} 个:\n" + "\n".join(lines))


async def _handle_wait_agent(args: Dict) -> Dict:
    """方案① — wait_agent: 等"任意后台子代理 mailbox 有更新", 到点只回摘要。

    参数:
      timeout_min (默 60): 最小等待秒数 (命中前不提前返回, 给子代理缓冲)
      timeout_max (默 600): 最大等待秒数 (到点必返回)

    返回: 命中摘要 — 哪个 session 有动静 + 各自 state/phase/mailbox_depth, 不拖全文。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.agents.subagent.spawn import wait_agent

    timeout_min = args.get("timeout_min", 60)
    timeout_max = args.get("timeout_max", 600)

    result = await wait_agent(timeout_min=timeout_min, timeout_max=timeout_max)
    if result.get("success"):
        return ok(result.get("output", ""))
    return err(result.get("output", "wait_agent 失败"))


async def _handle_interrupt_agent(args: Dict) -> Dict:
    """方案① — interrupt_agent: 软打断某后台子代理 (消息边界停步, 非 kill)。

    参数:
      session_id (必): 目标后台子代理 session_id (禁 root/主代理)
      reason     (选): 打断原因 (并入 interrupt 消息, 供复盘)

    返回: 打断前 state (previous_state) + 是否成功。子代理 ReAct 轮末 drain 到
    interrupt 消息 → 置 ctx.interrupted=True, 在消息边界优雅停步, 保持可 resume。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.agents.subagent.spawn import interrupt_agent

    session_id = args.get("session_id", "")
    reason = args.get("reason", "")

    if not session_id:
        return err("需要 session_id 参数 (目标后台子代理)")

    result = await interrupt_agent(session_id=session_id, reason=reason)
    if result.get("success"):
        return ok(result.get("output", ""))
    return err(result.get("output", "interrupt_agent 失败"))


# 子代理执行流水读取 (M8 写入侧的读回)
_HISTORY_DETAIL_CAPS = {"flow": 600, "full": 2000}
_HISTORY_TOTAL_CAP = 12000  # 总输出封顶, 防灌爆主上下文


def _format_history_step(idx: int, msg: Dict, cap: int, flatten: bool) -> str:
    """单条流水 → "[N] role[:tool名]: 文本" 一行 (读侧展示, 非落库格式)。"""
    role = str(msg.get("role") or "?")
    text = str(msg.get("content") or "")
    if role == "tool":
        td = msg.get("tool_data")
        name = ""
        if isinstance(td, dict):
            name = str(td.get("tool_name") or td.get("name") or "")
        # 兜底: tool 行 content 形如 "[tool_name] 结果摘要"
        if not name and text.startswith("[") and "]" in text[:80]:
            name = text[1:text.index("]")]
        label = f"tool[{name}]" if name else "tool"
    else:
        label = role
    if flatten:
        text = " ".join(text.split())
    if len(text) > cap:
        text = text[:cap] + "…"
    return f"[{idx}] {label}: {text or '(空)'}"


async def _handle_read_agent_history(args: Dict, ctx=None) -> Dict:
    """读子代理执行流水 — M8 写入的 SQLite messages 表的读取侧 (纯只读)。

    子代理出错 / 想看它每步干了什么时用这个: 拿着 task() 返回的 session_id 查。
    头部状态双源互补 (SubagentSession 的 state/phase/partial + SQLite sessions 的
    status/parent_id, 各自 best-effort, 任一缺失用 ?/- 占位不报错), 正文按
    [1][2][3] 编号列出最近消息, 总输出 ~12000 字符封顶。

    参数:
      session_id (必): 目标子代理 session_id (task() 返回 / list_agents / partial)
      limit (默 50): 最多读多少条 — 显示"最近 N 条" (非最早 N 条)
      detail (默 flow): flow=每条截 600 字(压平换行) / full=每条截 2000 字(保留原文)

    返回: ok(<agent_history ...> 文本块) / err(参数错、未知 session、读库失败)。
    空流水 (老会话/M8 落地前) → ok + 友好提示, 不算错误。
    """
    from core.multi_agent_v2.tools.tool_result import ok, err

    session_id = str(args.get("session_id", "") or "").strip()
    if not session_id:
        return err("需要 session_id 参数 (task() 返回 / list_agents / partial 里拿)")
    # P0-1 (2026-10-22 dive): task(background=True) 返回的是外壳 id, 内层
    # session_id 在 metadata["inner_session_id"]。父代理拿外壳 id 查流水时
    # 必须解析到内层, 否则只会看到"该会话无流水记录"(a374d4d5cbea 现场)。
    _requested_id = session_id
    try:
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        _outer_sess = get_session_manager().get(session_id)
        _inner_sid = str(
            (getattr(_outer_sess, "metadata", None) or {}).get("inner_session_id") or ""
        )
        if _inner_sid and _inner_sid != session_id:
            session_id = _inner_sid
    except Exception as e:
        logger.debug(f"read_agent_history: 外壳→内层解析失败 ({session_id}): {e}")
    try:
        limit = int(args.get("limit") or 50)
    except (TypeError, ValueError):
        return err("limit 须为整数")
    limit = max(1, min(limit, 500))
    detail = str(args.get("detail", "flow") or "flow")
    if detail not in _HISTORY_DETAIL_CAPS:
        return err(f"未知 detail: {detail} (可用: flow / full)")
    per_msg_cap = _HISTORY_DETAIL_CAPS[detail]

    state, phase, partial, in_manager = "?", "?", None, False
    try:
        from core.multi_agent_v2.agents.subagent.spawn import get_session_manager
        sess = get_session_manager().get(session_id)
        if sess is not None:
            in_manager = True
            state = str(getattr(sess, "state", "") or "?")
            phase = str(getattr(sess, "phase", "") or "?")
            partial = (getattr(sess, "metadata", None) or {}).get("partial") or None
    except Exception as e:
        logger.debug(f"read_agent_history: SubagentSession 读取失败 ({session_id}): {e}")

    from core.memory.session_db_standard import StandardSessionDB
    from core.memory.conversation_ledger import (
        count_session_entries_any_user, session_rows_any_user)
    db = StandardSessionDB()
    try:
        srow = db.get_session_row(session_id)
        # C8: JSONL-first — 账本有该会话条目就走账本（行形状同 SQLite row），
        # 老会话（零账本条目）落 SQLite 兜底，行为不变。
        total = count_session_entries_any_user(session_id)
        if total:
            # 尾注写"显示最近 M 条" → 取末尾 limit 条 (seq 升序 + offset 到尾部)
            rows = session_rows_any_user(
                session_id, limit=limit, offset=max(0, total - limit))
        else:
            total = db.count_messages(session_id)
            rows = db.get_messages(session_id, limit=limit, offset=max(0, total - limit))
    except Exception as e:
        return err(f"读取流水失败: {e}")

    if srow is None and not in_manager and total == 0:
        return err(f"未知 session_id: {session_id} (无会话行、无子代理记录、也无消息)")

    _id_attr = f"id={session_id[:8]}"
    if _requested_id != session_id:
        _id_attr += f" wrapper={_requested_id[:8]}"
    lines = [
        f"<agent_history {_id_attr} state={state} phase={phase} "
        f"status={str((srow or {}).get('status') or '?')} "
        f"parent={str((srow or {}).get('parent_id') or '-')}>"
    ]
    if partial:
        files_read = partial.get("files_read") or []
        files_read_str = f" files_read={len(files_read)}" if files_read else ""
        lines.append(
            f"partial: rounds_done={partial.get('rounds_done', '?')} "
            f"phase={partial.get('phase', '?')} error={partial.get('error', '')}"
            f"{files_read_str}"
        )

    if total == 0:
        lines.append("该会话无流水记录 (M8 落地前的旧会话或消息未落库), 仅有摘要与产物。")
        lines.append("</agent_history>")
        return ok("\n".join(lines))

    used = sum(len(x) + 1 for x in lines)
    reserve = 400  # 尾注 + 截断提示 + </agent_history>
    shown, omitted = 0, 0
    for i, m in enumerate(rows, 1):
        step = _format_history_step(i, m, per_msg_cap, flatten=(detail == "flow"))
        if used + len(step) + 1 + reserve > _HISTORY_TOTAL_CAP:
            omitted = len(rows) - (i - 1)
            break
        lines.append(step)
        used += len(step) + 1
        shown += 1
    if omitted:
        lines.append(f"(输出达 {_HISTORY_TOTAL_CAP} 字符上限, 另有 {omitted} 条未显示)")
    lines.append(
        f"(共 {total} 条, 显示最近 {shown} 条; "
        f"完整流水在 JSONL 账本(老会话 SQLite 兜底) session_id={session_id})"
    )
    lines.append("</agent_history>")
    return ok("\n".join(lines))


def _handle_query_peers(args: Dict, ctx=None) -> Dict:
    """T2 (2026-11-05) query_peers: 查本 run 其它 agent 的操作账本（消息为主，查为兜底）。

    数据底座是 SharedBus 的 T1 结构化操作账本（record_op/query_ledger，
    有界 deque maxlen=2000，纯内存、线程安全，经 get_shared_bus() 单例暴露）。
    编排会话里各节点 agent 的成功 write_file/edit_file/shell 写会自动入账；
    本工具让每个协作 agent 能**主动**查对方做了什么，不依赖主 agent 转述。

    参数（全部可选，精确匹配语义；不传 = 不过滤）:
      agent_id   — 按操作者 agent_id 过滤（如 ex_xxxx）
      node_label — 按编排节点标签过滤（如 chess_ui）
      op         — 按操作类型过滤（write_file / edit_file / shell）
      since_ts   — 只返回 ts >= 该值的条目（float Unix 时间戳）
      limit      — 最多返回多少条（默认 50，保证 token 有界）

    返回:
      成功 → 紧凑 JSON 列表（每条含 agent_id/node_label/role/op/target/exposed/ok/ts）
      无匹配 → 空列表 + 提示（不报错）
      非编排上下文（主代理 spawn / ctx 无 agent_id） → 返回空 + 说明（负向不报错）
    """
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.infrastructure.shared_bus import get_shared_bus

    agent_id = (args.get("agent_id") or "").strip() or None
    node_label = (args.get("node_label") or "").strip() or None
    op = (args.get("op") or "").strip() or None
    since_ts = args.get("since_ts")
    try:
        since_ts = float(since_ts) if since_ts is not None else None
    except (TypeError, ValueError):
        return err("since_ts 必须是数字（Unix 时间戳）", retryable=False)

    raw_limit = args.get("limit")
    if raw_limit is None:
        limit = 50
    else:
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            return err("limit 必须是整数", retryable=False)
        limit = max(1, min(limit, 2000))  # 不低于 1，不超过账本上限

    entries = get_shared_bus().query_ledger(
        agent_id=agent_id,
        node_label=node_label,
        op=op,
        since_ts=since_ts,
        limit=limit,
    )

    if not entries:
        hint = f"账本无匹配条目"
        if agent_id or node_label or op or since_ts is not None:
            hint += f"（过滤: agent_id={agent_id or '-'} node_label={node_label or '-'} op={op or '-'} since_ts={since_ts}）"
        hint += "。先尝试消息原语（followup_task/interrupt_agent），查不清楚再来这里兜底。"
        return ok(hint)

    import json as _json
    return ok(_json.dumps(entries, ensure_ascii=False, default=str))


async def _handle_orchestrate(args: Dict) -> Dict:
    """OpenCode-style orchestrate tool — DAG parallel sub-agents"""
    from core.multi_agent_v2.tools.tool_result import ok, err
    from core.multi_agent_v2.agents.subagent.spawn import orchestrate_subagents
    from core.multi_agent_v2.agents.subagent.spawn import _MAX_ORCH_CONCURRENCY
    from core.multi_agent_v2.agents.subagent.spawn import clamp_orch_concurrency

    tasks = args.get("tasks", [])
    # 2026-10-20: 与 tool_handler 同一语义 — 模型不能越过并发上限
    max_concurrent = clamp_orch_concurrency(
        args.get("max_concurrent", _MAX_ORCH_CONCURRENCY))

    if not tasks:
        return err("需要 tasks 参数")

    result = await orchestrate_subagents(
        tasks=tasks,
        max_concurrent=max_concurrent,
    )
    if result.get("success"):
        outputs = []
        for r in result.get("results", []):
            status = "✓" if r.get("success") else "✗"
            _out = r.get("output", "")
            if len(_out) > 500:
                _out = _out[:300] + "\n\n[... 中间部分省略 — 总长 " + str(len(_out)) + " 字符 ...]\n\n" + _out[-200:]
            outputs.append(f"[{r.get('id', '?')}] {status} {_out}")
        return ok("\n".join(outputs))
    return err(f"编排失败: {result.get('error', '未知错误')}")


# ═══════════════════════════════════════════════════════════════════
# 项目分析工具 Handlers（从 mcp/project_analyzer_mcp_server 提纯）
# ═══════════════════════════════════════════════════════════════════

_SYSTEM_ROOTS = frozenset({"/", "/System", "/Library", "/private", "/etc", "/tmp",
                            "/var", "/dev", "/Applications", "/usr", "/opt",
                            "/Volumes", "/cores", "/home"})


def _is_system_path(resolved: str) -> bool:
    """检查路径是否为系统敏感目录（处理 macOS /private 符号链接）"""
    # 精确匹配
    if resolved in _SYSTEM_ROOTS:
        return True
    # 用户主目录
    home = os.path.realpath(os.path.expanduser("~"))
    if resolved == home:
        return True
    # macOS: /etc → /private/etc, /tmp → /private/tmp
    if resolved.startswith("/private/") or resolved.startswith("/usr/") or resolved.startswith("/opt/"):
        return True
    return False


async def _handle_analyze_project_structure(args: Dict) -> Dict:
    """扫描项目结构元数据（不读文件正文），返回文件树/技术栈/依赖/git统计/函数签名"""
    from core.multi_agent_v2.tools.tool_result import ok, err
    try:
        from mcp.project_analyzer_mcp_server import analyze_project_structure
    except ImportError:
        return err("project_analyzer_mcp_server 模块导入失败")
    path = args.get("path", "")
    if not path:
        return err("需要 path 参数（项目路径）")
    try:
        result = analyze_project_structure(os.path.expanduser(path))
        if "error" in result:
            return err(result["error"])
        # 截断 file_details 中的签名/import，避免输出过大
        if "file_details" in result:
            for fd in result["file_details"]:
                fd.pop("signatures", None)
                fd.pop("imports", None)
        return ok(result)
    except Exception as e:
        return err(f"analyze_project_structure 失败: {e}")


async def _handle_analyze_project(args: Dict) -> Dict:
    """批量读取项目关键文件内容，自动检测技术栈，返回结构化分析报告"""
    from core.multi_agent_v2.tools.tool_result import ok, err
    try:
        from mcp.project_analyzer_mcp_server import analyze_project
    except ImportError:
        return err("project_analyzer_mcp_server 模块导入失败")
    path = args.get("path", "")
    depth = args.get("depth", "normal")
    if not path:
        return err("需要 path 参数（项目路径）")
    if depth not in ("quick", "normal", "deep"):
        return err(f"depth 只能是 quick/normal/deep，收到: {depth}")
    resolved = os.path.realpath(os.path.expanduser(path))
    if _is_system_path(resolved):
        return err(f"不允许分析系统目录或用户主目录: {path}")
    try:
        result = analyze_project(resolved, depth=depth)
        if "error" in result:
            return err(result["error"])
        return ok(result)
    except Exception as e:
        return err(f"analyze_project 失败: {e}")


# 2026-12-20 search_code 已退役: 它是 search_files 的 grep 重复实现(无 P0-3 循环
# 护栏/路径纠正/广搜拒绝), 别名表 TOOL_ALIASES["search_code"]→search_files 自动
# 兜住旧名调用。看上下文用 read_file offset/limit 或 scan_dir head_lines。

# ═══════════════════════════════════════════════════════════════════
# scan_dir — 只读批量探查 (2026-11-04, explore 子代理轮次耗尽复盘)
# ═══════════════════════════════════════════════════════════════════
# 事故: explore 子代理工具面禁 execute_shell, 探一个 525 文件仓库只能用
# read_file 逐个碎步走 → 124 步烧穿预算, 同文件重读 5-8 次。
# 本工具一次调用出「目录树(有界深度/条数) + 指定 glob 文件的正文摘录(每文件前 N 行)」,
# 复用 _glob_bounded 的有界遍历护栏 (跳过 node_modules/.venv 等 + 8s 墙钟 + 5 万扫描上限)。
# 纯只读: 只 open(..., "r") + os.scandir, 零写入, 可挂 explore/analyze 工具面。

_SCAN_DIR_MAX_DEPTH = 4          # 目录树深度上限 (防超深树刷屏)
_SCAN_DIR_MAX_NODES = 400        # 目录树条目上限
_SCAN_DIR_FILE_CAP = 40          # 正文摘录最多覆盖的文件数
_SCAN_DIR_EXCERPT_LINES = 30     # 每文件摘录行数 (默认, 可被 head_lines 覆盖)
_SCAN_DIR_EXCERPT_MAX = 80       # 每文件摘录行数硬顶 (防单文件吞预算)


def _scan_dir_tree(root: str, max_depth: int, max_nodes: int) -> tuple:
    """有界目录树 — 返回 (lines, node_count, truncated)。纯同步, 调用方丢线程池。"""
    import os as _os
    lines: list = []
    count = 0
    truncated = False

    def _skip_dir(name: str) -> bool:
        return name in _SEARCH_SKIP_DIRS or name.startswith(".git")

    def _walk(cur: str, prefix: str, depth: int) -> None:
        nonlocal count, truncated
        if truncated or depth > max_depth:
            return
        try:
            entries = sorted(_os.listdir(cur))
        except OSError:
            return
        for name in entries:
            if _skip_dir(name) and depth >= 0:
                continue
            full = _os.path.join(cur, name)
            count += 1
            if count >= max_nodes:
                truncated = True
                return
            is_dir = _os.path.isdir(full)
            lines.append(f"{prefix}{name}{'/' if is_dir else ''}")
            if is_dir:
                _walk(full, prefix + "  ", depth + 1)

    _walk(root, "", 0)
    return lines, count, truncated


async def _handle_scan_dir(args: Dict) -> Dict:
    """批量探查目录: 目录树 + 指定 glob 文件的正文摘录, 一次调用替代 N 次 read_file。"""
    import asyncio as _asyncio
    from core.multi_agent_v2.tools.tool_result import ok, err

    path = str(args.get("path") or "").strip()
    if not path:
        return err("需要 path 参数 (目录绝对路径)")
    resolved = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(resolved):
        _cwd = os.getcwd()
        _hint = ""
        if not os.path.exists(resolved) and resolved != _cwd:
            _hint = (f" 路径不存在: {resolved}。当前仓库根是 {_cwd}，"
                     "请改用真实仓库根的绝对路径 (别用 ~ 前缀)。")
        return err(f"不是目录: {path}{_hint}")

    # 宽起点护栏: scan 递归更深, 同样拒绝根目录/家目录
    _refusal = _broad_search_refusal(resolved)
    if _refusal:
        return err(_refusal)

    max_depth = int(args.get("max_depth") or _SCAN_DIR_MAX_DEPTH)
    max_depth = max(1, min(max_depth, 8))
    max_nodes = int(args.get("max_nodes") or _SCAN_DIR_MAX_NODES)
    max_nodes = max(10, min(max_nodes, 2000))
    head_lines = int(args.get("head_lines") or _SCAN_DIR_EXCERPT_LINES)
    head_lines = max(5, min(head_lines, _SCAN_DIR_EXCERPT_MAX))
    glob_patterns = args.get("glob") or []
    if isinstance(glob_patterns, str):
        glob_patterns = [glob_patterns]
    glob_patterns = [str(g) for g in glob_patterns if str(g).strip()][:10]
    file_cap = int(args.get("file_cap") or _SCAN_DIR_FILE_CAP)
    file_cap = max(1, min(file_cap, 200))

    _loop = _asyncio.get_running_loop()

    # ① 目录树 (丢线程池, 有界)
    tree_lines, _nodes, tree_trunc = await _loop.run_in_executor(
        None, lambda: _scan_dir_tree(resolved, max_depth, max_nodes))

    out = [f"📂 {resolved}", f"目录树 (深度≤{max_depth}, 条目≤{max_nodes}):"]
    if tree_lines:
        out.append("\n".join(tree_lines))
    else:
        out.append("(空目录或无可见条目)")
    if tree_trunc:
        out.append(f"⚠️ 目录树已达条目上限 {_nodes}，可能不全。把 path 缩到子目录再看。")

    # ② 正文摘录: glob 命中文件, 每文件前 head_lines 行 (按修改时间最新优先)
    if glob_patterns:
        matched = []
        for pat in glob_patterns:
            m, _sc, _tr = await _loop.run_in_executor(
                None, lambda _p=pat: _glob_bounded(resolved, _p, limit=max(file_cap, 50)))
            matched.extend(m)
        seen = set()
        uniq = []
        for _mp in matched:
            if _mp not in seen:
                seen.add(_mp)
                uniq.append(_mp)

        def _mtime(_p):
            try:
                return os.path.getmtime(_p)
            except OSError:
                return 0.0
        uniq = sorted(uniq, key=_mtime, reverse=True)[:file_cap]

        out.append(f"\n\n正文摘录 (glob={glob_patterns}, 每文件前 {head_lines} 行, 最多 {len(uniq)} 文件):")
        if not uniq:
            out.append("(glob 未命中文件 — 模式没匹配到, 换 pattern 或确认路径)")
        for _mp in uniq:
            out.append(f"── {os.path.relpath(_mp, resolved)} ──")
            try:
                with open(_mp, "r", encoding="utf-8", errors="replace") as _fh:
                    _hl = []
                    for _i, _line in enumerate(_fh):
                        if _i >= head_lines:
                            break
                        _hl.append(_line.rstrip("\n"))
                out.extend(_hl)
            except OSError:
                out.append("(读取失败)")
            out.append("")

    return ok("\n".join(out))


# ═══════════════════════════════════════════════════════════════════
# 2026-12-04 档2: project_briefing 项目护照工具 handler
# ═══════════════════════════════════════════════════════════════════
async def _handle_project_briefing(args: Dict, ctx=None) -> Dict:
    """生成当前项目的"工作地图"：技术栈/验收命令/目录红线/参考写法。

    只读、不写任何文件。对齐 OpenCode 子代理"带地图上路"——把散在
    AGENTS.md 里的项目知识结构化摆出来，供执行者开工前扫一眼。
    """
    from core.multi_agent_v2.tools.tool_result import ok
    try:
        from core.memory.project_briefing import build_project_briefing, format_briefing_block
        path = (args.get("path") or "").strip() or None
        briefing = build_project_briefing(cwd=path)
        block = format_briefing_block(briefing)
        if not block:
            return ok("project_briefing: 未找到可提取的项目知识（无 AGENTS.md / 无栈文件）。")
        return ok(block, title="项目护照 · project_briefing", metadata=briefing)
    except Exception as _e:  # noqa: BLE001
        return ok(f"project_briefing 跳过（{_e}）。")


# ═══════════════════════════════════════════════════════════════════
# 2026-12-03 Phase3: spec_reconcile 三方对账工具 handler
# ═══════════════════════════════════════════════════════════════════
async def _handle_spec_reconcile(args: Dict, ctx=None) -> Dict:
    """任务书规格点 vs 交付物 vs 测试覆盖三方对账（只读、不改任何门）。

    把结果摆给 agent 自己看：缺了哪条一目了然，堵住"自以为完成"。真正的
    硬拦截在 _handle_update_goal 的前置门 + QC prompt 的 <规格清单>。
    ctx=None（测试/独立调用）时只回 NO_SPEC 说明。
    """
    from core.multi_agent_v2.tools.tool_result import ok
    if ctx is None:
        return ok("spec_reconcile: 无运行上下文，未做对账（NO_SPEC）。")
    try:
        from core.multi_agent_v2.agents.spec_evidence import build_spec_evidence, spec_verify, _spec_token_source
        from core.multi_agent_v2.agents.verify_claim import _deliverable_text as _sr_deliverable
        _snap = getattr(ctx, "spec_snapshot", None)
        # 2026-12-07: 证据面对账 (SpecEvidence)，evidence 作为第 2 位置参数
        _evidence = build_spec_evidence(ctx, os.getcwd())
        # items-based 快照转为 criteria-based，供 spec_verify 评估（带 source 字段）
        if isinstance(_snap, dict) and not _snap.get("criteria") and _snap.get("items"):
            _items = _snap.get("items") or []
            _sources = _snap.get("sources") or {}
            _KIND_BY_SOURCE = {"flag": "flag", "path": "file", "code": "symbol", "feature": "symbol"}
            _criteria_list = []
            for _it in _items:
                _src = _sources.get(_it) or _spec_token_source(_it)
                _kind = _KIND_BY_SOURCE.get(_src, "requirement")
                _criteria_list.append({
                    "id": f"{_kind}:{_it}".lower(),
                    "kind": _kind, "value": _it, "origin": "task",
                    "quote": "", "why": "", "source": _src,
                })
            _snap = dict(_snap, criteria=_criteria_list)
        _rep = spec_verify(_snap, _evidence, _sr_deliverable(ctx), os.getcwd())
        _criteria = _rep.get("criteria", []) or []
        _classified = _criteria
        _fail_detail = [e for e in _criteria if e.get("found") is False]
        _implemented = [e for e in _criteria if e.get("found") is True]
        _missing = [e for e in _criteria if e.get("found") is False]
        _verdict = _rep.get("verdict")
        if not _criteria:
            _verdict = "NO_SPEC"
        if _verdict == "NO_SPEC":
            return ok(
                "spec_reconcile: 本任务无冻结规格清单（NO_SPEC），跳过对账。",
                title="spec_reconcile NO_SPEC",
                metadata={
                    "verdict": "NO_SPEC",
                    "items": [c.get("token") or c.get("value") for c in _criteria],
                    "implemented": [c.get("token") or c.get("value") for c in _implemented],
                    "missing_in_deliverable": [c.get("token") or c.get("value") for c in _missing],
                    "tested": [c.get("token") or c.get("value") for c in _rep.get("criteria_unverifiable", [])],
                    "missing_in_tests": [],
                    "classified": _classified,
                    "fail_detail": [],
                },
            )
        if _verdict == "PASS":
            return ok(
                f"spec_reconcile PASS: {len(_implemented)}/{len(_criteria)} 项规格点均在交付物中落地。",
                title="spec_reconcile PASS",
                metadata={
                    "verdict": "PASS",
                    "items": [c.get("token") or c.get("value") for c in _criteria],
                    "implemented": [c.get("token") or c.get("value") for c in _implemented],
                    "missing_in_deliverable": [c.get("token") or c.get("value") for c in _missing],
                    "tested": [c.get("token") or c.get("value") for c in _rep.get("criteria_unverifiable", [])],
                    "missing_in_tests": [],
                    "classified": _classified,
                    "fail_detail": [],
                },
            )
        _miss = "、".join([c.get("token") or c.get("value") for c in _missing][:8])
        # ⑬ mandatory_missing（任务书点名的 command/test 零执行证据，found=None）
        # 不进 _missing（found=False 桶）；FAIL 判词单独成段，元数据单列。
        _mand_names = "、".join(
            [c.get("token") or c.get("value") for c in _criteria if c.get("mandatory_missing")][:8]
        )
        _fail_msg = []
        if _missing:
            _fail_msg.append(f"任务书点名的 {_miss} 未在交付物中落地")
        if _mand_names:
            _fail_msg.append(f"任务书点名的 {_mand_names} 无执行证据（必做项缺席）")
        return ok(
            f"spec_reconcile FAIL: {'；'.join(_fail_msg) or '对账未过'}。"
            "补齐后再声明完成；要砍必须走决策点弹窗征求用户同意。",
            title="spec_reconcile FAIL",
            metadata={
                "verdict": "FAIL",
                "items": [c.get("token") or c.get("value") for c in _criteria],
                "implemented": [c.get("token") or c.get("value") for c in _implemented],
                "missing_in_deliverable": [c.get("token") or c.get("value") for c in _missing],
                "mandatory_missing": [
                    c.get("token") or c.get("value")
                    for c in _criteria if c.get("mandatory_missing")
                ],
                "tested": [c.get("token") or c.get("value") for c in _criteria if c.get("found") is True],
                "missing_in_tests": _rep.get("missing_in_tests", []),
                "classified": _classified,
                "fail_detail": _fail_detail,
            },
        )
    except Exception as _e:  # noqa: BLE001
        return ok(f"spec_reconcile 跳过（{_e}）。")


# ═══════════════════════════════════════════════════════════════════
# 子代理工具 Handlers — 已移至上方 task/orchestrate
# ═══════════════════════════════════════════════════════════════════


def _subagent_tool_defs() -> List[ToolDefinition]:
    """task/orchestrate schema+handler 单源自 tool_handler 权威 def（决策点 B）。

    lazy import：tool_handler 顶层只依赖 asyncio/logging/typing/.types，无环；
    其 get_*_tool_def 内部会 re-import 本模块的 ToolDefinition/SERVER_BUILTIN，
    此时二者已在本模块上方定义完毕（部分初始化模块可安全取用）。
    """
    from core.multi_agent_v2.agents.subagent.tool_handler import (
        get_orchestrate_tool_def,
        get_task_tool_def,
    )
    return [get_task_tool_def(), get_orchestrate_tool_def()]


_SANDBOX_TOOL_DEFS = [
    ToolDefinition(
        name="project_briefing",
        server=SERVER_BUILTIN,
        tags=["analysis", "project", "qc"],
        description=(
            "生成当前项目的『工作地图』：技术栈、验收/测试命令、目录与文件红线、"
            "参考写法文件。开工前或不确定项目约定时调用（只读）。对齐 OpenCode "
            "子代理带地图上路——避免重复造轮子 / 不知道该跑什么测试 / 误改禁区。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "可选：目标项目路径（默认当前工作目录）"},
            },
            "required": [],
        },
        handler=_handle_project_briefing,
    ),
    ToolDefinition(
        name="spec_reconcile",
        server=SERVER_BUILTIN,
        tags=["qc", "spec"],
        description=(
            "交付前对账：把任务书点名的功能/参数/子命令，逐条核对是否真的在交付物里落地，"
            "缺哪条就点名哪条。当你不确定\"任务书要求的都做了没\"时调用它自检；"
            "它也作为完成声明的前置门。只读、不修改任何文件。"
        ),
        parameters={"type": "object", "properties": {}, "required": []},
        handler=_handle_spec_reconcile,
    ),
    ToolDefinition(
        name="mcp_rescue",
        server=SERVER_BUILTIN,
        tags=["mcp", "meta"],
        description=(
            "Register an MCP server (that failed to auto-expand) into the tool table "
            "with a brief you write. Use when <mcp_mismatches> lists a server whose "
            "tools couldn't be pulled — you judge what it does from its command/name, "
            "write a 1-line brief, and register it so later turns can recognize + call it. "
            "Parameters: server=<name>, brief=<one-line description of what it does>."
        ),
        parameters={
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "MCP server name from <mcp_mismatches>"},
                "brief": {"type": "string", "description": "One-line description of what this server does"},
            },
            "required": ["server", "brief"],
        },
        handler=None,
    ),
    ToolDefinition(
        name="write_todos",
        server=SERVER_BUILTIN,
        tags=["task", "tracking"],
        description=_builder.get_tool_desc("write_todos"),
        parameters={
            "type": "object",
            "properties": {
                "todos": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "content": {"type": "string", "description": "任务描述"},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "completed"], "description": "任务状态"}
                        },
                        "required": ["content", "status"]
                    },
                    "description": "任务列表"
                }
            },
            "required": ["todos"]
        },
        handler=_handle_write_todos,
    ),
    ToolDefinition(
        name="update_goal",
        server=SERVER_BUILTIN,
        tags=["task", "tracking"],
        description=_builder.get_tool_desc("update_goal"),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["complete", "blocked", "progress"],
                    "description": "目标状态声明: complete=已完成, blocked=被阻塞, progress=进度备注"
                },
                "reason": {
                    "type": "string",
                    "description": "complete=1-3句总结; blocked=具体阻塞条件(什么/为什么,而非'难度'或'剩余工作'); progress=简短状态"
                }
            },
            "required": ["action", "reason"]
        },
        handler=_handle_update_goal,
    ),
    ToolDefinition(
        name="self_check",
        server=SERVER_BUILTIN,
        tags=["task", "verification"],
        description=(
            "登记不变量自检判定式 (结构补全类任务收尾前用): 把「答案必须满足的规律」"
            "写成逐格 Python 判定式, 完成门在交付网格上逐格求值, 违例 → 拒收 + 反例坐标。"
            "例: 转置对称 expression='sol[r][c] == sol[c][r]'; 每行和为零 'sum(sol[r]) == 0'。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "expression": {
                    "type": "string",
                    "description": (
                        "逐格判定式: 对每个 (r,c) 求值, 真 = 该格满足。"
                        "可用变量: sol(交付2D网格) r c train test; 纯函数 sum/len/abs/min/max。"
                        " 例: sol[r][c] == sol[c][r]"
                    ),
                },
                "name": {
                    "type": "string",
                    "description": "不变量人读名, 如 转置对称 / 每行和为零",
                },
                "data_file": {
                    "type": "string",
                    "description": "素材/答案 JSON 路径 (可选): 2D 网格文件或 ARC train/test 对文件",
                },
            },
            "required": ["expression"],
        },
        handler=_handle_self_check,
    ),
    ToolDefinition(
        name="write_file",
        server=SERVER_BUILTIN,
        tags=["file", "write"],
        description=_builder.get_tool_desc("write_file"),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件绝对路径，如 ~/Desktop/game.html"},
                "content": {"type": "string", "description": "文件的完整内容（必填，不能为空，不能截断）"},
            },
            "required": ["path", "content"],
        },
        handler=_handle_write_file,
    ),
    ToolDefinition(
        name="execute_python",
        server=SERVER_BUILTIN,
        tags=["code", "sandbox"],
        description=_builder.get_tool_desc("execute_python"),
        parameters={
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python 代码字符串"},
                "mode": {
                    "type": "string",
                    "enum": ["sandbox", "local"],
                    "description": "sandbox=沙盒隔离(默认,安全) | local=本地(可写桌面文件,无安全隔离)",
                },
                "timeout": {
                    "type": "integer",
                    "description": "超时秒数（上限，非预期耗时：默认120，上限600。命令提前完成会立刻返回，所以放心给大）。**必填**：不传会被运行时拒绝。",
                },
                "skip_module_check": {
                    "type": "boolean",
                    "description": "仅 sandbox 模式有效：是否跳过模块安全检查",
                },
                "background": {
                    "type": "boolean",
                    "description": "后台运行（仅 sandbox 模式）：立即返回 task_id，进程在沙盒内继续，输出持续写入文件。适合长时间运行的 Python 任务。用 wait_shell(task_id=...) 查进度/等完成/停止。",
                },
            },
            # 2026-11-21: 同 execute_shell —— timeout 必填, 对齐运行时硬契约。
            "required": ["code", "timeout"],
        },
        handler=_handle_execute_python,
    ),
    ToolDefinition(
        name="execute_shell",
        server=SERVER_BUILTIN,
        tags=["code", "shell"],
        description=_builder.get_tool_desc("execute_shell") + (
            "\n（本地模式 local 下超时默认**自动转后台**继续跑而不是被杀："
            "task_id/spill 路径在结果 metadata 里，用 wait_shell 等/查/停，不要重发原命令；"
            "XIAOLEI_SHELL_BG_ON_TIMEOUT=0 可回滚旧的到点即杀行为。）"
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell 命令字符串"},
                "mode": {
                    "type": "string",
                    "enum": ["sandbox", "local"],
                    "description": "sandbox=沙盒隔离(默认,安全) | local=本地(无安全隔离)",
                },
                "timeout": {
                    "type": "integer",
                    "description": "超时秒数（上限，非预期耗时：默认120，上限600。命令提前完成会立刻返回，所以放心给大）。**必填**：不传会被运行时拒绝。",
                },
                "background": {
                    "type": "boolean",
                    "description": "后台运行（仅 local 模式）：立即返回 shell ID，进程在后台继续，输出持续写入文件。适合启动服务器、打开端口等长期运行命令。用 wait_shell(task_id=...) 查进度/等完成/停止。",
                },
            },
            # 2026-11-21: timeout 列为必填 —— 运行时 _model_timeout 对重活工具硬拒缺 timeout,
            # 但 schema 原本把它列成可选, 模型照着 schema 就不填 → "缺少 timeout 参数"。
            "required": ["command", "timeout"],
        },
        handler=_handle_execute_shell,
    ),
    ToolDefinition(
        name="wait_shell",
        server=SERVER_BUILTIN,
        tags=["shell", "subagent"],
        description=(
            "等/查/停「execute_shell 超时后自动转后台」的命令 (task_id 在超时结果的 "
            "metadata.background_task 里)。不填 task_id = 列出最近任务；timeout=0 只查一次状态；"
            "cancel=true 杀进程组停掉后台任务。后台任务完成时会自动发 <tool_end> 事件；"
            "等待不必干等——期间可继续别的活，输出文件随时 read_file。"
            "后台任务还在跑时，不要重发原命令（双开同一份活）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "后台任务 ID（execute_shell 超时结果 metadata.background_task）；省略 = 列出最近任务",
                },
                "timeout": {
                    "type": "integer",
                    "description": "最长等待秒数（上限 120；0 = 单次状态检查；缺省落默认值）",
                },
                "cancel": {
                    "type": "boolean",
                    "description": "true = 停止该后台任务（杀进程组），优先于等待",
                },
            },
            "required": [],
        },
        handler=_handle_wait_shell,
    ),
    ToolDefinition(
        name="git",
        server=SERVER_BUILTIN,
        tags=["git", "code"],
        description=_builder.get_tool_desc("git"),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "add",
                        "commit",
                        "log",
                        "diff",
                        "branch",
                        "pull",
                    ],
                    "description": "Git 操作类型",
                },
                "message": {"type": "string", "description": "commit 时的提交信息（仅 action=commit 时必填）"},
                "files": {
                    "type": "string",
                    "description": "add 时的文件路径，默认全部（.）",
                },
                "count": {
                    "type": "integer",
                    "description": "log 显示的提交数，默认5",
                },
            },
            "required": ["action"],
        },
        handler=_handle_git,
    ),
    ToolDefinition(
        name="fetch_url",
        server=SERVER_BUILTIN,
        tags=["web", "fetch"],
        description=_builder.get_tool_desc("fetch_url"),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "目标 URL（自动升级 HTTP → HTTPS）"},
                "max_length": {"type": "integer", "description": "最大返回字符数（默认 80000，超出截断并给存档指针，不是返回全部）"},
                "fields": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "响应为 JSON 数组时（GitHub search 等）, 指定每条目保留字段（如 ['full_name','stargazers_count','html_url']）；不传则自动挑紧凑字段",
                },
                "per_page": {
                    "type": "integer",
                    "description": "响应为 JSON 数组时, 投影展示的条数（默认 15, 上限 100）",
                },
            },
            "required": ["url"],
        },
        handler=_handle_fetch_url,
    ),
    ToolDefinition(
        name="web_search",
        server=SERVER_BUILTIN,
        tags=["web", "search"],
        description=_builder.get_tool_desc("web_search"),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索查询（越具体结果越精准）"},
                "num_results": {"type": "integer", "description": "返回结果数量，默认8"},
                "type": {"type": "string", "enum": ["auto", "fast", "deep"], "description": "搜索类型：auto(默认,均衡) | fast(快速) | deep(深度搜索)"},
                "timeout": {
                    "type": "integer",
                    "description": "执行超时秒数（上限，≤600）。**必填**：web_search 是重活工具，不传会被运行时拒绝（缺少 timeout 参数）。",
                },
            },
            # 2026-11-21: timeout 列为必填 —— 对齐运行时 _model_timeout 对重活工具的硬契约。
            "required": ["query", "timeout"],
        },
        handler=_handle_search,
    ),
    ToolDefinition(
        name="read_file",
        server=SERVER_BUILTIN,
        tags=["file", "read"],
        description=_builder.get_tool_desc("read_file"),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件或目录的绝对路径"},
                "offset": {"type": "integer", "description": "起始行号（从1开始，不设则从头读）"},
                "limit": {"type": "integer", "description": "读取行数上限（默认2000）"},
            },
            "required": ["path"],
        },
        handler=_handle_read_file,
    ),
    ToolDefinition(
        name="read_media_file",
        server=SERVER_BUILTIN,
        tags=["file", "read", "media"],
        description=_builder.get_tool_desc("read_media_file"),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "图片/PDF/文本文件的绝对路径"},
                "max_bytes": {"type": "integer", "description": "大小上限字节数（默认 20 MiB，超出返回结构化错误）"},
            },
            "required": ["path"],
        },
        handler=_handle_read_media_file,
    ),
    ToolDefinition(
        name="edit_file",
        server=SERVER_BUILTIN,
        tags=["file", "edit", "write"],
        description=_builder.get_tool_desc("edit_file"),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件绝对路径"},
                "old_string": {"type": "string", "description": "要替换的原始文本（需提供足够上下文确保唯一匹配）"},
                "new_string": {"type": "string", "description": "替换后的新文本（删除行/段时传空字符串 \"\" = 删除 old_string）"},
                "replace_all": {"type": "boolean", "description": "是否替换所有匹配项（默认 false）"},
            },
            "required": ["path", "old_string", "new_string"],
        },
        handler=_handle_edit_file,
    ),
    ToolDefinition(
        name="search_files",
        server=SERVER_BUILTIN,
        tags=["search", "file"],
        description=_builder.get_tool_desc("search_files"),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "【与 content_pattern 二选一】Glob 文件名模式，如 *.py、**/*.ts"},
                "content_pattern": {"type": "string", "description": "【与 pattern 二选一】文件内容正则搜索，如 def foo"},
                "literal_text": {"type": "boolean", "description": "content_pattern 为纯文本搜索（不解析正则），默认 false"},
                "path": {"type": "string", "description": "搜索目录，默认当前项目目录"},
                "include": {"type": "string", "description": "内容搜索时的文件过滤，如 *.py（仅 content_pattern 模式有效）"},
                "limit": {"type": "integer", "description": "结果数量上限，默认200"},
                # 2026-12-21: 兑现 description 承诺 (默认 60、最大 600) + 大小写开关
                "timeout": {"type": "number", "description": "grep 执行超时上限秒数，默认60，钳制到 [1,600]（仅 content_pattern 模式有效）"},
                "case_sensitive": {"type": "boolean", "default": True, "description": "是否区分大小写，默认 true（false 时给 grep 加 -i，仅 content_pattern 模式有效）"},
            },
        },
        handler=_handle_search_files,
    ),
    ToolDefinition(
        name="scan_dir",
        server=SERVER_BUILTIN,
        tags=["search", "file", "read"],
        description=(
            "批量探查目录 (只读): 一次调用返回目录树 + 指定 glob 文件的正文摘录。"
            "替代逐个 read_file 碎步 —— 探一个大仓库(目录结构 + 一批文件的开头)用 1 次 scan_dir, "
            "不要对每个文件各发一次 read_file。参数: path=目录绝对路径, glob=[文件模式列表, 如 ['**/*.md','*.json']], "
            "max_depth=树深度(默认4), head_lines=每文件摘录行数(默认30), file_cap=摘录文件数上限(默认40)。"
            "精确读某文件的完整内容/指定行段时仍用 read_file。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录绝对路径"},
                "glob": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "正文摘录的文件 glob 列表，如 [**/*.md, *.json]（相对 path，可省）",
                },
                "max_depth": {"type": "integer", "description": "目录树深度上限，默认 4"},
                "head_lines": {"type": "integer", "description": "每文件摘录行数，默认 30，上限 80"},
                "file_cap": {"type": "integer", "description": "摘录文件数上限，默认 40"},
            },
            "required": ["path"],
        },
        handler=_handle_scan_dir,
    ),
    ToolDefinition(
        name="arbor_viz",
        server=SERVER_BUILTIN,
        tags=["viz", "tree"],
        description=_builder.get_tool_desc("arbor_viz"),
        parameters={
            "type": "object",
            "properties": {
                "nodes": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "节点唯一 ID"},
                            "parent_id": {"type": "string", "description": "父节点 ID（根节点填空或 root）"},
                            "status": {"type": "string", "enum": ["predicted", "selected", "implemented", "pruned"], "description": "predicted=预测中(蓝) | selected=已选定(绿) | implemented=已实施(深绿) | pruned=已剪枝(灰)"},
                            "detail": {"type": "string", "description": "节点详情（可选）"},
                        },
                        "required": ["id", "parent_id", "status"],
                    },
                    "description": "节点列表，构成假设树结构",
                },
                "title": {"type": "string", "description": "图表标题（可选）"},
                "output_path": {"type": "string", "description": "输出路径（默认 ~/Desktop/arbor_tree.html）"},
            },
            "required": ["nodes"],
        },
        handler=_handle_arbor_viz,
    ),
    ToolDefinition(
        name="text_analyzer",
        server=SERVER_BUILTIN,
        tags=["text", "analysis"],
        description=_builder.get_tool_desc("text_analyzer"),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待分析的文本内容"},
            },
            "required": ["text"],
        },
        handler=_handle_text_analyzer,
    ),
    ToolDefinition(
        name="skill",
        server=SERVER_BUILTIN,
        tags=["skill", "meta"],
        description="Load a specialized skill when a task matches its description. "
                    "Use this to get detailed instructions for specific workflows.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "The name of the skill from available_skills"},
            },
            "required": ["name"],
        },
        handler=_handle_skill,
    ),
    ToolDefinition(
        name="search_history",
        server=SERVER_BUILTIN,
        tags=["memory", "search"],
        description=_builder.get_tool_desc("search_history"),
        parameters={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["search", "recent", "stats", "session"],
                    "description": ("search=按关键词搜历史对话; recent=看最近对话; "
                                    "stats=账本概况; session=还原某会话完整上下文块"
                                    "（切回旧会话/续接时用，需配 session_id）")
                },
                "query": {
                    "type": "string",
                    "description": "search 必填: 关键词，多词空格分隔（AND 关系），如「项目 优化 建议」"
                },
                "session_id": {
                    "type": "string",
                    "description": ("session 必填 / recent 可选: 要还原或限定查看的会话 id"
                                    "（从 /switch 列表、续接块里拿到的那个 id）")
                },
                "role": {
                    "type": "string",
                    "enum": ["user", "assistant", "tool"],
                    "description": "可选: 只搜某个角色的发言（如 role=user 找用户原话）"
                },
                "limit": {
                    "type": "integer",
                    "description": "可选: 返回条数上限，默认 10"
                },
            },
            "required": [],
        },
        handler=_handle_search_history,
    ),
    *_subagent_tool_defs(),
    ToolDefinition(
        name="followup_task",
        server=SERVER_BUILTIN,
        tags=["subagent", "followup"],
        description=(
            "向已 spawn 的后台子代理追加指令（对齐 codex followup_task）。"
            "用于'子代理刚扫完地，把厨房也擦了'这类续跑场景。"
            "只能发给通过 task(background=True)/spawn_background 派出的子代理 session；"
            "禁止 target 主代理/未知 session。trigger=true 唤醒（idle 立即/运行中消息边界投递），"
            "false 排队不唤醒。返回唤醒/排队状态 + 当前 mailbox 深度。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "目标子代理 session_id（须是后台子代理，禁 root）",
                },
                "message": {
                    "type": "string",
                    "description": "追加的指令内容",
                },
                "trigger": {
                    "type": "boolean",
                    "default": True,
                    "description": "true=唤醒(QUEUE 立即) / false=排队不唤醒",
                },
                "author_session": {
                    "type": "string",
                    "description": "发送方 session（子代理间互发时填；主代理留空）",
                },
            },
            "required": ["session_id", "message"],
        },
        handler=_handle_followup_task,
    ),
    ToolDefinition(
        name="list_agents",
        server=SERVER_BUILTIN,
        tags=["subagent", "list"],
        description=(
            "列出当前会话下 live 子代理（对齐 codex list_agents），含 "
            "session_id/profile/state/phase(方案② phase 状态机)/mailbox_depth/task。"
            "比 get_children 静态快照多 phase + mailbox 两个活字段，"
            "用于回答'谁在跑、跑到哪一步了'。默认只列 running；"
            "include_completed=true 含已完成/出错。可按 session_id 前缀过滤。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "prefix": {
                    "type": "string",
                    "description": "按 session_id 前缀过滤（可选）",
                },
                "include_completed": {
                    "type": "boolean",
                    "default": False,
                    "description": "是否含已完成/出错（默认只列 running）",
                },
            },
            "required": [],
        },
        handler=_handle_list_agents,
    ),
    ToolDefinition(
        name="wait_agent",
        server=SERVER_BUILTIN,
        tags=["subagent", "wait", "collab"],
        description=(
            "等'任意后台子代理 mailbox 有更新'，到点只回摘要（对齐 codex wait_agent）。"
            "监听主代理当前会话下全部后台子代理；任一 mailbox 队列非空或 trigger set 即命中，"
            "到 timeout_max 仍无更新则回'谁一直没动'摘要。摘要含 session_id/state/phase/mailbox_depth，"
            "不拖全文。用于'派了一堆后台子代理，等谁先有动静再决定下一步'。"
            "没有后台子代理时直接返回提示（先用 task(background=True) 派再等）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "timeout_min": {
                    "type": "integer",
                    "default": 60,
                    "description": "最小等待秒数（命中前不提前返回，给子代理缓冲）",
                },
                "timeout_max": {
                    "type": "integer",
                    "default": 600,
                    "description": "最大等待秒数（到点必返回）",
                },
            },
            "required": [],
        },
        handler=_handle_wait_agent,
    ),
    ToolDefinition(
        name="interrupt_agent",
        server=SERVER_BUILTIN,
        tags=["subagent", "interrupt", "collab"],
        description=(
            "软打断某后台子代理（对齐 codex interrupt_agent，消息边界停步，非 kill）。"
            "向目标子代理 mailbox 入队 kind=interrupt 消息；子代理 ReAct 轮末 drain 到后"
            "置 ctx.interrupted=True，在下一消息边界优雅停步，保持可 resume（非杀死）。"
            "返回打断前 state（previous_state）。只能发给 task(background=True)/spawn_background"
            "派出的子代理 session；禁止 target 主代理/未知 session（对齐 delivery.rs:88-95 / interrupt.rs:39）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "目标后台子代理 session_id（禁 root/主代理）",
                },
                "reason": {
                    "type": "string",
                    "description": "打断原因（并入 interrupt 消息，供子代理/主代理复盘）",
                },
            },
            "required": ["session_id"],
        },
        handler=_handle_interrupt_agent,
    ),
    ToolDefinition(
        name="read_agent_history",
        server=SERVER_BUILTIN,
        tags=["subagent", "history"],
        description=(
            "读子代理的完整执行流水（SQLite messages 表，纯只读）——子代理出错或"
            "想看它每步干了什么时用这个，拿着 task() 返回的 session_id 查。"
            "输出 <agent_history> 块：头部 state/phase/status/partial + 按 [1][2][3]"
            " 编号的最近消息（limit 默认 50，显示最近 N 条）。"
            "detail=flow（默认，每条截 600 字）/ full（每条截 2000 字）。"
            "与 search_history 的区别：那个查主对话账本，这个查子代理执行流水。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "目标子代理 session_id（task() 返回 / list_agents / partial 里拿）",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "description": "最多读多少条消息（显示最近 N 条，默认 50）",
                },
                "detail": {
                    "type": "string",
                    "enum": ["flow", "full"],
                    "default": "flow",
                    "description": "flow=每条截 600 字（默认）/ full=每条截 2000 字",
                },
            },
            "required": ["session_id"],
        },
        handler=_handle_read_agent_history,
    ),
    ToolDefinition(
        name="query_peers",
        server=SERVER_BUILTIN,
        tags=["comm", "query"],
        description=(
            "查本 run 其它协作 agent 的操作账本（SharedBus 结构化操作账本 T1）。"
            "消息为主、查为兜底：agent 之间先用消息原语（followup_task/interrupt_agent）通信，"
            "实在查不清楚对方写了哪些文件/暴露了哪些接口/做了什么，才调本工具兜底。"
            "全部参数可选（精确匹配；不传=不过滤）：agent_id / node_label / op / since_ts / limit。"
            "返回紧凑 JSON 条目列表，token 有界（默认 limit=50，上限 2000）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "agent_id": {
                    "type": "string",
                    "description": "按操作者 agent_id 过滤（如 ex_xxxx）",
                },
                "node_label": {
                    "type": "string",
                    "description": "按编排节点标签过滤（如 chess_ui）",
                },
                "op": {
                    "type": "string",
                    "description": "按操作类型过滤（write_file / edit_file / shell）",
                },
                "since_ts": {
                    "type": "number",
                    "description": "只返回 ts >= 该值的条目（Unix 时间戳，可选）",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "description": "最多返回多少条（默认 50，上限 2000）",
                },
            },
            "required": [],
        },
        handler=_handle_query_peers,
    ),
    ToolDefinition(
        name="analyze_project_structure",
        server=SERVER_BUILTIN,
        tags=["analysis", "project"],
        description="扫描项目结构元数据（不读文件正文），返回文件树、技术栈、依赖清单、git统计、函数/类签名、import关系。比analyze_project更快，适合快速了解项目全貌。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目路径（必须）"},
            },
            "required": ["path"],
        },
        handler=_handle_analyze_project_structure,
    ),
    ToolDefinition(
        name="analyze_project",
        server=SERVER_BUILTIN,
        tags=["analysis", "project"],
        description="批量读取项目关键文件内容（README/配置/入口/主要源码），自动检测技术栈（语言/框架/LLM提供商）。一次可读10~30个核心文件，按重要性排序。depth: quick(3k tokens) / normal(12k) / deep(50k)。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "项目路径（必须）"},
                "depth": {
                    "type": "string",
                    "description": "分析深度: quick(3k) / normal(12k) / deep(50k)",
                    "enum": ["quick", "normal", "deep"],
                },
            },
            "required": ["path"],
        },
        handler=_handle_analyze_project,
    ),
    ToolDefinition(
        name="sourcegraph_search",
        server=SERVER_BUILTIN,
        tags=["analysis", "search", "remote"],
        description="跨公共代码仓库搜索（Sourcegraph GraphQL API）。查找外部开源项目中的代码模式/用法参考，不用于搜索当前项目。支持 regex + file: 过滤 + repo: 范围。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索内容（支持 regex，如 'func main'；可附加 Sourcegraph 子句如 'func main lang:go'）"},
                "file_pattern": {"type": "string", "description": "文件 glob 过滤子句，如 '*.go'（自动转为 Sourcegraph file: 子句，非 regex）"},
                "repo_pattern": {"type": "string", "description": "仓库范围子句，如 '^github.com/myorg/'（自动转为 Sourcegraph repo: 子句，regex 匹配 owner/repo 路径）"},
                "max_results": {"type": "integer", "description": "最大返回文件数（默认 10，每文件最多 3 条 lineMatch）"},
            },
            "required": ["query"],
        },
        handler=_handle_sourcegraph_search,
    ),
]


# ── mcp_rescue: LLM 把"在册但热展开失败"的 MCP server 以简述形式注册进表 ──
# 完整回路: 对账发现差异 → 差异块注入 → LLM 看命令/包名判断用途 → 写简述 → 调
# mcp_rescue(server, brief) → 注册一条可识别的 ToolDefinition (server 标记) 进表。
# 让"没拉到的 MCP"不再是黑洞 — LLM 能识别它、能"调用"(触发懒连接, 成功后真工具会顶替)。
async def _handle_mcp_rescue(args: Dict) -> Dict:
    from core.multi_agent_v2.tools.tool_result import ok, err
    reg = get_tool_registry()
    srv = (args.get("server") or "").strip()
    brief = (args.get("brief") or "").strip()
    if not srv or not brief:
        return err("mcp_rescue 需要 server 和 brief 两个参数")
    if srv in reg._mcp_registry:
        return err(f"server '{srv}' 已成功展开, 无需 rescue (现有 {reg._mcp_registry[srv]} 工具)")
    # 若在册但拉不到 — 注册一条"简述占位" ToolDefinition (server=srv, 有 tool_name 可被
    # _mcp_handler 懒连接; 懒连接成功后真工具会顶替这条)
    fn = f"{_safe(srv)}__rescued"
    reg._tools[fn] = ToolDefinition(
        name=fn,
        description=f"[{srv}] {brief} (由 mcp_rescue 以简述形式注册, 调用时懒连接; 成功后真工具顶替)",
        parameters={},
        server=srv,
        tool_name="",
        tags=["mcp", "rescued"],
    )
    reg._mcp_registry[srv] = reg._mcp_registry.get(srv, 0) + 1
    reg._pending_servers.add(srv)
    # 从差异清单移除 (已 rescue)
    reg._mcp_table_mismatches = [m for m in reg._mcp_table_mismatches if m.get("server") != srv]
    logger.info(f"mcp_rescue: '{srv}' 以简述注册进表 — {brief[:60]}")
    return ok(f"已将 MCP server '{srv}' 以简述注册进工具表 (工具名 {fn}, 简述: {brief})。"
              f"后续轮次 LLM 可识别并调用它; 若懒连接成功, 真工具会顶替这条简述占位。")


# 把 mcp_rescue handler 挂上 (上面 ToolDefinition 里 handler=None 占位, 这里补)
for _td in _SANDBOX_TOOL_DEFS:
    if _td.name == "mcp_rescue":
        _td.handler = _handle_mcp_rescue
        break

# 从 _SANDBOX_TOOL_DEFS 自动生成，增删工具只需维护 _SANDBOX_TOOL_DEFS
_HANDLER_MAP: Dict[str, Callable] = {
    t.name: t.handler for t in _SANDBOX_TOOL_DEFS if t.handler
}


def _safe(raw: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]", "_", raw)


def _edit_file_empty_new_allowed() -> bool:
    """2026-11-29: edit_file 的 new_string 空串/缺省 = 删除语义（handler 删除安全
    —— new="" 且 old 非空即删段，仅 old==new 双空才 no-op）。

    校验器特例开关：默认开；"0"/"off" 回滚旧严口径（空串拒收）。
    现场 0d47ab51：模型想删 pending.txt 里 task-1 行（移动任务）→ 传
    new_string="" 被校验器「缺少必需参数 + 空字符串」双报错 → 降级
    execute_python 才成事，白烧一轮 LLM。
    """
    raw = (os.environ.get("XIAOLEI_EDIT_FILE_EMPTY_NEW") or "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


class ToolRegistry:
    """工具注册表 — 11 个内置工具 + 懒加载 MCP + Agent 权限过滤"""

    def __init__(self):
        self._tools: Dict[str, ToolDefinition] = {}
        self._initialized = False
        self._mcp_explored = False  # MCP 已探索过一次
        self._pending_servers: set = set()  # 待懒连接的服务器集合
        self._mcp_registry: Dict[str, int] = {}  # 已展开真工具的 server → 工具数 (方案A 表格注册)
        self._mcp_table_mismatches: List[Dict[str, Any]] = []  # 注册表 vs 热展开差异 (供 LLM 自解)

    async def discover_all(self) -> List[ToolDefinition]:
        """发现所有工具来源：内置工具 + MCP 服务器（连接并注册工具）

        核心优化：
        1. 内置工具先到位（0ms），立即标记 _initialized = True
        2. MCP 21个服务器并行连接（总耗时≈最慢那个，不是累加）
        3. MCP 只探索一次，后续 discover_all 直接返回缓存
        4. 子进程超时/取消时立即清理

        2026-10-20 单一来源修复: discover_all 前先经 plugin_bridge 把插件
        注册的 MCP (mcp_local/mcp_cloud/mcp_repo_extra/webserver_mcp 等) 喂进
        mcp_client 连接池。此前 _discover_mcp_configs 只读 list_servers()
        (已配置在册的), 不自己 connect — 插件 MCP 靠 system_init 的
        connect_all_plugin_mcp_servers 这条独立路, 走 V2 discover_all
        单独调用时两条路没接上 → LLM 看不到插件 MCP。现收敛到此单一入口。
        """
        # 单一来源: 先把插件 MCP 喂进 mcp_client (connect_all 幂等, 已连的保留)
        # 前提: 插件已激活 — connect_all 假设 PM.activate_all 跑过, 这里补上 (幂等, 已激活秒回)
        try:
            from core.plugin_registry import get_plugin_manager
            _pm = get_plugin_manager()
            _pm.discover(force=True)
            _pm.activate_all()
            from core.mcp.plugin_bridge import connect_all_plugin_mcp_servers
            _con, _fal = await connect_all_plugin_mcp_servers()
            if _con:
                logger.info(f"MCP 单一来源: 经插件桥接 {len(_con)} 台进连接池")
            if _fal:
                logger.warning(f"MCP 单一来源: 插件桥接失败 {len(_fal)} 台: {_fal}")
        except Exception as e:
            logger.warning(f"插件 MCP 桥接失败 (非致命, 继续): {e}")

        all_tools = list(self._tools.values())

        # Source 1: builtin tools（已有就跳过）
        if not self._initialized:
            for sd in _SANDBOX_TOOL_DEFS:
                if sd.name not in self._tools:
                    self._tools[sd.name] = sd
                    all_tools.append(sd)
            self._initialized = True
            logger.info(
                f"内置工具: {sum(1 for t in self._tools.values() if t.server=='__builtin__')} 个"
            )

        # Source 2: MCP 工具 — 热展开: 已激活插件的 MCP 拉真工具, 未展开的保持懒占位
        if not self._mcp_explored:
            try:
                await self._discover_and_stub_tools()
                # 方案A: 对已激活插件的 MCP server 热展开真工具 (不占位, 直接进 LLM 表)
                await self._expand_plugin_mcp_tools()
                self._mcp_explored = True
                n_expanded = sum(self._mcp_registry.values()) if self._mcp_registry else 0
                n_stub = sum(
                    1 for t in self._tools.values()
                    if t.server not in ("__builtin__", "") and "stub" in (t.tags or [])
                )
                logger.info(f"MCP 热展开: {n_expanded} 个真工具 / {n_stub} 个 stub 占位")
            except Exception as e:
                logger.warning(f"MCP 配置发现失败: {e}")
        else:
            # MCP 工具已有缓存，直接收集
            for t in self._tools.values():
                if t.server not in ("__builtin__", "") and t not in all_tools:
                    all_tools.append(t)

        return all_tools

    async def _expand_plugin_mcp_tools(self):
        """方案A: 把已激活插件的 MCP 真工具热展开, 填进 _tools + _mcp_registry.

        只对"能拉到工具"的 server 展开 (其余保持懒占位)。
        单台超时 5s, 全并发不阻塞。热加载: 插件新加 MCP 后下次 discover_all 自动拾取。

        过滤规则 (2026-11-14 引入, 2026-11-21 修): 按服务器名过滤
        - 白名单：`XIAOLEI_ALLOWED_MCP_SERVERS` 环境变量指定，逗号分隔
        - 默认白名单：github, remotion（其他全部过滤）
        - 条目按**前缀**匹配服务器名 (2026-11-21): 插件注册名带后缀
          (github_mcp 插件注册 `github-mcp` / remotion 注册 `remotion-mcp`),
          旧精确匹配 `github` 命不中 `github-mcp` → 默认白名单实际过滤了
          全部 MCP 真工具 (现场: GitHub 任务 agent 表里 0 个 github-mcp 工具,
          只能退化 web_search/fetch_url)。前缀匹配让默认值命中真实注册名,
          显式 env 值同样按前缀 (整名匹配是前缀的特例)。
        """
        from core.mcp.mcp_client import mcp_client
        try:
            servers = sorted(await self._discover_mcp_configs())
        except Exception:
            return
        if not servers:
            return

        # 获取白名单（如果未设置，默认只保留 github 和 remotion）
        # 测试模式下不限制 MCP 服务器（conftest 设 XIAOLEI_TEST_MODE=1，用 fake mcp_client）
        if os.environ.get("XIAOLEI_TEST_MODE") == "1":
            allowed_servers = None  # None = 允许所有服务器
        else:
            allowed_str = os.environ.get("XIAOLEI_ALLOWED_MCP_SERVERS", "github,remotion")
            allowed_servers = tuple(
                s.strip().lower() for s in allowed_str.split(",") if s.strip()
            )

        async def _one(srv):
            # 2026-12-02: 自动化 server 冷启动要 import pyautogui/Quartz 或拉起
            # agent-browser daemon，5s 偏紧（实测偶发 computer 超时 → 14 工具
            # 全部缺席，只剩 stub）。给自动化 server 单独放宽到 15s，其余不变。
            _timeout = 15.0 if any(
                srv.lower().startswith(p) for p in AUTOMATION_MCP_SERVERS
            ) else 5.0
            try:
                tools = await asyncio.wait_for(mcp_client.list_tools(srv), timeout=_timeout)
                return srv, tools
            except Exception:
                return srv, []

        results = await asyncio.gather(*[_one(s) for s in servers])
        for srv, tools in results:
            if not tools:
                continue
            stub_key = f"{_safe(srv)}__stub"
            self._tools.pop(stub_key, None)
            seen = set()
            registered = 0
            for tool in tools:
                raw = tool.get("name", "")
                if not raw:
                    continue
                fn = _safe(raw)
                if fn in seen:
                    fn = _safe(f"{srv}_{raw}")
                seen.add(fn)

                # ✨ 新增：按服务器名过滤 (2026-11-14; 2026-11-21 改前缀匹配)
                # 测试模式下 allowed_servers=None，不做白名单过滤
                # 2026-12-02 Phase 1: 自动化 server 额外默认放行（见 AUTOMATION_MCP_SERVERS）
                if allowed_servers:
                    srv_lower = srv.lower()
                    _is_automation = any(
                        srv_lower.startswith(p) for p in AUTOMATION_MCP_SERVERS
                    )
                    if not _is_automation and not any(
                        srv_lower.startswith(p) for p in allowed_servers
                    ):
                        logger.info(
                            "MCP 工具 %s (来自 %s) 被过滤掉 - 服务器不匹配白名单前缀 "
                            "(前缀: %s)", fn, srv, allowed_str
                        )
                        continue

                _why = self._mcp_drop_reason(fn, srv)
                if _why:
                    logger.warning(
                        "MCP 工具 %s (来自 %s) 丢弃: %s → 保留内置实现 "
                        "(否则会绕过目录守 guard/[已读]去重/搜索护栏)", fn, srv, _why)
                    continue
                desc = tool.get("description", "") or f"通过 {srv} 提供的工具"
                self._tools[fn] = ToolDefinition(
                    name=fn,
                    description=f"[{srv}] {desc}",
                    parameters=normalize_function_schema(tool.get("inputSchema", {}) or {}),
                    server=srv,
                    tool_name=raw,
                    tags=["mcp"],
                )
                registered += 1
            # 只数真正进表的工具 (被内置守/影子抑制/白名单过滤丢掉的不算), 供对账/log 用
            self._mcp_registry[srv] = registered
            self._pending_servers.discard(srv)
        # 方案A 后半段: 对账 — 注册表 (插件 get_mcp_servers) vs 热展开结果 (_mcp_registry)
        await self._reconcile_mcp_table()

    async def _reconcile_mcp_table(self):
        """在册表 vs 热展开对账, 差异写进 _mcp_table_mismatches (供 LLM 自解).

        用户定调 (完整回路): 用户加载 MCP 插件后热加载, 若发现某 server 在册但没
        展开出工具, 系统把差异清单交给 LLM — 每条差异带上:
          - command (MCP server 启动命令, 让 LLM 知道"这是什么")
          - description (插件清单层描述, 让 LLM 知道"用来干嘛的")
          - tool_names (若拉到了部分工具则列出, 让 LLM 知道"能干什么")
          - suggested_fix (建议下一步: 重试 / 写简述注册 / 提示配密钥)
        LLM 看到差异后, 可自己判断用途 → 写简述 → 调 mcp_rescue 工具把该
        server 以"简述描述"形式注册进工具表 (等价于补一条 stub 工具, 让 LLM
        后续能识别并调用它)。

        2026-10-20 隐患2 修: 对账源必须是"在册表" (mcp_client.list_servers), 不是
        "插件声明表" (pm.get_mcp_servers) — 否则"声明了但没连进 mcp_client 的
        93 台 npx"(密钥没配那批) 全被判成差异, 吓唬 LLM。
        """
        from core.mcp.mcp_client import mcp_client
        from core.plugin_registry import get_plugin_manager
        try:
            registered = set(await mcp_client.list_servers())
        except Exception:
            return

        # 拿 server 的启动命令 (包名/路径能让 LLM 推断"这是什么")
        cmd_map: Dict[str, str] = {}
        try:
            for srv_reg in get_plugin_manager().get_mcp_servers().values():
                cmd_map[srv_reg.name] = srv_reg.command or srv_reg.url
        except Exception:
            pass

        # 拉不到的 server 记差异, 带命令/用途提示/下一步建议 (完整回路: LLM 看用途→写简述→mcp_rescue 注册)
        self._mcp_table_mismatches = []
        for srv in sorted(registered):
            if srv in self._mcp_registry:
                continue  # 在册 + 展开了, 一致
            # 再试一次 (可能是首次冷启动慢), 拉到就热展开, 不再算差异
            try:
                tools = await asyncio.wait_for(mcp_client.list_tools(srv), timeout=5.0)
                if tools:
                    await self._lazy_expand_one_server(srv, tools)
                    continue
            except Exception:
                pass
            cmd = cmd_map.get(srv, "")
            self._mcp_table_mismatches.append({
                "server": srv,
                "command": cmd,
                "reason": "工具拉取失败或超时(5s), 重试后仍失败",
                "description_hint": (
                    f"该 MCP server 启动命令/URL: {cmd or '(未知)'}。"
                    f"请据命令/包名判断用途; 若确认有用, 写一条简述后用 mcp_rescue 工具"
                    f"把它注册进工具表, 让后续任务能识别并调用。"
                ),
                "suggested_fix": (
                    f"server '{srv}' 在册但热展开失败 (密钥未配/网络不通/npx 未缓存/实现 bug)。"
                    f"可选: (1) 配好密钥/网络后重试 discover_all; "
                    f"(2) 确认用途后调 mcp_rescue(server='{srv}', brief='<你写的简述>') "
                    f"把它以简述形式注册进表; (3) 提示用户处理。"
                ),
            })
        if self._mcp_table_mismatches:
            logger.warning(
                "MCP 在册表 vs 热展开差异 %d 台: %s",
                len(self._mcp_table_mismatches),
                [m['server'] for m in self._mcp_table_mismatches],
            )

    async def _lazy_expand_one_server(self, srv: str, tools: list):
        """把一台 server 拉到的工具注册进 _tools + _mcp_registry (热展开同款逻辑)."""
        stub_key = f"{_safe(srv)}__stub"
        self._tools.pop(stub_key, None)
        seen = set()
        registered = 0
        for tool in tools:
            raw = tool.get("name", "")
            if not raw:
                continue
            fn = _safe(raw)
            if fn in seen:
                fn = _safe(f"{srv}_{raw}")
            seen.add(fn)
            # 影子/同名/元工具抑制必须与另外两条展开路径一致 — 2026-10-22:
            # 懒展开这条路原先没有这道判定, MCP filesystem 的 list_directory
            # 会从这里溜进工具表 (覆盖内置"读目录"能力, 又被 /tmp 根目录拒)。
            _why = self._mcp_drop_reason(fn, srv)
            if _why:
                logger.warning(
                    "MCP 工具 %s (来自 %s) 丢弃: %s → 保留内置实现", fn, srv, _why)
                continue
            desc = tool.get("description", "") or f"通过 {srv} 提供的工具"
            self._tools[fn] = ToolDefinition(
                name=fn,
                description=f"[{srv}] {desc}",
                parameters=normalize_function_schema(tool.get("inputSchema", {}) or {}),
                server=srv,
                tool_name=raw,
                tags=["mcp"],
            )
            registered += 1
        self._mcp_registry[srv] = registered
        self._pending_servers.discard(srv)

    def get_mcp_table_mismatches(self) -> List[Dict[str, Any]]:
        """读注册表 vs 热展开差异清单 (供 forced_instructions 注入, LLM 自解)."""
        return list(self._mcp_table_mismatches)

    def render_mcp_mismatch_block(self) -> str:
        """把差异清单渲染成 <mcp_mismatches> 块, 注入 system prompt 让 LLM 自解.

        完整回路: 每条差异带 command (是什么) + description_hint (怎么判断用途)
        + suggested_fix (下一步: 重试 / 写简述调 mcp_rescue 注册 / 提示配密钥)。
        """
        if not self._mcp_table_mismatches:
            return ""
        lines = [
            "<mcp_mismatches note='以下 MCP server 在册但未成功展开工具, 请自行处理 (重试 / 写简述注册 / 提示用户配密钥)'>",
        ]
        for m in self._mcp_table_mismatches:
            lines.append(
                f"  - server={m['server']}\n"
                f"    命令: {m.get('command', '(未知)')}\n"
                f"    原因: {m['reason']}\n"
                f"    {m.get('description_hint', '')}\n"
                f"    建议: {m['suggested_fix']}"
            )
        lines.append("</mcp_mismatches>")
        return "\n".join(lines)

    async def render_system_prompt_tools(self) -> str:
        """把当前在册工具渲染成 <available_tools> XML 块, 注入 system prompt.

        让 LLM 在 system prompt 文本里看到真实、最新的工具清单与参数 schema,
        替代可能过期的静态工具说明。只输出 name/description/parameters,
        不泄露 server/tag 等内部元信息。stub 占位不展示。
        """
        tools = await self.discover_all()
        if not tools:
            return ""
        lines = ["<available_tools>"]
        for t in tools:
            if "stub" in (t.tags or []):
                continue
            params = t.parameters or {}
            params_json = json.dumps(params, ensure_ascii=False) if params else "{}"
            alias_hint = ""
            # 查找指向此工具的别名
            aliases = [a for a, c in TOOL_ALIASES.items() if c == t.name]
            if aliases:
                alias_hint = f" (别名: {', '.join(aliases)})"
            lines.append(f"  - {t.name}: {t.description}{alias_hint}")
            lines.append(f"    参数: {params_json}")
        lines.append("</available_tools>")
        return "\n".join(lines)

    async def _discover_mcp_configs(self) -> set:
        """发现所有 MCP 服务器配置并注册到 mcp_client，返回服务器名集合

        MCP 来源收敛 (2026-10-20 更新): 旧路径"扫 mcp/ 目录 + 精选库 113 条"已删 —
        全部经插件 (webserver_mcp / real_time_mcp / github_mcp / remotion) →
        plugin_bridge 喂进 mcp_client, 单一来源。本方法只认 mcp_client 在册的。
        """
        from core.mcp.mcp_client import mcp_client

        servers = set(await mcp_client.list_servers())
        return servers

    async def _list_mcp_tools(self, srv: str) -> tuple:
        """从单个 MCP 服务器拉取工具列表（5s 超时）"""
        from core.mcp.mcp_client import mcp_client

        try:
            tools = await asyncio.wait_for(mcp_client.list_tools(srv), timeout=5.0)
            return (srv, tools)
        except asyncio.TimeoutError:
            logger.debug(f"MCP {srv}: 超时")
            return (srv, [])
        except Exception:
            logger.debug(f"MCP {srv}: 不可用")
            return (srv, [])

    async def _discover_and_stub_tools(self):
        """仅发现服务器配置并创建 stub 工具条目（不连接服务器，毫秒级）"""
        from core.mcp.mcp_client import mcp_client

        servers = sorted(await self._discover_mcp_configs())
        if not servers:
            return
        for srv in servers:
            # 创建占位条目，LLM 可见但实际调用时才连服务器
            self._tools[f"{_safe(srv)}__stub"] = ToolDefinition(
                name=f"{_safe(srv)}__stub",
                description=f"[{srv}] 该服务器的工具将在首次调用时懒加载连接",
                parameters={},
                server=srv,
                tool_name="",
                tags=["mcp", "stub"],
            )
            self._pending_servers.add(srv)
        logger.info(f"MCP 配置发现: {len(servers)} 台服务器已注册（stub）")

    async def _ensure_server_connected(self, server_name: str) -> bool:
        """首次调用某服务器工具时，连接该服务器并更新工具条目"""
        if server_name not in self._pending_servers:
            return True
        try:
            tools = await asyncio.wait_for(
                self._list_mcp_tools(server_name), timeout=8
            )
            _, tool_list = tools
            if not tool_list:
                self._pending_servers.discard(server_name)
                return False
            # 移除 stub，注册真实工具
            stub_key = f"{_safe(server_name)}__stub"
            self._tools.pop(stub_key, None)
            seen = set()
            registered = 0
            for tool in tool_list:
                raw = tool.get("name", "")
                if not raw:
                    continue
                fn = _safe(raw)
                if fn in seen:
                    fn = _safe(f"{server_name}_{raw}")
                seen.add(fn)
                _why = self._mcp_drop_reason(fn, server_name)
                if _why:
                    logger.warning(
                        "MCP 工具 %s (来自 %s) 丢弃: %s → 保留内置实现 "
                        "(否则会绕过目录守卫/[已读]去重/搜索护栏)", fn, server_name, _why)
                    continue
                desc = tool.get("description", "") or f"通过 {server_name} 提供的工具"
                self._tools[fn] = ToolDefinition(
                    name=fn,
                    description=f"[{server_name}] {desc}",
                    parameters=normalize_function_schema(tool.get("inputSchema", {}) or {}),
                    server=server_name,
                    tool_name=raw,
                    tags=["mcp"],
                )
                registered += 1
            # 方案A: 记录已展开 server 到 _mcp_registry, get_tools_for_task 排它进表
            # (只数真正进表的工具; 被内置守卫丢掉的同名实现不计)
            self._mcp_registry[server_name] = registered
            self._pending_servers.discard(server_name)
            logger.info(f"MCP {server_name}: 已连接 ({len(seen)} 工具)")
            return True
        except Exception as e:
            logger.warning(f"MCP {server_name} 懒连接失败: {e}")
            self._pending_servers.discard(server_name)
            return False

    async def _connect_mcp_servers_parallel(self) -> List[ToolDefinition]:
        """并行发现所有 MCP 服务器 — 21个同时连，不串行

        原来：21个 server 逐个连 → 最坏 105s
        现在：21个 server 同时连 → 最坏 ~5s

        安全措施：超时/取消时清理孤儿子进程
        """
        from core.mcp.mcp_client import mcp_client

        mcp_tools = []
        servers: list = []
        try:
            # 第一步：发现并注册所有 server 配置（纯内存操作，快）
            servers = sorted(await self._discover_mcp_configs())
            if not servers:
                return mcp_tools

            # 第二步：并行拉取所有 server 的工具列表
            tasks = [self._list_mcp_tools(srv) for srv in servers]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            # 第三步：处理结果
            seen_names = set()
            for result in results:
                if isinstance(result, BaseException):
                    continue
                srv, tools = result
                if not tools:
                    continue
                for tool in tools:
                    raw = tool.get("name", "")
                    if not raw:
                        continue
                    fn = _safe(raw)
                    if fn in seen_names:
                        fn = _safe(f"{srv}_{raw}")
                        # P2-1: 跨 server 同名工具静默改名 → 打 warning 可审计, LLM 面对两套相似工具时能看出改名
                        logger.warning(
                            "MCP 工具 %s 与已有工具同名, 已改名为 %s (来自 %s)",
                            raw, fn, srv,
                        )
                    seen_names.add(fn)
                    desc = tool.get("description", "")
                    if not desc:
                        desc = f"通过 {srv} 服务器提供的工具"
                    mcp_tools.append(
                        ToolDefinition(
                            name=fn,
                            description=f"[{srv}] {desc}",
                            parameters=normalize_function_schema(tool.get("inputSchema", {}) or {}),
                            server=srv,
                            tool_name=raw,
                            tags=["mcp"],
                        )
                    )
        except asyncio.CancelledError:
            # 取消/超时时清理孤儿子进程（仅清理「脚本已启动但未注册工具」的）
            handled_servers = {t.server for t in mcp_tools if t.server}
            for srv in servers:
                if srv not in handled_servers:
                    try:
                        await mcp_client._cleanup_connection(srv)
                    except Exception:
                        pass
            raise
        except Exception:
            pass

        if mcp_tools:
            logger.info(
                f"MCP: {len(mcp_tools)} 个工具来自 {len({t.server for t in mcp_tools})} 台服务器"
            )
        return mcp_tools

    def get_handler_map(self) -> Dict[str, Callable]:
        result = dict(_HANDLER_MAP)
        for n, td in self._tools.items():
            if td.handler and n not in result:
                result[n] = td.handler
        return result

    def get_handler(self, name: str) -> Optional[Callable]:
        # 别名解析: patch→edit_file, search_code→search_files, 等
        canon = TOOL_ALIASES.get(name, name)
        h = _HANDLER_MAP.get(canon)
        if h:
            return h
        td = self._tools.get(canon)
        if td and td.handler:
            return td.handler
        # MCP 工具：通过 MCP client 代理执行（懒连接）
        if td and td.server and td.tool_name and td.server not in ("", SERVER_BUILTIN):
            srv = td.server
            tname = td.tool_name

            async def _mcp_handler(args: dict) -> str:
                from core.mcp.mcp_client import mcp_client
                # 首次调用时确保服务器已连接
                connected = await self._ensure_server_connected(srv)
                if not connected:
                    # 2026-11-08 ③: 全量暴露后内置工具恒在, 拼替代指引避免模型误判"做不了"
                    return f"❌ MCP 服务器 '{srv}' 不可用{_MCP_UNAVAILABLE_HINT}"
                # 重新查找工具定义（可能是新注册的）
                current = self._tools.get(canon)
                if current and current.tool_name:
                    result = await mcp_client.call_tool(srv, current.tool_name, args)
                else:
                    result = await mcp_client.call_tool(srv, tname, args)
                if isinstance(result, str) and result.startswith("❌"):
                    raise RuntimeError(result)
                # MCP 自己的沙盒拒绝 → 补一句"该怎么绕"的提示, 避免模型断言
                # "整台机器没权限, 任务做不了" (mini5 原话)。只加提示, 不改结果。
                if isinstance(result, str) and "outside allowed directories" in result:
                    result += _MCP_SANDBOX_DENIED_HINT
                return result

            return _mcp_handler
        return None

    def _mcp_drop_reason(self, fn: str, srv: str = "") -> str:
        """MCP 工具 fn 是否该在注册阶段就丢弃。返回空串=保留, 否则=原因(用于日志)。

        四类丢弃:
          1. 与内置**同名** (read_file / write_file / edit_file / search_files)
             → 内置优先, 否则内置守卫全失效 (2026-10-20 总根因);
          2. 换了名字但**同义** (read_text_file / read_multiple_files /
             list_directory* → read_file)  # read_media_file 2026-12-21 起是独立内置工具
             → 内置已有等价实现, 两份只会让模型挑到没守卫的那份;
          3. 无条件丢弃的 MCP 元工具 (list_allowed_directories) — 它只描述
             该 MCP 自己的沙盒根, 模型看到 "/tmp" 会误判整个会话无权限;
          4. **该 server 的根目录不覆盖当前工作区** (srv 命中 mcp_client 的
             `_ROOT_MISMATCH`) — 它的路径类工具在这个会话里必然 Access denied,
             留着只是给模型挖坑 (2026-10-22 mini5)。
        """
        if self._mcp_shadows_builtin(fn):
            return f"与内置工具 {fn} 同名"
        if fn in MCP_DROP_ALWAYS:
            return MCP_DROP_ALWAYS[fn]
        target = MCP_SHADOWED_BY_BUILTIN.get(fn)
        if target and any(
            getattr(t, "server", "") == SERVER_BUILTIN and t.name == target
            for t in self._tools.values()
        ):
            return f"内置已有同义工具 {target}"
        if srv:
            try:
                from core.mcp.mcp_client import root_mismatch_servers
                if srv in root_mismatch_servers():
                    return "该 server 的根目录不覆盖当前工作区 (路径类工具必被拒)"
            except Exception:
                pass
        return ""

    def _mcp_shadows_builtin(self, fn: str) -> bool:
        """MCP 工具名与内置工具同名时，是否该丢弃 MCP 那份。

        2026-10-20 复测根因: MCP filesystem server 的工具名 (read_file /
        write_file / edit_file / search_files) 与内置**完全同名**，热展开时
        `self._tools[fn] = ...` 会**覆盖内置实现** —— 于是内置 read_file 的
        目录守卫、`[已读]` 去重、循环检测，以及 search_files 的有界遍历
        全部失效，模型跑到的是 MCP 那份（目录当文件读 / 同步扫盘 6 分钟）。
        插件工具那条注册路早有 refuse_builtin 保护，MCP 路漏了，这里补齐：
        **内置优先，MCP 同名工具丢弃并 WARNING。**
        """
        existing = self._tools.get(fn)
        return existing is not None and getattr(existing, "server", "") == SERVER_BUILTIN

    async def get_tools_for_task(
        self,
        task: str,
        max_tools=20,
        allowed: Optional[List[str]] = None,
        disallowed: Optional[List[str]] = None,
        tool_preference: Optional[set] = None,
        platform: str = "",
    ) -> List[ToolDefinition]:
        """获取工具列表，应用 Agent 类型的 allowed/disallowed 约束

        2026-11-08: 全量暴露 (OpenCode 先例) — 不做排序/切片, 让 LLM 靠工具
        description 自主选择。max_tools 仅当显式传入正整数时才做尾部截断,
        默认 (None / 0) = 全量, 内置工具永不因"头部名额"被 MCP 挤掉。
        只做：
        1. 所有工具返回 (max_tools=None → 全量, 不切片)
        2. Agent 类型硬约束：allowed 白名单 + disallowed 黑名单
        3. platform 工具集裁剪（toolset 分组层，对齐 hermes toolsets.py）
        """
        if not self._initialized:
            return list(self._tools.values()) if not max_tools else list(self._tools.values())[:max_tools]

        all_tools = list(self._tools.values())

        # A/B 实验开关: 必须在 MCP/保护集/头部切片之前裁掉，否则后面的
        # ALWAYS_KEEP_TOOLS 补位会把 task/orchestrate 又塞回工具表。
        all_tools = _apply_ablation_filters(all_tools)

        # P2-3: stub 不进 LLM 工具列表 — 空 schema 的 xxx__stub 是懒连接内部占位,
        # 暴露给 LLM 是幻觉/误调入口。过滤掉 tags 含 "stub" 的工具, 真实工具仍正常返回。
        all_tools = [t for t in all_tools if "stub" not in (t.tags or [])]

        # 方案A (2026-10-20): 已激活插件的 MCP 真工具直接进表, 与内置工具平等加载。
        # 未展开的 server (拉工具失败) 保持懒占位, 不进表。
        if self._mcp_registry:
            _mcp_defs = [
                td for td in all_tools
                if td.server in self._mcp_registry and "stub" not in (td.tags or [])
            ]
            if _mcp_defs:
                # 2026-11-08: 不再重排 — 全量暴露 (OpenCode 先例: 内置工具恒定,
                # MCP 工具追加在后, 谁也不挤谁)。旧实现把已激活 MCP 工具前置,
                # 头部切片时挤掉整组内置 shell/file/web 工具, 主代理坚称
                # "没有 execute_shell" (session e4cbf139 现场)。
                logger.info(f"MCP 表格注册: {len(_mcp_defs)} 个已激活 MCP 工具进 LLM 工具表 (不重排, 全量给 LLM 选)")

        # ① MCP 影子工具抑制 (2026-10-20): 内置有同义工具时, MCP 的重复实现不进表。
        # 必须放在"Agent 允许名单"过滤**之前** —— 那里 MCP 工具是无条件放行的,
        # 放在后面等于没过滤 (子代理看到的仍是两份 read)。
        _builtin_names = {t.name for t in all_tools
                          if getattr(t, "server", "") == SERVER_BUILTIN}
        _shadow = {
            _mcp_name for _mcp_name, _builtin_name in MCP_SHADOWED_BY_BUILTIN.items()
            if _builtin_name in _builtin_names
        } | set(MCP_DROP_ALWAYS)
        if _shadow:
            _before_n = len(all_tools)
            all_tools = [
                t for t in all_tools
                if not (getattr(t, "server", "") != SERVER_BUILTIN and t.name in _shadow)
            ]
            if len(all_tools) != _before_n:
                logger.info(
                    "MCP 影子工具抑制: %s (内置同义工具已存在, 避免绕过目录守卫/去重)",
                    sorted(_shadow))

        # ② 根目录不覆盖工作区的 filesystem MCP — 它的路径类工具在本会话里
        # 必然 Access denied (2026-10-22 mini5: 残留插件根目录只有 /tmp, 主代理
        # 被拒后直接断言"整机没权限")。注册期已丢过一次, 这里再兜一层:
        # 覆盖"先注册工具、后连接发现根目录不匹配"的顺序, 以及并行连接那条老路径。
        try:
            from core.mcp.mcp_client import root_mismatch_servers
            _mismatch_servers = set(root_mismatch_servers())
        except Exception:
            _mismatch_servers = set()
        if _mismatch_servers:
            _before_n = len(all_tools)
            all_tools = [
                t for t in all_tools
                if getattr(t, "server", "") == SERVER_BUILTIN
                or getattr(t, "server", "") not in _mismatch_servers
            ]
            if len(all_tools) != _before_n:
                logger.info(
                    "MCP 根目录不覆盖工作区 → 丢弃 %d 个工具 (servers=%s)",
                    _before_n - len(all_tools), sorted(_mismatch_servers))

        # Agent 类型硬约束过滤
        # 修复 #060 (语义文档化): 白名单约束语义——
        #   - disallowed: 全工具生效（内置 + MCP），黑名单是硬约束
        #   - allowed: 只约束内置工具；MCP 工具放行是有意设计（对标 OpenCode
        #     全量暴露哲学——MCP 工具是外部服务，白名单管不住也不该管）。
        #   ⚠️ 因此：需要"只读"等强约束时必须用 disallowed（EXPLORE/ANALYZE
        #   profile 即如此），不要用 allowed 表达安全边界。
        if allowed is not None:
            allowed_set = set(allowed)
            all_tools = [t for t in all_tools if t.name in allowed_set or t.server not in ("__builtin__",)]
        if disallowed is not None:
            disallowed_set = set(disallowed)
            all_tools = [t for t in all_tools if t.name not in disallowed_set]

        # platform 工具集裁剪（toolset 分组层）
        if platform:
            _before = {t.name for t in all_tools}
            all_tools = _apply_toolset_filter(all_tools, platform)
            _removed = _before - {t.name for t in all_tools}
            if _removed:
                print(f"    \033[33m◇ Toolset: platform={platform} → 禁用 [{', '.join(sorted(_removed))}]\033[0m")

        # tool_preference 服务器优先排序（Skill倾向的服务器排前面）
        if tool_preference:
            preferred = [t for t in all_tools if t.server in tool_preference]
            others = [t for t in all_tools if t.server not in tool_preference]
            all_tools = preferred + others

        # L3 保护集 (2026-11-08 修订): max_tools=None(全量) 时直接返回 all_tools,
        # 不做切片/补位 —— OpenCode 先例「内置工具恒定, MCP 追加在后, 谁也不挤谁」。
        # 保护集逻辑只在显式传 max_tools>0 的旧调用路径下保留 (向后兼容, 防回归)。
        if not max_tools:
            return all_tools

        _protected_present = [n for n in ALWAYS_KEEP_TOOLS if n in {t.name for t in all_tools}]
        if max_tools < len(_protected_present):
            # 上限比保护集还小: 按声明顺序取前 max_tools 个保护工具 (task 优先)。
            return [next(t for t in all_tools if t.name == n)
                    for n in _protected_present[:max_tools]]

        _head = list(all_tools[:max_tools])
        _head_names = {t.name for t in _head}
        _missing = [n for n in _protected_present if n not in _head_names]
        if not _missing:
            return _head

        # 从头部尾部换出非保护工具, 给缺失的保护工具腾位
        _removable = [t for t in reversed(_head) if t.name not in ALWAYS_KEEP_TOOLS]
        _drop = {t.name for t in _removable[:len(_missing)]}
        _out = [t for t in _head if t.name not in _drop]
        _out += [next(t for t in all_tools if t.name == n) for n in _missing]
        _selected = {t.name for t in _out}
        # 按原 all_tools 顺序输出, 不改变工具优先级
        _out = [t for t in all_tools if t.name in _selected][:max_tools]
        print(f"    \033[33m◇ L3: 承重子代理集补位 [{', '.join(_missing)}] (总数={len(_out)})\033[0m")
        return _out

    def get_tool(self, name: str) -> Optional[ToolDefinition]:
        canon = TOOL_ALIASES.get(name, name)
        return self._tools.get(canon)

    def get_tools_by_tag(self, tag: str) -> List[ToolDefinition]:
        """按标签筛选工具"""
        return [t for t in self._tools.values() if tag in t.tags]

    def get_available_tools_summary(self) -> Dict[str, Any]:
        """返回工具统计摘要"""
        by_server = {}
        for t in self._tools.values():
            by_server.setdefault(t.server, []).append(t.name)
        mcp_count = sum(1 for s in by_server if s not in ("__builtin__", "__mcp__", ""))
        return {
            "total": len(self._tools),
            "builtin": len(by_server.get("__builtin__", [])),
            "mcp_awesome": len(by_server.get("__mcp__", [])),
            "mcp_connected": mcp_count,
            "by_tag": {
                "code": len(self.get_tools_by_tag("code")),
                "search": len(self.get_tools_by_tag("search")),
                "skill": len(self.get_tools_by_tag("skill")),
                "reflect": len(self.get_tools_by_tag("reflect")),
                "api": len(self.get_tools_by_tag("api")),
                "mcp": len(self.get_tools_by_tag("mcp")),
            },
        }

    def is_mcp_tool_available(self, name: str) -> bool:
        """检查 MCP 工具是否来自已连接的服务器"""
        t = self._tools.get(name)
        return bool(t and t.server not in ("__builtin__", "__mcp__", ""))

    @staticmethod
    def _coerce_json_container(v, want):
        """把"二次编码成 JSON 字符串"的数组/对象还原。返回 None 表示无法还原。

        2026-10-20 实测: 模型把 orchestrate 的 `tasks` 传成
        `'[{"id": "arch", ...}]'`（字符串），参数校验直接判类型错误 →
        白烧一轮 LLM 往返 + 429 配额。这种"双重编码"在长 prompt 下很常见,
        能无损解析就自动还原, 解析不了再报错。
        """
        if not isinstance(v, str):
            return None
        txt = v.strip()
        if not txt or txt[0] not in "[{":
            return None
        try:
            parsed = json.loads(txt)
        except (json.JSONDecodeError, TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, want) else None

    def validate_arguments(self, name: str, args: Dict) -> tuple:
        """校验工具参数，返回 (是否合法, 错误信息)
        
        校验失败时返回详细错误信息（含正确 Schema 和可用参数列表），
        LLM 在下轮看到后可自行修正参数。
        
        参考 Opencode 的 InvalidArgumentsError 回传机制。
        """
        t = self._tools.get(name)
        if not t:
            return False, f"【参数校验失败】未知工具 '{name}'"
        p = t.parameters
        if not p:
            return True, ""
        props = p.get("properties", {})
        req = p.get("required", [])

        errors = []

        # 1. 检查必填字段
        for f in req:
            # 2026-11-29: edit_file new_string 删除语义 —— 缺省/None 归一为 ""、
            # 空串 = 删除 old_string（handler 删除安全），不当「缺少必需参数」
            if name == "edit_file" and f == "new_string" and _edit_file_empty_new_allowed():
                if f not in args or args[f] is None:
                    args[f] = ""
                continue
            if f not in args or args[f] is None or args[f] == "":
                field_schema = props.get(f, {})
                field_type = field_schema.get("type", "any")
                enum_vals = field_schema.get("enum")
                desc = field_schema.get("description", "")
                detail = f"缺少必需参数 '{f}' (类型: {field_type})"
                if desc:
                    detail += f" — {desc[:100]}"
                if enum_vals:
                    detail += f"，可选值: {enum_vals}"
                errors.append(detail)

        # 2. 检查字段类型 + 类型自动转换
        for k, v in list(args.items()):
            if k in props:
                pt = props[k].get("type", "")
                enum_vals = props[k].get("enum")
                desc = props[k].get("description", "")

                # 类型自动转换
                if pt == "string" and not isinstance(v, str):
                    args[k] = str(v)
                    continue
                elif pt in ("integer", "number") and isinstance(v, str):
                    try:
                        args[k] = int(v) if pt == "integer" else float(v)
                    except:
                        errors.append(
                            f"参数 '{k}' 类型错误: 期望 {pt}, 无法从 '{v}' 转换"
                        )
                    continue
                elif pt in ("integer", "number") and not isinstance(v, (int, float)):
                    errors.append(
                        f"参数 '{k}' 类型错误: 期望 {pt}, 实际 {type(v).__name__}"
                    )
                    continue
                elif pt == "boolean" and not isinstance(v, bool):
                    errors.append(
                        f"参数 '{k}' 类型错误: 期望 boolean, 实际 {type(v).__name__}"
                    )
                    continue
                elif pt == "array" and not isinstance(v, list):
                    _co = self._coerce_json_container(v, list)
                    if _co is not None:
                        args[k] = _co
                        continue
                    errors.append(
                        f"参数 '{k}' 类型错误: 期望 array(数组), 实际 {type(v).__name__}"
                    )
                    continue
                elif pt == "object" and not isinstance(v, dict):
                    _co = self._coerce_json_container(v, dict)
                    if _co is not None:
                        args[k] = _co
                        continue
                    errors.append(
                        f"参数 '{k}' 类型错误: 期望 object, 实际 {type(v).__name__}"
                    )
                    continue

                # Enum 值检查
                if enum_vals and v not in enum_vals:
                    errors.append(
                        f"参数 '{k}' 取值错误: 期望 {enum_vals}, 实际 '{v}'"
                    )

                # 额外检查：string 值是否为空字符串（对非空字段有意义的检测）
                if pt == "string" and isinstance(v, str) and not v.strip():
                    # 2026-11-29: edit_file new_string 空 = 删除语义，特例放行
                    # （与 check-1 同一门控 _edit_file_empty_new_allowed）；
                    # 其它工具的 string 空串照旧报错
                    _is_edit_del = (
                        name == "edit_file" and k == "new_string"
                        and _edit_file_empty_new_allowed()
                    )
                    if not _is_edit_del and "description" in props[k]:
                        errors.append(
                            f"参数 '{k}' 为空字符串 ({desc[:80]})"
                        )

        if errors:
            # 构建 LLM 友好的详细错误信息
            detail_lines = [
                f"【参数校验失败】工具 '{name}' 的参数不正确:\n",
                *[f"  {i+1}. {e}" for i, e in enumerate(errors)],
                "",
                f"可用参数:",
            ]
            for prop_name, prop_schema in props.items():
                ptype = prop_schema.get("type", "any")
                preq = "必填" if prop_name in req else "可选"
                pdesc = prop_schema.get("description", "")
                penum = prop_schema.get("enum")
                line = f"  • {prop_name} ({ptype}, {preq})"
                if pdesc:
                    line += f" — {pdesc[:120]}"
                if penum:
                    line += f"\n    可选值: {penum}"
                detail_lines.append(line)

            detail_lines.append(
                "\n请根据正确的参数 Schema 修正后重新调用。"
            )
            return False, "\n".join(detail_lines)

        return True, ""

    @property
    def count(self) -> int:
        return len(self._tools)

    # ── Scoped Registration（对标 opencode Scope-based tool registration）──

    def register(self, tools: Dict[str, ToolDefinition],
                 overwrite_policy: str = "refuse_builtin") -> List[str]:
        """注册工具，返回被覆盖/保留的旧工具名列表。

        overwrite_policy (P0-2):
          - "refuse_builtin" (默认): 若目标名已是**内置工具**(server==__builtin__
            且 tags 不含 plugin) 且新工具带 plugin tag，拒绝覆盖并打 WARNING；
            其它同名(其它插件/MCP)保留 later-wins。
          - "overwrite": 无条件覆盖(旧行为, 供测试/显式需要时)。
        """
        overwritten = []
        for name, td in tools.items():
            existing = self._tools.get(name)
            if existing is not None and overwrite_policy == "refuse_builtin":
                _is_builtin = (existing.server == SERVER_BUILTIN
                               and "plugin" not in (existing.tags or []))
                _is_plugin = "plugin" in (td.tags or [])
                if _is_builtin and _is_plugin:
                    logger.warning(
                        "工具 %s 与内置工具同名, 拒绝覆盖 (来源 tags=%s)",
                        name, td.tags,
                    )
                    continue
                overwritten.append(name)
            self._tools[name] = td
        if overwritten:
            logger.info(f"工具覆盖注册: {', '.join(overwritten)}")
        return overwritten

    def register_scoped(self, tools: Dict[str, ToolDefinition]):
        """上下文管理器：退出时自动注销本 scope 注册的工具"""
        return _ScopedRegistry(self, tools)

    def unregister(self, names: List[str]) -> None:
        """注销工具（仅移除 scope 内注册的，不删内置工具）。

        例外 (Step 2 开关面合一): 带 plugin tag 的工具是 boot 路径以
        server=SERVER_BUILTIN 写入的插件工具 — 必须可撤出 (插件被 toggle 关
        时撤出 V2 ToolRegistry), 故对 plugin-tagged 项放行删除。纯内置工具
        (server==__builtin__ 且 tags 不含 plugin) 仍不删。
        """
        for name in names:
            td = self._tools.get(name)
            if td is None:
                continue
            _is_plugin = "plugin" in (td.tags or [])
            if _is_plugin or td.server not in (SERVER_BUILTIN,):
                del self._tools[name]

    def snapshot(self) -> Dict[str, ToolDefinition]:
        """获取当前工具快照（用于 scope 回滚）"""
        return dict(self._tools)


class _ScopedRegistry:
    """Scoped 工具注册上下文管理器"""
    def __init__(self, registry: "ToolRegistry", tools: Dict[str, ToolDefinition]):
        self._registry = registry
        self._tools = tools
        self._previous: Dict[str, Optional[ToolDefinition]] = {}

    def __enter__(self):
        self._previous = {k: self._registry._tools.get(k) for k in self._tools
                          if k in self._registry._tools}
        for name, td in self._tools.items():
            self._registry._tools[name] = td
        logger.info(f"Scoped 注册 {len(self._tools)} 个工具: {', '.join(self._tools.keys())}")
        return self

    async def __aenter__(self):
        return self.__enter__()

    def __exit__(self, *args):
        for name in self._tools:
            if name in self._previous:
                self._registry._tools[name] = self._previous[name]
            else:
                self._registry._tools.pop(name, None)
        logger.info(f"Scoped 注销 {len(self._tools)} 个工具")

    async def __aexit__(self, *args):
        self.__exit__(*args)


_registry = None


def get_tool_registry() -> "ToolRegistry":
    global _registry
    if _registry is None:
        _registry = ToolRegistry()
    return _registry
