"""角色定义加载器 — 从 ~/.xiaolei/roles/*.md 加载角色定义

角色 .md 文件格式：
  # role: <id>
  ## description
  ...
  ## phase_dag
  phase1: <name> — <desc>
  ...
  ## tools_available
  - tool_name: 描述
  ## behavior_rules
  ...
  ## output_spec
  ...
"""
import os
import re
import logging
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)
from dataclasses import dataclass

ROLES_DIR = os.path.expanduser("~/.xiaolei/roles")


@dataclass
class RoleDef:
    id: str
    description: str
    phases: List[Dict[str, str]]  # [{"id":"scan","desc":"..."}, ...]
    tools: List[str]  # tool names
    rules: str
    output_spec: str
    raw: str  # full .md text


# ════════════════════════════════════════════════════════════════
# V1-F4: behavior_rules vs output_spec 矛盾检测 (规则化, 高精度导向)
# 报告 2.1: 两节打架时 LLM 随机采信一套 → "该动手却没动手"。
# 误报防护: "不要/别/禁止…"纠正式措辞、"…时/如果…"条件句不算禁令
# ════════════════════════════════════════════════════════════════
# 无条件"只文字"禁令特征 (出现在 output_spec 的非纠正、非条件行)
_CONFLICT_PHRASE_RE = re.compile(
    r"(?:只|仅)(?:输出|回复|给)(?:出)?\s*(?:文字|文本|方案)"
    r"|最终输出[:：]\s*文字"
    r"|不(?:需要|允许|可以)调用(?:任何)?工具"
    r"|不(?:实际)?修改文件"
)
_NEGATION_PREFIXES = ("不要", "别", "禁止")
_CONDITION_MARKER_PREFIX = ("时", "如果", "仅当", "除非")
# behavior_rules 里的动作类工具指令 ("修改代码用 edit_file" / "创建文件用 write_file")
_ACTION_RULE_RE = re.compile(r"(?:用|使用)\s*(write_file|edit_file|execute_\w+|orchestrate|task)")


def detect_rules_conflict(rules: str, output_spec: str) -> Optional[str]:
    """V1-F4: 返回矛盾的 output_spec 行 (str), 无矛盾返回 None。

    判定: behavior_rules 有动作类工具指令 且 output_spec 某非纠正/非条件行
    出现无条件"只文字"禁令 → 两套指令打架。
    """
    if not rules or not output_spec:
        return None
    # 动作指令扫描: 禁止类行 ("不能使用 write_file…") 不算动作指令 — 只读角色
    # (analyze 等) 的禁令 + "文字返回" 规范是合理组合, 不得误报
    _prohibition_prefixes = ("不能", "禁止", "别", "不要", "避免", "勿")
    has_action_rule = False
    for _rl in rules.split("\n"):
        _rs = _rl.strip().lstrip("-*• ").strip()
        if not _rs or any(_rs.startswith(pfx) for pfx in _prohibition_prefixes):
            continue
        if _ACTION_RULE_RE.search(_rs):
            has_action_rule = True
            break
    if not has_action_rule:
        return None
    for line in output_spec.split("\n"):
        s = line.strip().lstrip("-*• ").strip()
        if not s:
            continue
        if any(s.startswith(pfx) for pfx in _NEGATION_PREFIXES):
            continue  # "不要在应该改文件时只输出文字" 是纠正, 不是禁令
        if any(s.startswith(mk) or (len(s) > 8 and any(mk in s[:8] for mk in _CONDITION_MARKER_PREFIX))
               for mk in _CONDITION_MARKER_PREFIX):
            continue  # "用户只问问题时 → 纯文字回复" 是条件句, 可共存
        m = _CONFLICT_PHRASE_RE.search(s)
        if m:
            return s
    return None


_cache: Dict[str, RoleDef] = {}
_cache_loaded = False


def _parse_role_md(text: str, role_id: str) -> RoleDef:
    desc = _extract_section(text, "description")
    dag = _extract_section(text, "phase_dag")
    tools = _extract_section(text, "tools_available")
    rules = _extract_section(text, "behavior_rules")
    out = _extract_section(text, "output_spec")

    phases = []
    if dag:
        for line in dag.split("\n"):
            m = re.match(r"phase\d+:\s*(\S+)\s*—\s*(.+)", line.strip())
            if m:
                phases.append({"id": m.group(1), "desc": m.group(2)})

    tool_names = []
    if tools:
        for line in tools.split("\n"):
            m = re.match(r"-\s*(\w+)", line.strip())
            if m:
                tool_names.append(m.group(1))

    return RoleDef(
        id=role_id,
        description=desc.strip() if desc else "",
        phases=phases,
        tools=tool_names,
        rules=rules.strip() if rules else "",
        output_spec=out.strip() if out else "",
        raw=text,
    )


def _extract_section(text: str, heading: str) -> str:
    m = re.search(
        rf"^##\s*{re.escape(heading)}\s*$(.+?)(?=^##\s|\Z)",
        text, re.MULTILINE | re.DOTALL
    )
    if m:
        return m.group(1).strip()
    return ""


def load_all() -> Dict[str, RoleDef]:
    global _cache, _cache_loaded
    if _cache_loaded:
        return _cache
    _cache = {}
    if not os.path.isdir(ROLES_DIR):
        logger.warning(f"roles dir not found: {ROLES_DIR}")
        _cache_loaded = True
        return _cache
    for fname in os.listdir(ROLES_DIR):
        if not fname.endswith(".md"):
            continue
        path = os.path.join(ROLES_DIR, fname)
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except Exception as e:
            logger.warning(f"failed to read role {fname}: {e}")
            continue
        role_id = fname[:-3]
        _cache[role_id] = _parse_role_md(text, role_id)
        logger.info(f"loaded role: {role_id} ({len(text)} chars)")
    _cache_loaded = True
    return _cache


def get(role_id: str) -> Optional[RoleDef]:
    roles = load_all()
    return roles.get(role_id)


def build_personality(role_id: str) -> str:
    """从角色定义构建 personality_prompt 字符串

    V1-F4: behavior_rules 与 output_spec 矛盾时 — WARNING 日志 + 动作规则
    排到输出规范之后并附冲突注记 (LLM 对后出现指令权重更高, 不再随机二选一);
    无矛盾时保持原有顺序 (规则在前), 行为零变化。
    """
    role = get(role_id)
    if not role:
        return ""
    conflict = detect_rules_conflict(role.rules, role.output_spec)
    if conflict:
        logger.warning(
            "角色 %s behavior_rules 与 output_spec 矛盾 (冲突行: %s) — "
            "动作规则排后并注记; 建议修正角色文件 output_spec",
            role_id, conflict[:80])
    parts = [f"<role:{role_id}>"]
    if role.description:
        parts.append(role.description)
    if conflict:
        # 矛盾时输出规范在前、动作规则在后
        if role.output_spec:
            parts.append(f"输出规范：\n{role.output_spec}")
        if role.rules:
            parts.append(
                f"规则：\n{role.rules}\n\n"
                f"[冲突注记] 上述输出规范与动作规则冲突 (冲突点: {conflict[:60]}) — "
                f"冲突时以动作规则为准: 该改文件就调 edit_file/write_file 动手, 不只给文字方案。")
    else:
        if role.rules:
            parts.append(f"规则：\n{role.rules}")
        if role.output_spec:
            parts.append(f"输出规范：\n{role.output_spec}")
    parts.append(f"</role:{role_id}>")
    return "\n\n".join(parts)
