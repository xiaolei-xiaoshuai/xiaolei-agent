# tests/regress/test_regress_v1_stm_tool_inject.py
"""V1-F2 回归守卫 — STM 工具流水"压缩注入"而非整条排除

诊断报告 1.2: 修复 B4 把 role=tool 条目整条排除出 LLM 注入,
LLM 看不到自己之前调过什么工具/写了什么文件 → 每轮"失忆"。
修复: get_context(include_tool=True) 时工具流水以压缩单行形式参与注入:
  - 成功 → "[tool] name ✅" (不留 300 字结果全文)
  - 失败 → "[tool] name ❌ 错误前80字"
  - 连续同名工具 → 合并 "[tool] name ×N"
默认 (include_tool 缺省 False) 保持 B4 旧行为, 不影响其他调用方。

hermetic: MEMORY_ROOT 重定向到 tmp_path, 不碰 ~/.小雷版小龙虾。
"""
import pytest

import core.memory.short_term_memory as stm_mod
from core.memory.short_term_memory import ShortTermMemoryManager


@pytest.fixture()
def stm(tmp_path, monkeypatch):
    monkeypatch.setattr(stm_mod, "MEMORY_ROOT", tmp_path)
    # tool_result_keep 拉高, 避免 micro-compact 删测试写入的工具流水
    return ShortTermMemoryManager(tool_result_keep=500)


def _tool_line(tool_name, ok=True, err=""):
    """复刻 coordinator._stm_summary 的写入格式"""
    if ok:
        return f"[工具执行: {tool_name}] 结果文本{tool_name}1234567890"
    return f"[工具执行: {tool_name}] 失败: {err}"


class TestToolFlowCompressedInjection:
    def test_tool_lines_injected_when_opted_in(self, stm):
        uid = "v1_tool_user"
        stm.add(uid, "user", "分析一下项目")
        stm.add(uid, "tool", _tool_line("read_file"))
        stm.add(uid, "assistant", "好的, 我读了 main.py")
        ctx = stm.get_context(uid, include_tool=True)
        tool_lines = [m for m in ctx if m["role"] == "tool"]
        assert tool_lines, "include_tool=True 时 role=tool 流水必须参与注入"
        assert any("read_file" in m["content"] and "✅" in m["content"] for m in tool_lines), \
            f"成功工具应是压缩单行 [tool] name ✅, 实际: {tool_lines}"
        # 压缩: 不得携带 300 字结果全文
        assert all("结果文本" not in m["content"] for m in tool_lines), \
            "成功工具行不应携带结果全文 (压缩失败)"

    def test_consecutive_same_tool_merged(self, stm):
        uid = "v1_merge_user"
        stm.add(uid, "user", "搜代码")
        stm.add(uid, "tool", _tool_line("search_files"))
        stm.add(uid, "tool", _tool_line("search_files"))
        stm.add(uid, "tool", _tool_line("search_files"))
        ctx = stm.get_context(uid, include_tool=True)
        tool_lines = [m for m in ctx if m["role"] == "tool"]
        assert len(tool_lines) == 1, \
            f"连续 3 次同名工具应合并为 1 行, 实际: {tool_lines}"
        assert "×3" in tool_lines[0]["content"], f"合并行应带 ×N 计数: {tool_lines[0]['content']}"

    def test_failed_tool_keeps_error_head(self, stm):
        uid = "v1_fail_user"
        stm.add(uid, "user", "跑个命令")
        stm.add(uid, "tool", _tool_line("execute_shell", ok=False, err="Permission denied"))
        ctx = stm.get_context(uid, include_tool=True)
        tool_lines = [m for m in ctx if m["role"] == "tool"]
        assert tool_lines, "失败工具流水必须注入"
        assert "❌" in tool_lines[0]["content"], f"失败行应带 ❌: {tool_lines[0]['content']}"
        assert "Permission denied" in tool_lines[0]["content"], "失败行应保留错误摘要"

    def test_mixed_success_failure_group(self, stm):
        uid = "v1_mixed_user"
        stm.add(uid, "user", "搜 + 再搜")
        stm.add(uid, "tool", _tool_line("search_files"))
        stm.add(uid, "tool", _tool_line("search_files", ok=False, err="超时"))
        ctx = stm.get_context(uid, include_tool=True)
        tool_lines = [m for m in ctx if m["role"] == "tool"]
        assert len(tool_lines) == 1, f"连续同名工具(成败混合)应合并 1 行: {tool_lines}"
        assert "❌" in tool_lines[0]["content"], "混合组只要含失败就标 ❌"
        assert "超时" in tool_lines[0]["content"], "混合组保留首个错误摘要"

    def test_default_behavior_keeps_b4_exclusion(self, stm):
        """默认 include_tool=False 保持 B4: role=tool 不注入 (其他调用方零影响)"""
        uid = "v1_default_user"
        stm.add(uid, "user", "hi")
        stm.add(uid, "tool", _tool_line("read_file"))
        ctx = stm.get_context(uid)
        assert not [m for m in ctx if m["role"] == "tool"], \
            "默认行为必须保持 B4 排除, 不能波及其他调用方"

    def test_unparseable_body_falls_back_safe(self, stm):
        """非 _stm_summary 格式的历史工具条目: 截断兜底, 不崩溃不泄漏全文"""
        uid = "v1_fallback_user"
        stm.add(uid, "user", "hi")
        stm.add(uid, "tool", "旧格式流水" * 100)
        ctx = stm.get_context(uid, include_tool=True)
        tool_lines = [m for m in ctx if m["role"] == "tool"]
        assert tool_lines, "旧格式工具条目也应注入 (兜底截断)"
        assert len(tool_lines[0]["content"]) < 200, "兜底行应截断到短长度"
