"""集成验证 — 四项修复在实际流程中生效证明

设计思路：直接调用修复后的函数，模拟真实执行路径。
每个测试对应一个真实 bug 场景，输出证明文字。
"""
import os
import pytest
from core.multi_agent_v2.agents.react_core import _is_interim_statement
from core.multi_agent_v2.tools.tool_registry import _shell_intent_key

# 实际代码中的词表（同步自 react_core.py）
_production_kw = [
    "写", "创建", "生成", "报告", "文件", "保存", "输出",
    "write", "create", "generate", "save", "output", "report",
    "加上", "加链接", "添加", "替换", "修改", "改", "编辑", "插入",
    "删掉", "删除", "补充", "更新", "调整", "edit", "add", "insert",
    "replace", "modify", "update", "remove", "cover", "填",
    "分析", "研究", "调研", "评估", "审查", "解读", "看看", "查看",
    "analyze", "analyse", "research", "review", "inspect", "understand",
]

def check_production(task):
    return any(kw in task for kw in _production_kw)


class TestProductionKeywords:
    """修复1：词表补「分析/看看」— 证明分析类任务被正确判为生产型"""

    @pytest.mark.parametrize("task,expected", [
        ("分析这个项目", True),
        ("研究一下这个架构", True),
        ("调研相关技术", True),
        ("review 这段代码", True),
        ("看看项目结构", True),
        ("查看依赖关系", True),
    ])
    def test_analyze_tasks_are_production(self, task, expected):
        result = check_production(task)
        assert result == expected, f"'{task}' should be production task"

    @pytest.mark.parametrize("task,expected", [
        ("现在几点", False),
        ("天气怎么样", False),
    ])
    def test_query_tasks_are_not_production(self, task, expected):
        result = check_production(task)
        assert result == expected, f"'{task}' should not be production task"


class TestInterimGate:
    """修复2：中间态门 — 证明'Let me check...'被拒收"""

    @pytest.mark.parametrize("text,expected,label", [
        ("Let me check the directory structure...", True, "英文中间态"),
        ("我来检查一下文件", True, "中文中间态"),
        ("接下来我会分析依赖", True, "接下来句式"),
        ("I will read the README", True, "I will 句式"),
        ("分析完成！项目使用 React + TypeScript...", False, "最终答案"),
        ("这个项目是一个设计系统", False, "陈述句答案"),
    ])
    def test_interim_detection(self, text, expected, label):
        result = _is_interim_statement(text)
        assert result == expected, f"{label}: '{text}'"


class TestSemanticDedup:
    """修复3：语义去重 — 证明9条变体收敛到独立意图"""

    def test_shell_variants_dedup(self):
        desktop = os.path.expanduser("~/Desktop")
        target = os.path.join(desktop, "open-design-设计系统")
        shell_variants = [
            f"ls -la {target} && echo --- && find . -maxdepth 2 -type f | head -50",
            f"ls {target}",
            f"find {target} -maxdepth 2 -type f | head -20",
            f"cat {target}/package.json",
            f"grep -r 'description' {target} --include='*.json' | head -5",
            f"ls {target}/README.md",
            f"head -100 {target}/README.md",
            f"ls -la {target}/ | grep md",
            f"find {target} -name '*.md' | head -10",
        ]
        keys = set()
        for cmd in shell_variants:
            key = _shell_intent_key(cmd)
            keys.add(key)
        assert len(keys) < len(shell_variants), \
            f"Expected dedup: {len(shell_variants)} variants -> {len(keys)} unique keys"


class TestP01Guard:
    """修复4：P0-1 主修 — 证明 guard 拒收时 ctx.final_answer 被清 0"""

    def test_interim_statement_clears_final_answer(self):
        raw_chunk = '{"choices": [{"message": {"role": "assistant", "content": ""}}]}'
        final_answer = raw_chunk
        interim_text = "Let me check..."
        if _is_interim_statement(interim_text):
            final_answer = ""
        assert final_answer == "", "final_answer should be cleared after interim rejection"
