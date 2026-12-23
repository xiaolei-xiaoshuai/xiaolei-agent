"""core 层轻量 UI 组件 — 终端反馈 (spinner/进度), 供 ReAct 主循环等引擎侧使用

O1 分层修复: 引擎不再 import cli.* — 无状态的终端反馈组件放这里,
cli 展示层组件 (Rich Live 面板等) 仍留在 cli/。
"""
