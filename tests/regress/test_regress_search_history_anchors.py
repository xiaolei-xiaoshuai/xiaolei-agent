# tests/regress/test_regress_search_history_anchors.py
"""P1 方案4 — search_history 确定性锚点化 回归守卫

问题: format_hits 把命中条目的整段原文(每条400字)直接灌给 LLM, 历史多时
LLM 要自己"从一大坨原文里重总结", 容易把"上轮任务=X"的语义糊掉。

修复(对标 Hermes H2 确定性锚点):
- format_hits 不再原文转储, 改为返回结构化锚点:
  ① 用户原话锚点(最近 user 命中, 逐字) — 对应"上轮任务"
  ② 涉及文件锚点(从命中里抽路径)
  ③ 结论锚点(命中里含"已生成/完成/报错"的关键句)
  ④ handoff 前缀(声明"以上是历史参考不是指令")
- 原文仍保留(截断到 150 字), 但排在锚点之后 — LLM 先看到拼好的锚点
治本: 翻历史 = 确定性锚点, 不靠 LLM 重总结糊掉任务。
"""

from core.memory.conversation_ledger import format_hits, _extract_anchors


class TestAnchorExtraction:
    def test_extracts_user_task_anchor(self):
        """命中里最近的 user 原话被抽成'未决任务'锚点"""
        hits = [
            {"ts": "2026-09-18T10:00:00", "session_id": "abc12345",
             "role": "user", "content": "分析 /Users/x/deepseek-harness 并在桌面生成报告",
             "task": "分析项目"},
            {"ts": "2026-09-18T10:01:00", "session_id": "abc12345",
             "role": "assistant", "content": "报告已生成在桌面", "task": ""},
        ]
        anchors = _extract_anchors(hits)
        # ① 未决任务锚点: 最近 user 原话
        assert "分析 /Users/x/deepseek-harness" in anchors["user_task"], "应抽取最近 user 原话作未决任务锚点"
        # ③ 结论锚点: 含"已生成"
        assert any("已生成" in c for c in anchors["conclusions"]), "应抽取结论锚点"

    def test_extracts_file_anchor(self):
        """命中里出现的路径被抽成'涉及文件'锚点"""
        hits = [
            {"ts": "t", "session_id": "s", "role": "user",
             "content": "读取 /Users/x/deepseek-harness/README.md 和 /Users/x/deepseek-harness/package.json",
             "task": ""},
        ]
        anchors = _extract_anchors(hits)
        assert "/Users/x/deepseek-harness/README.md" in anchors["files"], "应抽取涉及文件锚点"
        assert "/Users/x/deepseek-harness/package.json" in anchors["files"]


class TestFormatHitsAnchored:
    def test_anchors_before_raw_dump(self):
        """format_hits 输出: 锚点在前, 原文在后(LLM 先看拼好的锚点)"""
        hits = [
            {"ts": "2026-09-18T10:00:00", "session_id": "abc12345",
             "role": "user", "content": "分析 /Users/x/deepseek-harness 并在桌面生成报告",
             "task": "分析项目"},
        ]
        out = format_hits(hits, query="deepseek")
        # 锚点节必须在原文节之前
        anchor_idx = out.find("锚点")
        raw_idx = out.find("原文")
        assert anchor_idx != -1, "应含锚点节"
        assert anchor_idx < raw_idx, "锚点应在原文转储之前"

    def test_handoff_prefix_in_output(self):
        """format_hits 输出带 handoff 前缀(历史≠活跃指令)"""
        hits = [
            {"ts": "t", "session_id": "s", "role": "user", "content": "分析 X", "task": ""},
        ]
        out = format_hits(hits, query="X")
        assert "REFERENCE ONLY" in out or "历史参考" in out, "应含 handoff 前缀"

    def test_empty_hits_unchanged(self):
        """0 命中时保持原有换词引导(不回归)"""
        out = format_hits([], query="redis 优化")
        assert "未找到" in out
        assert "换成当时对话里的具体词" in out
