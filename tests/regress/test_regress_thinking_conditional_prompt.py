"""守卫: 条件 prompt 注入 — thinking 模块仅当 think_mode 开启时注入 (P1)。

## 为什么要有这个

旧 base.txt 无条件包含 thinking 框架，导致所有任务都强制 LLM 在每次工具
调用前写 <thinking> 块。P1 将 thinking 框架移入独立的 system/thinking.txt
模块，仅在 ctx.thinking_mode=True 时注入。

## 守卫什么

1. `system/thinking.txt` 存在
2. `system/base.txt` 不再包含 "## 思考框架"
3. `RunContext.thinking_mode` 默认 False
4. thinking_mode=True 时 modules 包含 "thinking"
5. thinking_mode=False 时 modules 不包含 "thinking"
"""

import os

from core.multi_agent_v2.agents.middleware import RunContext
from core.multi_agent_v2.prompts.builder import get_builder


def test_thinking_txt_exists():
    """system/thinking.txt 文件存在且非空。"""
    builder = get_builder()
    content = builder.load("system/thinking")
    assert "思考框架" in content
    assert "<thinking>" in content
    assert "四个问题" in content


def test_base_txt_no_thinking_framework():
    """base.txt 不再包含 thinking 框架标题。"""
    builder = get_builder()
    content = builder.load("system/base")
    assert "## 思考框架" not in content
    # 保留的简短提醒仍应在
    assert "不要在最终答案中出现 `<thinking>` 块" in content


def test_run_context_thinking_mode_default_false():
    """RunContext.thinking_mode 默认 False。"""
    ctx = RunContext("test task")
    assert ctx.thinking_mode is False


def test_run_context_thinking_mode_settable():
    """RunContext.thinking_mode 可以设为 True。"""
    ctx = RunContext("test task")
    ctx.thinking_mode = True
    assert ctx.thinking_mode is True


def test_thinking_module_injected_when_enabled():
    """thinking_mode=True → modules 包含 thinking。"""
    ctx = RunContext("test task")
    ctx.thinking_mode = True
    # 模拟 react_core 的模块构建逻辑
    modules = ["base"]
    if ctx.thinking_mode:
        modules.append("thinking")
    builder = get_builder()
    assembled = builder.assemble_system(modules)
    assert "思考框架" in assembled


def test_thinking_module_not_injected_when_disabled():
    """thinking_mode=False → modules 不包含 thinking。"""
    ctx = RunContext("test task")
    # thinking_mode 默认 False
    modules = ["base"]
    if ctx.thinking_mode:
        modules.append("thinking")
    assert "thinking" not in modules


def test_base_alone_has_no_thinking_framework():
    """仅加载 base 模块时不包含 thinking 框架。"""
    builder = get_builder()
    assembled = builder.assemble_system(["base"])
    assert "## 思考框架" not in assembled
