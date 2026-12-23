"""守卫: 子代理 handoff 认知交接块 — task() 返回 dict 结构化字段 + 认知块生成.

根因 (12:21 事故 3dc8de08 复盘):
  主代理拿到子代理失败信息 = 543 字符 dict repr (票 B 修前连 session_id 都丢了),
  修后能拿到 output XML, 但内容仍是「行为账本」(读了哪些文件/止于哪个态),
  不是「认知状态」(知道了什么/结论到哪/还差什么)。主代理要么重派(从头烧),
  要么自己全量重读 13 份(烧两遍) —— 缺的是子代理的认知交接。

修法 (方案 P0, 2026-10-29 用户拍板):
  1. task() 返回 dict 加结构化字段: state / session_id / did_read / did_write / handoff
     —— XML 信封降级为 LLM 渲染层, 结构化字段永远在, 格式化器再怎么截都不丢钥匙。
  2. handoff 认知块: {known: [...], open: [...], next: [...]}, 由 LLM 浓缩生成,
     拿不到 LLM → 机械兜底(原任务 + did_read/did_write 计数 + 终态, 零臆测)。
  3. 门控: XIAOLEI_HANDOFF_MODE=auto|full|off (默认 auto = 失败必出, 成功也出;
     off = 回滚老行为只出 XML)。
  4. 红线: 机械兜底永不把 success 翻 True (沿用现有红线)。

守卫 (TDD 先红后绿, 同一 commit):
"""
from __future__ import annotations

import os


def _set_mode(monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("XIAOLEI_HANDOFF_MODE", raising=False)
    else:
        monkeypatch.setenv("XIAOLEI_HANDOFF_MODE", mode)


class TestTaskReturnDictStructured:
    """1) task() 返回 dict 带结构化字段 (state/session_id/did_read/did_write/handoff)."""

    def test_task_result_has_structured_fields(self, monkeypatch):
        """task 结果 dict 必须带 handoff 字段 (dict, 含 known/open/next 键位)."""
        _set_mode(monkeypatch, None)  # 默认 auto
        from core.multi_agent_v2.agents.subagent import spawn

        # 直接单测 _build_handoff_v2 (P0 新增的 v2 认知块构造器),
        # 不跑完整 task() (需要 LLM + session manager, 超出单测面)
        v2 = spawn._build_handoff_v2(
            state="error",
            session_id="abc123def456",
            did_read=["/tmp/a.md", "/tmp/b.md"],
            did_write=[],
            task_text="精读 13 份报告",
            error="子代理未返回有效结果",
            mechanical=True,  # 走机械兜底路径 (无 LLM)
        )
        assert v2 is not None
        assert v2["session_id"] == "abc123def456"
        assert v2["state"] == "error"
        for key in ("known", "open", "next"):
            assert key in v2, f"handoff v2 缺 {key} 键"

    def test_mechanical_fallback_no_success_flip(self, monkeypatch):
        """机械兜底 handoff 不得含 success=True 标记 (红线)."""
        _set_mode(monkeypatch, None)
        from core.multi_agent_v2.agents.subagent import spawn
        v2 = spawn._build_handoff_v2(
            state="error", session_id="s1", did_read=["/x.md"], did_write=[],
            task_text="t", error="err", mechanical=True,
        )
        # 机械兜底: known 里有事实 (读了 1 份), 但不能出现 "任务成功" 类臆测
        joined = " ".join(map(str, v2["known"] + v2["open"] + v2["next"]))
        assert "成功" not in joined or "未成功" in joined


class TestHandoffModeGate:
    """2) XIAOLEI_HANDOFF_MODE 门控: auto / full / off."""

    def test_off_mode_skips_v2_handoff(self, monkeypatch):
        """off → 不出 v2 认知块 (回滚路径)."""
        _set_mode(monkeypatch, "off")
        from core.multi_agent_v2.agents.subagent import spawn
        v2 = spawn._build_handoff_v2(
            state="error", session_id="s1", did_read=[], did_write=[],
            task_text="t", error="err", mechanical=True,
        )
        assert v2 is None  # off 模式构造器直接返回 None

    def test_mode_read_from_env(self, monkeypatch):
        """门控值读取单一来源 (spawn 模块级函数/常量)."""
        _set_mode(monkeypatch, "full")
        from core.multi_agent_v2.agents.subagent import spawn
        assert spawn._handoff_mode() in ("auto", "full", "off")
        _set_mode(monkeypatch, None)
        assert spawn._handoff_mode() == "auto"  # 默认 auto


class TestStructuredSurvivesTruncation:
    """4) 格式化器截断后, 结构化交接字段仍完整可见 (12:21 事故真正的断点)。"""

    def test_footer_survives_head_tail_truncation(self, monkeypatch):
        """正文超 max_content 被截断时, session_id / known 必须仍在格式化结果里。"""
        from core.multi_agent_v2.agents.tool_evaluator import format_tool_result

        _long_body = "读文件内容" * 3000  # 远超 max_content, 保证中段被省略
        result = {
            "success": False,
            "output": (
                '<task id="1b31047c" state="error">\n'
                f"<summary>{_long_body}</summary>\n"
                '<subagent_handoff><cognitive_handoff>'
                "<known>这段会被截断吃掉</known></cognitive_handoff></subagent_handoff>\n"
                "</task>"
            ),
            "state": "error",
            "session_id": "1b31047c",
            "did_read": ["/a.md", "/b.md"],
            "did_write": [],
            "handoff": {
                "state": "error",
                "session_id": "1b31047c",
                "known": ["简化线 9 commit 已合 main"],
                "open": ["⑦⑧⑩ 复跑未收口"],
                "next": ["基于 known 直接写整理报告"],
            },
        }
        text = format_tool_result("task", result, False, {"description": "精读 13 份"})

        assert "1b31047c" in text, "session_id 被截断吃掉 = 主代理丢了查询钥匙"
        assert "[结构化交接]" in text
        assert "简化线 9 commit 已合 main" in text, "known 结论必须逃逸截断"
        assert "⑦⑧⑩ 复跑未收口" in text
        assert "read_agent_history" in text

    def test_footer_absent_for_non_task_dict(self):
        """普通工具失败 dict (无 sid/handoff/读写) 不加脚注, 零回归。"""
        from core.multi_agent_v2.agents.tool_evaluator import format_tool_result

        text = format_tool_result("read_file", {"error": "文件不存在"}, False, {})
        assert "[结构化交接]" not in text
        assert "错误: 文件不存在" in text


class TestTaskDictExposesHandoff:
    """3) task() 返回的 dict 顶层带 handoff 键 (LLM 渲染层之外的结构化主通道)."""

    def test_task_result_dict_has_handoff_key(self, monkeypatch):
        """源码级: task() 返回 dict 构造处含 'handoff' 键位 (不跑完整 task, 避免 LLM 依赖)."""
        _set_mode(monkeypatch, None)
        import inspect
        from core.multi_agent_v2.agents.subagent import spawn
        src = inspect.getsource(spawn.task)
        assert '"handoff"' in src or "'handoff'" in src, (
            "task() 返回 dict 必须带 handoff 键 (结构化字段, XML 降级为渲染层)"
        )
        # 结构化字段: state / session_id / did_read / did_write 至少 4 个
        for key in ("state", "session_id", "did_read", "did_write"):
            assert key in src, f"task() 返回 dict 缺结构化字段 {key}"
