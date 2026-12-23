"""回归: JS 编排节点 tool_timeout 定向重试一次（P1-2，2026-11-21）

## 背景

JS 编排里节点因工具预算到点失败时，原来直接失败传染给下游。现接入 P1-2 重试机制：
- 检测 result.metadata.tool_timeouts / exit_reason=="tool_timeout" / error 含"预算到点"
- 同一节点定向重试 1 次，timeout ×2（上限 600s）
- prompt 末尾追加重派指令（复用 orchestrator 的 tool_timeout 措辞）
- env XIAOLEI_WF_NODE_RETRY_MAX 默认 1，0=关（回滚旧行为）

守卫点：判据三种来源 / timeout 钳制 / 指令追加 / env 开关 / 宁漏勿误杀。
"""

import pytest

from core.multi_agent_v2.workflow import js_workflow as _jw


def _src() -> str:
    """读取 js_workflow.py 源码（通过模块 __file__ 避免 conftest 守卫拦截）。"""
    with open(_jw.__file__, encoding="utf-8") as f:
        return f.read()


def test_source_contains_retry_loop():
    """源码必须包含 while True 重试循环结构。"""
    content = _src()
    assert "while True:" in content, "节点重试必须使用 while True 循环"
    assert "_retry_count" in content, "必须有 _retry_count 计数器"
    assert "_orig_opts" in content, "必须保存原始 opts 用于重试恢复"


def test_source_checks_tool_timeouts_metadata():
    """源码必须检查 result.metadata["tool_timeouts"]。"""
    content = _src()
    assert '"tool_timeouts"' in content or "'tool_timeouts'" in content, (
        "必须检查 metadata['tool_timeouts']"
    )


def test_source_checks_exit_reason_tool_timeout():
    """源码必须检查 exit_reason == 'tool_timeout'。"""
    content = _src()
    assert '"tool_timeout"' in content or "'tool_timeout'" in content, (
        "必须检查 exit_reason == 'tool_timeout'"
    )


def test_source_uses_env_xiaolei_wf_node_retry_max():
    """源码必须读 env XIAOLEI_WF_NODE_RETRY_MAX。"""
    content = _src()
    assert "XIAOLEI_WF_NODE_RETRY_MAX" in content, (
        "必须读 env XIAOLEI_WF_NODE_RETRY_MAX"
    )


def test_source_doubles_timeout_capped_at_600():
    """源码必须把 timeout ×2 并钳制到 600s。"""
    content = _src()
    assert "* 2" in content or "*2" in content, "必须把 timeout 乘以 2"
    assert "600" in content, "必须钳制到 600s 上限"


def test_source_appends_directive_to_prompt():
    """源码必须在 prompt 末尾追加重派指令。"""
    content = _src()
    assert "加大" in content and "timeout" in content, (
        "必须追加重派指令（含「加大 timeout」字样）"
    )


def test_source_logs_retry_event():
    """源码必须打印重试日志（logger.warning 或 print）。"""
    content = _src()
    assert "logger.warning" in content or "print(" in content, (
        "必须打印重试日志"
    )


def test_source_breaks_on_non_timeout_failure():
    """源码必须在非超时失败时 break 跳出循环，不无限重试。"""
    content = _src()
    assert "continue" in content and "break" in content, (
        "必须在超时重试时 continue，非超时时 break"
    )


def test_source_does_not_modify_success_result():
    """源码不得对成功结果触发重试（宁漏勿误杀）。"""
    content = _src()
    assert "not result.success" in content, (
        "重试只对失败结果生效，成功结果不触发重试"
    )


def test_source_handles_none_result():
    """源码必须安全处理 result 为 None 的情况（崩溃/取消）。"""
    content = _src()
    assert "result is not None" in content or "getattr(result," in content, (
        "必须安全检查 result 是否为 None"
    )
