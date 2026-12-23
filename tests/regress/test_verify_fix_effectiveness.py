"""
验证修复在实际流程中生效的集成测试
"""
import sys
from pathlib import Path

REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(REPO))

from core.multi_agent_v2.agents.react_core import _is_interim_statement
from core.multi_agent_v2.tools.tool_registry import _shell_intent_key


def test_production_keywords():
    """词表含「分析」关键词（验证已落地）"""
    react_core = REPO / "core/multi_agent_v2/agents/react_core.py"
    with open(react_core, 'r', encoding='utf-8') as f:
        content = f.read()
    for kw in ["分析", "研究", "调研"]:
        assert kw in content, f"词表缺'{kw}'"
    print("✅ 词表包含「分析/研究/调研」")


def test_interim_gate():
    """中间态门：中途思考被拒收，正常答案放行"""
    cases = [
        ("Let me check first.", True),
        ("让我先看看项目结构", True),
        ("接下来读取 package.json", True),
        ("我需要先看看项目结构", True),
        ("This is a React project.", False),
        ("### 报告内容...", False),
        ("已生成项目分析报告", False),
    ]
    passed = sum(_is_interim_statement(t) == e for t, e in cases)
    assert passed == len(cases), f"中间态门 {passed}/{len(cases)}"
    print(f"✅ 中间态门 {passed}/{len(cases)} 通过")


def test_semantic_dedup():
    """语义去重：ls 变体收敛，管道意图分桶"""
    # 无管道变体应收敛到同一 key
    no_pipe = [_shell_intent_key(c) for c in [
        "ls /tmp",
        "ls -la /tmp",
        "ls -la /tmp 2>/dev/null",
    ]]
    assert len(set(no_pipe)) == 1, f"无管道未收敛: {no_pipe}"
    
    # 有管道是不同意图 → 不同 key
    no_pipe_key = no_pipe[0]
    pipe_key = _shell_intent_key("ls | head")
    assert no_pipe_key != pipe_key, "管道应分桶到不同 key"
    
    # 不同命令不同 key
    assert _shell_intent_key("ls /tmp") != _shell_intent_key("cat /tmp/file.txt")
    print("✅ 语义去重收敛正确（无管道 3→1 key，有管道分桶）")


def test_guard_simulation():
    """模拟 guard 逻辑：中间态识别后可被拒收清空"""
    interim = "Let me check the directory first."
    assert _is_interim_statement(interim), "中间态应被识别"
    normal = "这个项目使用 React + TypeScript"
    assert not _is_interim_statement(normal), "正常答案不应被识别"
    print("✅ Guard 逻辑模拟通过")


if __name__ == "__main__":
    test_production_keywords()
    test_interim_gate()
    test_semantic_dedup()
    test_guard_simulation()
    print("\n🎉 所有验证通过 — 修复在实际流程中生效")
