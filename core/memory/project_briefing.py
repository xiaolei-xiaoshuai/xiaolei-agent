"""项目护照（工程化能力档2，2026-12-04）。

对标 OpenCode 子代理"带地图上路"：任务下发时把项目级工程知识（技术栈 /
测试命令 / 目录红线 / 参考写法）结构化打包，注入子代理 prompt，避免
"每次重新摸索"。与档1 的 AGENTS.md 规则注入互补：档1 给通用共识，
档2 给针对当前项目的可执行地图。

纯函数 + 只读文件系统，不依赖 LLM / MCP / 具体工具注册，便于单测。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

# 测试/验收命令特征（AGENTS.md 里常见的行）
_TEST_CMD_RE = re.compile(
    r"(?:scripts/[^\s`]+\.sh|[./]?venv/bin/python[^\s`]*|python[3]?\s+-m\s+pytest|"
    r"pytest|npm\s+test|make\s+test|unittest\s+discover|run_tests\.sh)"
)
# 目录/文件红线（"别动 X" / "禁止 X" / "X 是红线"）
_BOUNDARY_RE = re.compile(
    r"(?:禁止|别动|不许|不得|红线|勿改|只读)[^\n。；]{0,40}|"
    r"[^\n。；]{0,30}(?:红线|禁止修改|不许改)"
)
# 反引号里的路径 —— 参考写法 / 入口文件
_BACKTICK_PATH_RE = re.compile(r"`([^`\n]{1,80})`")

# 技术栈文件 → 语言/框架标签
_STACK_FILES = {
    "pyproject.toml": "Python", "setup.py": "Python", "requirements.txt": "Python",
    "package.json": "Node/npm", "Cargo.toml": "Rust", "go.mod": "Go",
    "pom.xml": "Java/Maven", "Makefile": "make", "AGENTS.md": "AGENTS.md 约定",
}


def _find_agents_md(cwd: str) -> Optional[Path]:
    start = Path(os.path.realpath(cwd))
    for d in (start, *start.parents):
        p = d / "AGENTS.md"
        if p.is_file():
            return p
    return None


def extract_test_commands(agents_text: str, limit: int = 6) -> List[str]:
    """从 AGENTS.md 抽测试命令（去重、保序、截短）。"""
    out: List[str] = []
    for line in (agents_text or "").splitlines():
        m = _TEST_CMD_RE.search(line)
        if not m:
            continue
        cmd = m.group(0).strip()
        if cmd not in out:
            out.append(cmd)
        if len(out) >= limit:
            break
    return out


def extract_boundaries(agents_text: str, limit: int = 8) -> List[str]:
    """从 AGENTS.md 抽目录/文件红线（整条列表项，清理 markdown 符号）。

    真实 AGENTS.md 的硬规则是 markdown 列表项（粗体 + 行内代码路径），
    旧的正则从中间截断会得到"不许回来**"这种断章碎片。这里按整行取，
    去掉 markdown 粗体符号、行内代码符号和列表符，保留完整语义。
    """
    out: List[str] = []
    # 只从"硬规则章节"（测试纪律/回归守卫/硬性约束/唯一网端…）取列表项。
    # 全文件搜"禁止/不许/红线"会把普通叙述句（如"不许回来；守卫 tests/..."）
    # 误当红线 —— 那些是历史 bug 复盘，不是可执行边界。
    try:
        from .project_context_loader import _split_sections, _is_hard_rule
        sections = _split_sections(agents_text or "")
        hard_bodies = [body for title, body in sections if _is_hard_rule(title)]
    except Exception:
        hard_bodies = [agents_text or ""]
    for body in hard_bodies:
        for line in body.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if not _BOUNDARY_RE.search(stripped):
                continue
            # 兼容列表项（真实 AGENTS.md）与硬规则节里的普通短行（测试样本）
            seg = re.sub(r"^[-*+]\s+", "", stripped)
            seg = seg.replace("**", "").replace("`", "").strip()
            if len(seg) < 6:
                continue
            if seg not in out:
                out.append(seg[:120])
            if len(out) >= limit:
                return out
    return out


# 只有带这些"参考/照抄"信号的反引号路径才算参考写法，避免把 flaky 清单误当范式
_REF_SIGNAL_RE = re.compile(r"参考|照抄|仿|范式|写法|参考写法|example|参照", re.I)


def extract_reference_files(agents_text: str, limit: int = 8) -> List[str]:
    """从 AGENTS.md 抽"参考写法"文件：只在带参考信号的**行**里取反引号路径。

    真实 AGENTS.md 的 flaky 清单里也有一堆反引号路径（`tests/perf_guards/...`），
    旧版全文件抓会把它们误当"参考写法"。收紧到"参考/照抄/仿"信号行。
    """
    out: List[str] = []
    for line in (agents_text or "").splitlines():
        if not _REF_SIGNAL_RE.search(line):
            continue
        for m in _BACKTICK_PATH_RE.finditer(line):
            tok = m.group(1)
            if "/" in tok and re.search(r"\.(py|md|js|ts|tsx|json|sh|yml|yaml|toml)\b", tok):
                if tok not in out:
                    out.append(tok)
                if len(out) >= limit:
                    return out
    return out


def detect_stack(cwd: str) -> List[str]:
    """轻量探测项目根的技术栈文件（不读文件正文，只看存在性）。"""
    found: List[str] = []
    try:
        for name, label in _STACK_FILES.items():
            if (Path(cwd) / name).exists() and label not in found:
                found.append(label)
    except Exception:
        pass
    return found


def build_project_briefing(cwd: Optional[str] = None, agents_text: Optional[str] = None) -> Dict[str, Any]:
    """构造项目护照 dict。agents_text 显式传入时优先（便于测试/复用）。"""
    cwd = os.path.realpath(cwd or os.getcwd())
    if agents_text is None:
        p = _find_agents_md(cwd)
        try:
            agents_text = p.read_text(encoding="utf-8", errors="replace") if p else ""
        except Exception:
            agents_text = ""
    return {
        "cwd": cwd,
        "stack": detect_stack(cwd),
        "test_commands": extract_test_commands(agents_text),
        "boundaries": extract_boundaries(agents_text),
        "reference_files": extract_reference_files(agents_text),
        "has_agents_md": bool(agents_text),
    }


def format_briefing_block(briefing: Dict[str, Any]) -> str:
    """渲染成注入子代理 prompt 的文本块。无实质内容时返回空串。"""
    if not briefing or not any(
        briefing.get(k) for k in ("stack", "test_commands", "boundaries", "reference_files")
    ):
        return ""
    lines = ["<project_briefing>", "这是当前项目的工作地图（开工前先扫一眼）："]
    if briefing.get("cwd"):
        lines.append(f"- 项目目录: {briefing['cwd']}")
    if briefing.get("stack"):
        lines.append("- 技术栈: " + ", ".join(briefing["stack"]))
    if briefing.get("test_commands"):
        lines.append("- 验收命令: " + "; ".join(briefing["test_commands"]))
        lines.append("  动完文件 MUST 真跑上面命令之一，拿到通过输出才算完成。")
    if briefing.get("boundaries"):
        lines.append("- 目录/文件红线: " + " | ".join(briefing["boundaries"][:6]))
    if briefing.get("reference_files"):
        lines.append("- 参考写法（先读再仿，别另起炉灶）: " + ", ".join(briefing["reference_files"][:6]))
    lines.append("</project_briefing>")
    return "\n".join(lines)


def get_briefing_block(cwd: Optional[str] = None) -> str:
    """便捷入口：构造 + 渲染，失败静默返回空串。"""
    try:
        return format_briefing_block(build_project_briefing(cwd))
    except Exception:
        return ""
