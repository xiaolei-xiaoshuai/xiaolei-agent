"""报告完整性检查 + 产出路径解析 (T8: 2026-09-20 百度热搜假成功事件)

背景 (证据: ~/.xiaolei/sessions c2e09474f1cf / 8689441d1633):
  1. LLM "先写骨架" 策略落盘 5 个空 <!-- SECTION --> 占位, write_file 却报 ✅
     → 空壳文件被当成品交付, 且回退生成分支因"报告文件已存在"被跳过。
  2. 追问时回退分支把用户抱怨原文 (含路径+反引号) 弱清洗成文件名
     → 产出 `_Users_..._html_这.html` 垃圾文件, 原文件始终没人修。

两个工具:
  - empty_report_sections / report_incomplete_on_disk / find_incomplete_report
      write_file 写后校验 (tool_registry) 与回退触发条件 (react_core) 共用。
  - resolve_report_target_path
      报告产出路径单一入口: 任务含显式 .html 路径 → 原地修复该文件;
      否则固定名 analysis_report_YYYYMMDD_HHMM.html (禁止取用户原文)。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import List, Optional

_SECTION_RE = re.compile(r'<!--\s*SECTION:\s*(.*?)\s*-->', re.S)
_HTML_COMMENT_RE = re.compile(r'<!--.*?-->', re.S)
# 显式路径: /abs/path.html 或 ~/Desktop/x.html; 路径字符排除空白/反引号/引号/尖括号
_EXPLICIT_PATH_RE = re.compile(r'((?:~|/)[^\s`"\'<>\\]*?\.(?:html?))', re.I)


def empty_report_sections(html_text: str) -> List[str]:
    """返回 html_text 中未填充的 SECTION 名称 (空列表 = 完整或非 SECTION 报告)。

    仅对含 <!-- SECTION: xxx --> 占位的 HTML 有约束。
    占位之间的片段剥离注释后仍有非空白内容 = 已填充。
    """
    text = html_text or ""
    matches = list(_SECTION_RE.finditer(text))
    if not matches:
        return []
    empty: List[str] = []
    for i, sec in enumerate(matches):
        start = sec.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        chunk = text[start:end]
        if i + 1 == len(matches):
            # 末段: <footer> 与文档闭合标签属于骨架壳, 不算 section 内容
            _fm = re.search(r"<footer\b", chunk, re.I)
            if _fm:
                chunk = chunk[: _fm.start()]
        body = _HTML_COMMENT_RE.sub("", chunk)
        # 纯标签残留 (</div></body></html> 等) 不计为内容
        body = re.sub(r"</?[a-zA-Z][^>]*>", "", body).strip()
        if not body:
            empty.append((sec.group(1) or f"SECTION#{i + 1}").strip())
    return empty


def section_gate_message(html_content: str) -> str:
    """发现未填充 SECTION → 返回可行动的失败消息; 无问题 → 返回 ''。

    write_file 的三个出口共用 (写后校验 / 磁盘同内容早退 / 写历史缓存早退),
    防止"空骨架重放"绕过门禁。
    """
    empty = empty_report_sections(html_content)
    if not empty:
        return ""
    return (
        f"❌ 报告 section 未填充 ({len(empty)} 个空): {', '.join(empty[:8])}。"
        f"当前落盘内容仅为骨架, 不得视为交付完成。"
        f"请继续: 用 write_file(force=true, 完整内容) 或 edit_file 填充每个空 section, 再写入校验。"
    )


def report_incomplete_on_disk(path: str) -> bool:
    """path 处的 HTML 报告是否存在未填充 SECTION (文件不可读/不存在 → False, 由调用方兜底判断)"""
    if not path or not str(path).endswith((".html", ".htm")):
        return False
    try:
        with open(path, encoding="utf-8") as f:
            return bool(empty_report_sections(f.read()))
    except OSError:
        return False


def find_incomplete_report(tool_results: Optional[List[dict]]) -> Optional[str]:
    """最近一次成功 HTML 报告写入若仍有空 SECTION → 返回该路径, 否则 None。

    语义: 只看**最后一次**成功 html 写入 — 若它完整, 说明 agent 最新动作已产出
    完整报告 (更早的空壳已被覆盖), 不触发回退。
    tool_results 条目形如 {"tool_call": {...}, "success": bool};
    tool_call 兼容两种形态: 归一化 ({"name","arguments":{...}}) 与
    LLM 原始 ({"function": {"name","arguments":"<json>"}})。
    """
    last_html_path: Optional[str] = None
    for tr in tool_results or []:
        if not isinstance(tr, dict) or not tr.get("success"):
            continue
        tc = tr.get("tool_call") or {}
        name = tc.get("name") or (tc.get("function") or {}).get("name")
        if name != "write_file":
            continue
        args = tc.get("arguments")
        if args is None:
            args = (tc.get("function") or {}).get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (json.JSONDecodeError, TypeError):
                args = {}
        p = str((args or {}).get("path", ""))
        if p.endswith((".html", ".htm")):
            last_html_path = p
    if last_html_path is None:
        return None
    return last_html_path if report_incomplete_on_disk(last_html_path) else None


def resolve_report_target_path(task_description: str, desktop_dir: Optional[str] = None) -> str:
    """报告产出目标路径 (模块 docstring 规则)。desktop_dir 可注入 (测试 hermetic)。"""
    desktop_dir = desktop_dir or os.path.expanduser("~/Desktop")
    m = _EXPLICIT_PATH_RE.search(task_description or "")
    if m:
        p = os.path.expanduser(m.group(1).strip())
        if os.path.dirname(p):
            return p
    ts = time.strftime("%Y%m%d_%H%M")
    return os.path.join(desktop_dir, f"analysis_report_{ts}.html")
