"""回归: MCP 不可用时的替代工具指引 (全量暴露语义配套).

2026-11-08: 全量暴露 (内置恒定 + MCP 追加) 之后, 模型仍可能先调 MCP 工具,
连接失败只回 "❌ MCP 服务器不可用" 会让它断言 "做不了". 内置工具其实都在,
必须拼上替代指引 (read_file/execute_shell/fetch_url...). 对齐 OpenCode 软错误
+ 内置恒在语义.

守卫:
  1) _MCP_UNAVAILABLE_HINT 常量存在且含关键内置工具名 (read_file/execute_shell/fetch_url)
  2) get_handler 的 MCP 不可用分支实际拼上该 hint (不丢字)
  3) 沙盒拒绝 hint (outside allowed directories) 仍保留 (旧守卫不回退)
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
REG = ROOT / "core" / "multi_agent_v2" / "tools" / "tool_registry.py"


def test_mcp_unavailable_hint_constant_defined():
    src = REG.read_text(encoding="utf-8")
    assert "_MCP_UNAVAILABLE_HINT" in src, "缺 _MCP_UNAVAILABLE_HINT 常量"
    for t in ("read_file", "execute_shell", "fetch_url"):
        assert t in src, f"registry 里整体缺内置工具 {t} (指引依赖它们)"


def test_mcp_unavailable_branch_appends_hint():
    """不可用分支必须把 _MCP_UNAVAILABLE_HINT 拼进返回文本."""
    src = REG.read_text(encoding="utf-8")
    # 不可用分支 return 行必须同时出现 "不可用" 与 hint 引用
    m = re.search(r"if not connected:.*?_MCP_UNAVAILABLE_HINT", src, re.DOTALL)
    assert m, "MCP 不可用分支没拼 _MCP_UNAVAILABLE_HINT (全量暴露后必回退, 模型会断言做不了)"
    # 且分支语义仍在 (return "❌ MCP 服务器 ... 不可用")
    assert "MCP 服务器" in src and "不可用" in src, "不可用文案丢失"


def test_sandbox_denied_hint_still_present():
    """旧守卫不回退: outside allowed directories 仍补 _MCP_SANDBOX_DENIED_HINT."""
    src = REG.read_text(encoding="utf-8")
    assert "_MCP_SANDBOX_DENIED_HINT" in src, "缺 _MCP_SANDBOX_DENIED_HINT (旧守卫)"
    m = re.search(r"\"outside allowed directories\" in result", src)
    assert m, "outside allowed directories 补 hint 分支丢失"
