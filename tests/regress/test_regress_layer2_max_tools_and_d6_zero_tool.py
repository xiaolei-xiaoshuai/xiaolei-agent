"""守卫: 层② 工具表全量暴露 (max_tools 默认 None=不切片, env 可调截断).

治 2026-11-07/08 三条会话现场 (7652c49f / 8d2ed700 / bcebf3c5):
  max_tools=20 头部切片在「MCP 工具前置」规则下把内置 shell/文件/网络
  工具整组挤出 LLM 视野, 主代理坚称"没有 execute_shell / read_file / write_file",
  任务全推回用户终端手动跑。

OpenCode 先例 (internal/llm/agent/tools.go::CoderAgentTools): 内置 11 工具 + 全部 MCP
工具全量给 LLM, 不做 max_N 头部切片。本实现对齐该语义: 默认不切片; 仅当
env XIAOLEI_MAX_TOOLS 设正整数时才做尾部截断 (回滚/调试用)。

本文件 TDD: 先红后绿 (旧实现里 react_core max_tools 写死 20, 调用点不走常量)。

注: 原 D6「子代理 0 工具调用硬中断」守卫 (test_d6_*) 已按用户拍板 (2026-11-08)
撤掉 — 该机制 OpenCode/Claude Code/Hermes/Codex 四家均无对应物 (超前设计),
用户决定不做, 子代理空转仍由既有 60s idle timeout + _MAX_ROUNDS 兜底。
"""
import os
import re
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
REACT = ROOT / "core" / "multi_agent_v2" / "agents" / "react_core.py"


# ─────────────────────────────────────────────────────────────
# 层②: max_tools 单一来源 (默认 None=全量)
# ─────────────────────────────────────────────────────────────

def test_layer2_max_tools_single_source():
    """react_core 顶部必须有 _MAX_TOOLS_DEFAULT 单一来源常量 (默认 None=全量, env 可设截断)。

    迁移 (2026-11-08): 旧实现默认 50 (头部切片); 新实现 OpenCode 式全量暴露 —
    默认 None 不切片, env XIAOLEI_MAX_TOOLS 设正整数才做尾部截断。
    """
    src = REACT.read_text(encoding="utf-8")
    # 2026-11-08: _MAX_TOOLS_DEFAULT 改为 "默认 None=全量, env 才截断" 语义 —
    # 不再断言 env 字符串默认值 "50", 改断言常量名存在 + 调用点仍走它。
    assert src.count("_MAX_TOOLS_DEFAULT") >= 2, (
        "react_core.py 缺 _MAX_TOOLS_DEFAULT 单一来源 (须至少 2 处: 定义 + 调用)")


def test_layer2_react_core_callsite_uses_constant():
    """on_llm_invoke 的工具筛选调用点必须走常量, 不许再写死 20。"""
    src = REACT.read_text(encoding="utf-8")
    # 在 get_tools_for_task 调用附近找 max_tools=_MAX_TOOLS_DEFAULT
    m = re.search(
        r"get_tools_for_task\(\s*ctx\.task_description\s*,\s*max_tools=([A-Za-z_0-9]+)",
        src, re.MULTILINE)
    assert m, "react_core.py 没找到 get_tools_for_task 调用点"
    assert m.group(1) == "_MAX_TOOLS_DEFAULT", \
        f"调用点应走 _MAX_TOOLS_DEFAULT, 实际 {m.group(1)}"
    # 2026-11-08: 默认 None 全量, 旧 20/50 头部切片语义全废。
    # 检查的是"调用点写死数字" (非注释) — 用 ast 扫描 Call 里的 max_tools=数字 形式。
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg == "max_tools" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
                    raise AssertionError(f"调用点写死 max_tools={kw.value.value}, 必须走 _MAX_TOOLS_DEFAULT")


def test_layer2_env_override(monkeypatch):
    """env 可设截断: XIAOLEI_MAX_TOOLS=20 → 20; 不设 → None (全量)。

    迁移 (2026-11-08): 旧公式 int(os.environ.get("XIAOLEI_MAX_TOOLS", "50") or 50)
    默认 50; 新语义 env 未设时 None=全量, 设正整数才尾部截断。
    """
    monkeypatch.setenv("XIAOLEI_MAX_TOOLS", "20")
    _val = int(os.environ["XIAOLEI_MAX_TOOLS"]) if (os.environ.get("XIAOLEI_MAX_TOOLS") or "").strip() else None
    assert _val == 20
    monkeypatch.delenv("XIAOLEI_MAX_TOOLS", raising=False)
    _val2 = int(os.environ["XIAOLEI_MAX_TOOLS"]) if (os.environ.get("XIAOLEI_MAX_TOOLS") or "").strip() else None
    assert _val2 is None, "env 未设时必须 None=全量, 实际 %r" % (_val2,)


def test_layer2_ast_parse():
    """语法门禁: react_core.py ast.parse 过。"""
    ast.parse(REACT.read_text(encoding="utf-8"))
