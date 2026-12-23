"""项目规则自动加载（2026-12-04，工程化能力档1 + 全面补齐 AGENTS.md 功能）。

把 AGENTS.md（项目级工程共识 —— 测试命令/基线数字/目录红线/参考写法）
在每次会话自动注入上下文，补上最大的洞：agent 以前读不到这份写给人看的
开发手册，只能带 base.txt 那套通用纪律上路。

全面补齐（对齐 OpenCode TS 版 instruction.ts / instruction-discovery.ts / context.ts）：
1. 分层发现：global（~/.config/xiaolei/<文件名>）+ project（cwd 向上遍历每级
   到 git 根，子目录也有自己规矩）+ configured（配置显式列 glob）。
   文件名默认 AGENTS.md / CLAUDE.md / .cursorrules / GEMINI.md —— OpenCode /
   Claude Code / Codex 共有的"开发经验"约定；XIAOLEI_AGENTS_FILES 逗号分隔可覆盖。
2. 顺序注入：global → project 近→远 → configured，按"跨会话共享程度"排，
   对齐 OpenCode 的 prompt-cache 前缀优化（context.ts:152-163）。
3. 热更新 diff：mtime 检测变化 → 注入 unified diff（"这份指令改了这几行"）
   而非重灌全文；删除 → 通知"指令不再适用"（instruction.ts renderUpdate）。
4. 折叠摘要排除：compaction/turn_summary 时明确不写 AGENTS.md 内容，接续时
   单独注入最新版（compaction.ts:216，事前防糊；档3 结构化状态是事后补救）。
5. 开关体系：XIAOLEI_AGENTS_{GLOBAL,PROJECT,CONFIGURED,DIFF} 各自可关。

设计约束：
- AGENTS.md 750 行不能全灌 → 按「章节标题 + 当前任务关键词」提取相关节，
  硬规则节永远优先，单节配额防撑爆，封顶 ~2KB。
- 缺文件 / 读取失败静默跳过（不报错、不阻塞）。
- 纯函数 extract_relevant_sections / render_diff / discover_files 便于单测。
"""

from __future__ import annotations

import difflib
import logging
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# 硬规则章节标题关键词 —— 无论当前任务是什么都优先带（项目级"不许做"边界）
_HARD_RULE_KEYWORDS = (
    "测试纪律", "回归守卫", "硬性约束", "红线", "必读", "协作开发指南",
    "验收纪律", "唯一正统", "禁止", "约定",
)

# 章节标题行：markdown ## / ### / ####
_HEADING_RE = re.compile(r"^(#{2,4})\s+(.+?)\s*$")

# 共有开发经验文件名（OpenCode / Claude Code / Codex 约定）—— 默认全读。
# XIAOLEI_AGENTS_FILES 逗号分隔覆盖（如只认 "AGENTS.md,CLAUDE.md"）。
_DEFAULT_INSTRUCTION_FILES: Tuple[str, ...] = (
    "AGENTS.md", "CLAUDE.md", ".cursorrules", "GEMINI.md",
)


def _instruction_files() -> Tuple[str, ...]:
    """返回本轮要发现的文件名列表：env 覆盖优先，空/非法回退默认。"""
    raw = (os.environ.get("XIAOLEI_AGENTS_FILES") or "").strip()
    if raw:
        names = tuple(n.strip() for n in raw.split(",") if n.strip())
        if names:
            return names
    return _DEFAULT_INSTRUCTION_FILES


def _split_sections(text: str) -> List[Tuple[str, str]]:
    """把 markdown 切成 [(标题, 正文), ...]。标题前的引言并入第一节。"""
    sections: List[Tuple[str, str]] = []
    cur_title = ""
    cur_lines: List[str] = []
    for line in text.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            if cur_lines:
                sections.append((cur_title, "\n".join(cur_lines).strip()))
            cur_title = m.group(2).strip()
            cur_lines = [line]
        else:
            cur_lines.append(line)
    if cur_lines:
        sections.append((cur_title, "\n".join(cur_lines).strip()))
    return sections


def _is_hard_rule(title: str) -> bool:
    return any(kw in title for kw in _HARD_RULE_KEYWORDS)


def _relevance(title: str, body: str, task_keywords: List[str]) -> int:
    """章节与当前任务的相关度：标题命中关键词权重高，正文命中次之。"""
    blob = title + "\n" + body
    return sum(
        (3 if kw in title else 0) + (1 if kw in blob else 0)
        for kw in task_keywords
        if kw
    )


def _task_keywords(task: str) -> List[str]:
    """中文任务串 → 2-gram / 3-gram + 英文整词，去重后取前 24 个。

    直接按 [\\w\\u4e00-\\u9fff]{2,} 切会把整句中文当成一个词（"测试跑一下"
    变单个 token），几乎匹配不到章节标题。这里补 2/3-gram 让"测试跑一下"
    能拆出「测试」「试跑」「跑一下」等，覆盖真实的中文任务描述。
    """
    out: List[str] = []
    for w in re.findall(r"[\w\u4e00-\u9fff]+", task or ""):
        if re.fullmatch(r"[\u4e00-\u9fff]+", w):
            for n in (2, 3):
                for i in range(len(w) - n + 1):
                    out.append(w[i:i + n])
        elif len(w) >= 2:
            out.append(w)
    seen = set()
    uniq = []
    for k in out:
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    return uniq[:24]


def extract_relevant_sections(text: str, task: str = "", max_chars: int = 2000) -> str:
    """纯函数：从 AGENTS.md 文本里提取与当前任务相关的章节，封顶 max_chars。

    - 硬规则节（测试纪律/回归守卫/硬性约束…）永远入选；
    - 其余节按任务关键词相关度排序，相关度 >0 才入选；
    - 若硬规则已占满预算则截断；不足再补相关节；
    - 无任何命中时退回硬规则节（保证"项目红线"总在上下文里）。
    """
    sections = _split_sections(text or "")
    if not sections:
        return ""
    keywords = _task_keywords(task)

    scored = []
    for title, body in sections:
        hard = _is_hard_rule(title)
        rel = _relevance(title, body, keywords)
        scored.append((title, body, hard, rel))

    chosen: List[str] = []
    used = 0
    # 每节配额：防止单节（如"测试纪律"3581字）吃光整个预算，把其它硬规则挤掉。
    # 硬规则 4 节 + 相关节共享 2KB → 单节上限取 1/3，保证至少 3 节能进来。
    per_section_cap = max(240, max_chars // 3)

    def add(title: str, body: str) -> bool:
        nonlocal used
        room = max_chars - used
        if room <= 0:
            return False
        # body 已含标题行（_split_sections 把标题并进正文），不再重复加 head，
        # 否则会出现「## 硬性约束」两次。空标题（引言段）直接用正文。
        take = min(len(body), per_section_cap, room)
        if take <= 0:
            return False
        block = body[:take]
        chosen.append(block)
        used += len(block)
        return True

    # 第一轮：硬规则节 —— 按【相关度降序 + 原文顺序兜底】，相关的高优先级先入；
    # 每节限额，保证"回归守卫/硬性约束"等不会被"测试纪律"一节挤掉。
    hard_secs = [s for s in scored if s[2]]
    hard_secs.sort(key=lambda s: -s[3])  # 稳定排序：同分保持原文顺序
    for title, body, _hard, _rel in hard_secs:
        add(title, body)

    # 第二轮：相关节（相关度降序）
    if used < max_chars:
        rest = [s for s in scored if not s[2] and s[3] > 0]
        rest.sort(key=lambda s: -s[3])
        for title, body, _hard, _rel in rest:
            if used >= max_chars:
                break
            add(title, body)

    return "\n\n".join(chosen).strip()[:max_chars]


def _env_on(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "off", "false", "no")


def _git_root(start: Path) -> Path:
    """从 start 向上找 .git 所在目录作为 project 遍历终点；没有则到文件系统根。"""
    for d in (start, *start.parents):
        if (d / ".git").exists():
            return d
    return Path(start.anchor)


def discover_files(cwd: Optional[str] = None, config_sources: Optional[List[str]] = None) -> List[Tuple[str, Path]]:
    """纯发现逻辑（不读内容）：返回 [(来源标签, 路径), ...]，按注入顺序。

    顺序 = global → project 近→远 → configured（对齐 OpenCode 的 prompt-cache
    前缀：越跨会话共享的越靠前）。git 根之外的父目录不遍历（避免读到无关的
    上级项目 AGENTS.md），除非没找到 git 根才退到文件系统根。
    """
    out: List[Tuple[str, Path]] = []
    try:
        start = Path(os.path.realpath(cwd or os.getcwd()))
    except Exception:
        return out

    files = _instruction_files()

    # 1. global：~/.config/xiaolei/<文件名>（当前用户全局规矩，跨项目共享）
    if _env_on("XIAOLEI_AGENTS_GLOBAL"):
        base = Path(os.path.expanduser("~/.config/xiaolei"))
        for name in files:
            g = base / name
            if g.is_file():
                out.append(("global", g))

    # 2. project：cwd 向上遍历到 git 根，每一级共有经验文件（子目录规矩也带）
    if _env_on("XIAOLEI_AGENTS_PROJECT"):
        stop = _git_root(start)
        for d in (start, *start.parents):
            for name in files:
                candidate = d / name
                if candidate.is_file():
                    out.append(("project", candidate))
            if d == stop:
                break

    # 3. configured：显式列的路径 / glob（相对路径从 cwd 向上找，对齐 OpenCode match）
    if _env_on("XIAOLEI_AGENTS_CONFIGURED"):
        for src in (config_sources or []):
            expanded = Path(os.path.expanduser(src))
            matches = [expanded] if expanded.is_file() else list(expanded.parent.glob(expanded.name))
            for m in sorted(matches):
                if m.is_file():
                    out.append(("configured", m))

    # 去重（同一路径只留第一次，global 优先）
    seen = set()
    uniq = []
    for label, p in out:
        key = str(p)
        if key not in seen:
            seen.add(key)
            uniq.append((label, p))
    return uniq


def render_diff(path: str, before: str, after: str, max_chars: int = 800) -> str:
    """纯函数：把 AGENTS.md 的内容变化渲染成 diff 块（OpenCode renderUpdate 同款）。

    文件改了不重灌全文，只给 agent 看"这几行变了"，省 token 又精确。
    """
    if before == after:
        return ""
    diff = list(difflib.unified_diff(
        before.splitlines(), after.splitlines(),
        fromfile=f"a/{Path(path).name}", tofile=f"b/{Path(path).name}",
        lineterm="", n=2,
    ))
    text = "\n".join(diff)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…(diff 已截断)"
    return f"<instruction_changed path={path}>\n{text}\n</instruction_changed>"


# 进程内缓存：{path: (mtime, text)} —— 文件改动自动失效，对齐 coordinator 的 mtime
# 同时用于 diff：检测到 mtime 变化时，比对 old text 与 new text 生成 diff 块。
_CACHE: Dict[str, Tuple[float, str]] = {}
_DIFF_PENDING: Dict[str, str] = {}  # path → 上次注入后累积的 diff 文本（注入一次后清空）


def _read_cached(path: Path) -> Tuple[str, Optional[str]]:
    """返回 (全文, 旧文本)。旧文本=None 表示首次读取（无 diff 可比）。"""
    mtime = path.stat().st_mtime
    cached = _CACHE.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1], None
    full = path.read_text(encoding="utf-8", errors="replace")
    old = cached[1] if cached else None
    _CACHE[str(path)] = (mtime, full)
    return full, old


def get_project_rules(task: str = "", cwd: Optional[str] = None, max_chars: int = 2000) -> str:
    """注入用：返回项目规则块（含标题），失败/缺失返回空串。

    完整流程（OpenCode 同款）：
    1. 分层发现 global + project(向上遍历) + configured
    2. 按来源顺序提取相关节，全部拼进 <project_rules>；
    3. 若配置了 DIFF 开关且检测到指令文件变化 → 追加 <instruction_changed> diff 块；
    4. 文件本次会话被删除（缓存在但 disk 没了）→ 追加"指令不再适用"提示。
    """
    if not _env_on("XIAOLEI_PROJECT_RULES"):
        return ""
    # 配置显式来源：环境变量 XIAOLEI_AGENTS_SOURCES（逗号分隔 glob/路径）
    configured = [s.strip() for s in (os.environ.get("XIAOLEI_AGENTS_SOURCES") or "").split(",") if s.strip()]
    files = discover_files(cwd, config_sources=configured)
    sections: List[str] = []
    diffs: List[str] = []
    seen_paths = set()
    try:
        for label, path in files:
            full, old = _read_cached(path)
            seen_paths.add(str(path))
            # 相关节提取（每份文件都能带自己的硬规则 + 相关节）
            body = extract_relevant_sections(full, task, max_chars=max_chars)
            if body:
                src = f"（来自 {label}: {path}）"
                sections.append(f"{src}\n{body}")
            # 热更新 diff：old 非 None 且内容变了 → 注入 diff 而非重灌全文
            if old is not None and old != full and _env_on("XIAOLEI_AGENTS_DIFF"):
                d = render_diff(str(path), old, full)
                if d:
                    diffs.append(d)
    except Exception as e:  # noqa: BLE001
        logger.debug("项目规则读取失败: %s", e)
    # 4. 指令删除：缓存在、disk 没了 → 通知 agent"这些指令不再适用"（OpenCode removed 同款）
    removed = [p for p in _CACHE if p not in seen_paths and not Path(p).exists()]
    if removed and _env_on("XIAOLEI_AGENTS_DIFF"):
        diffs.append(
            "<instruction_removed>\n"
            + "\n".join(f"这些指令不再适用：{p}" for p in removed[:5])
            + "\n</instruction_removed>"
        )
        for p in removed:
            _CACHE.pop(p, None)

    if not sections and not diffs:
        return ""
    block = "<project_rules>\n" + "\n\n".join(sections) + "\n</project_rules>" if sections else ""
    if diffs:
        block += "\n\n" + "\n\n".join(diffs)
    return block


def reset_cache() -> None:
    """测试用：清缓存。"""
    _CACHE.clear()
    _DIFF_PENDING.clear()
