# tests/regress/test_regress_compact_prompt_simplified.py
"""压缩模板升级 (仿 OpenCode 极简自由风格) 守卫。

根因: 旧 L3 压缩模板是 9 段强制结构化 (抄 Claude Code prompt.ts), LLM 每次压缩
      都要填满 9 段, token 消耗大 (摘要 1500+ 字) 且很多段 (Tech Concepts /
      Problem Solving) 是废话, LLM 被模板束缚抓不到真正重点。
      OpenCode (internal/llm/prompt/summarizer.go) 用极简自由风格 — 15 行一段话
      给 4 个关注点让 LLM 自由组织。

修复: core/memory/compact_prompt.py 三套模板 (BASE / PARTIAL / UP_TO) 改成
      极简自由版 (关注点 + 约束, 不强制段数, 不设字数硬数字 — 对齐 OpenCode
      summarizer.go "detailed but concise" 软引导), 保留 2 个不可丢
      的锚点段 (用户原话逐字 + 在途待办)。
      core/memory/l3_llm_compaction.py::format_compact_summary 改成兼容
      纯文本摘要 (不再强制 <analysis>/<summary> 外壳), _template_summary
      机械兜底不再输出 9 段废话。

覆盖:
1. 三套模板都不含旧 9 段标题 ("Primary Request and Intent" / "Key Technical Concepts")
2. 三套模板都含新极简标记 ("接续备忘" / "重点关注" / "自由组织")
3. 模板 token 量显著降 (BASE 新 ~350 字 vs 旧 ~2500 字)
4. format_compact_summary 兼容纯文本摘要 (新 LLM 输出不带 <summary> 外壳也能解析)
5. format_compact_summary 向后兼容旧 <summary> 块 + <analysis>+<summary> 块
6. _template_summary 机械兜底不再含 9 段占位符 ("[LLM unavailable]")
7. get_compact_prompt / get_partial_compact_prompt 返回可用 prompt (含 NO_TOOLS 前后缀)

hermetic: 不烧 LLM, 纯字符串断言。
"""
import pytest

from core.memory.compact_prompt import (
    BASE_COMPACT_PROMPT,
    PARTIAL_COMPACT_PROMPT,
    PARTIAL_COMPACT_UP_TO_PROMPT,
    get_compact_prompt,
    get_partial_compact_prompt,
    format_compact_summary,
)
from core.memory.l3_llm_compaction import L3LLMCompaction


class TestSimplifiedTemplates:
    """三套模板必须是极简自由版, 不是旧 9 段强制版。"""

    _OLD_9SECTION_MARKERS = [
        "1. Primary Request and Intent",
        "2. Key Technical Concepts",
        "3. Files and Code Sections",
        "4. Errors and fixes",
        "5. Problem Solving",
        "6. All user messages",
        "7. Pending Tasks",
        "8. Current Work",
        "9. Optional Next Step",
    ]

    _NEW_SIMPLIFIED_MARKERS = [
        "接续备忘",
        "重点关注",
        "自由组织",
    ]

    @pytest.mark.parametrize("prompt_var", [
        BASE_COMPACT_PROMPT, PARTIAL_COMPACT_PROMPT, PARTIAL_COMPACT_UP_TO_PROMPT,
    ])
    def test_no_9section_markers(self, prompt_var):
        for marker in self._OLD_9SECTION_MARKERS:
            assert marker not in prompt_var, f"模板仍含旧 9 段标题 {marker!r}"

    @pytest.mark.parametrize("prompt_var", [
        BASE_COMPACT_PROMPT, PARTIAL_COMPACT_PROMPT, PARTIAL_COMPACT_UP_TO_PROMPT,
    ])
    def test_has_simplified_markers(self, prompt_var):
        for marker in self._NEW_SIMPLIFIED_MARKERS:
            assert marker in prompt_var, f"模板缺新极简标记 {marker!r}"

    def test_next_step_is_not_blank_filler(self):
        for prompt_var in [
            BASE_COMPACT_PROMPT, PARTIAL_COMPACT_PROMPT, PARTIAL_COMPACT_UP_TO_PROMPT,
        ]:
            if "下一步" in prompt_var:
                assert "没有线索就不输出这句" in prompt_var, f"下一步提示词仍诱导空洞废话: {prompt_var}"

    def test_token_reduction(self):
        """新模板 token 量显著降 (旧 BASE ~2500 字 → 新 ~350 字, 降 85%+)。"""
        assert len(BASE_COMPACT_PROMPT) < 500, \
            f"BASE 模板仍太长 ({len(BASE_COMPACT_PROMPT)} 字), 未极简"
        assert len(PARTIAL_COMPACT_PROMPT) < 500
        assert len(PARTIAL_COMPACT_UP_TO_PROMPT) < 500


class TestFormatCompactSummaryCompat:
    """format_compact_summary 兼容 3 形态摘要。"""

    def test_plain_text_passthrough(self):
        """纯文本摘要 (新 LLM 输出) → 原样保留 (只压空行)。"""
        s = "用户要修 auth 登录 bug, 已读 a.py, 下一步写测试"
        assert format_compact_summary(s) == s

    def test_summary_block_stripped(self):
        """<summary> 块 → 剥外壳取内文。"""
        s = "<summary>旧块内容</summary>"
        assert format_compact_summary(s) == "旧块内容"

    def test_analysis_plus_summary_stripped(self):
        """<analysis>+<summary> → 剥 analysis, 取 summary 内文。"""
        s = "<analysis>思考过程</analysis>\n<summary>新块内容</summary>"
        assert format_compact_summary(s) == "新块内容"

    def test_compress_blank_lines(self):
        """多余空行压缩成双换行。"""
        s = "第一段\n\n\n\n第二段"
        assert format_compact_summary(s) == "第一段\n\n第二段"


class TestTemplateFallbackSimplified:
    """_template_summary 机械兜底不再输出 9 段废话。"""

    def test_no_llm_unavailable_placeholder(self):
        l3 = L3LLMCompaction()
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "帮我修 bug"},
            {"role": "assistant", "content": "看 a.py"},
            {"role": "tool", "content": "a.py: def foo(): ..."},
        ]
        text = l3._template_summary(msgs)
        assert "LLM unavailable" not in text, f"兜底仍含旧占位符: {text}"
        assert "Primary Request and Intent" not in text
        # 新兜底含原任务锚点 (用户原话)
        assert "帮我修 bug" in text
        # 新兜底含涉及文件
        assert "a.py" in text

    def test_empty_messages_safe(self):
        l3 = L3LLMCompaction()
        text = l3._template_summary([])
        # 空消息 → 原任务 N/A, 但不崩
        assert "N/A" in text


class TestGetPromptFunctions:
    """get_compact_prompt / get_partial_compact_prompt 返回可用 prompt。"""

    def test_base_prompt_has_no_tools_wrapper(self):
        p = get_compact_prompt()
        assert "Do NOT call any tools" in p
        assert "接续备忘" in p

    def test_partial_from_direction(self):
        p = get_partial_compact_prompt(direction="from")
        assert "近期" in p  # 强调只补近期增量

    def test_partial_up_to_direction(self):
        p = get_partial_compact_prompt(direction="up_to")
        assert "别把话说完" in p  # 强调后面还有新消息

    def test_custom_instructions_appended(self):
        p = get_compact_prompt(custom_instructions="额外关注测试输出")
        assert "额外关注测试输出" in p
