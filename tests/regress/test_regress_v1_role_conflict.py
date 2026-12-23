# tests/regress/test_regress_v1_role_conflict.py
"""V1-F4 回归守卫 — 角色文件 behavior_rules 与 output_spec 矛盾检测

诊断报告 2.1 (AGENTS.md 铁律 3): 角色 .md 两节自相矛盾时 LLM 随机采信一套,
"该动手却没动手"。例: behavior_rules 说"修改代码用 edit_file", output_spec
却说"最终输出: 文字消息回复给用户"。
修复: role_loader 加载时做规则化矛盾检测 (高精度, 防误报):
  - behavior_rules 有动作类工具指令 + output_spec 有无条件"只文字"禁令 → 矛盾
  - "不要/别/禁止…"纠正式措辞、"…时/如果…"条件句不算矛盾
  - 检测到矛盾: WARNING + build_personality 把动作规则排到输出规范之后并附
    冲突注记 (后出现指令权重更高, LLM 不再随机二选一)

hermetic: 直接操作 role_loader 模块级缓存, 不读 ~/.xiaolei/roles。
"""
import core.multi_agent_v2.agents.role_loader as rl
from core.multi_agent_v2.agents.role_loader import RoleDef


def _make_role(rules="", output_spec=""):
    return RoleDef(id="t_role", description="", phases=[], tools=[],
                   rules=rules, output_spec=output_spec, raw="")


def _inject(role):
    rl._cache.clear()
    rl._cache["t_role"] = role
    rl._cache_loaded = True


class TestDetectConflict:
    def test_unconditional_text_only_is_conflict(self):
        _inject(_make_role("修改代码用 edit_file（精确字符串替换）",
                           "最终输出：文字消息回复给用户"))
        conflict = rl.detect_rules_conflict("修改代码用 edit_file", "最终输出：文字消息回复给用户")
        assert conflict is not None, "无条件文字禁令 vs 动作规则 = 矛盾"

    def test_negation_correction_not_conflict(self):
        """'不要在应该改文件的时候只输出文字' 是纠正式措辞, 不算禁令"""
        assert rl.detect_rules_conflict(
            "修改代码用 edit_file",
            "不要在应该改文件的时候只输出文字",
        ) is None

    def test_conditional_sentence_not_conflict(self):
        """'用户只问问题时 → 用纯文字回复' 是条件句, 与动作规则可共存"""
        assert rl.detect_rules_conflict(
            "创建文件用 write_file 一次性写入",
            "用户只问问题时 → 用纯文字回复",
        ) is None

    def test_no_action_rule_no_conflict(self):
        assert rl.detect_rules_conflict(
            "先理解再行动\n每轮必须输出工具调用或最终答案",
            "只回复文字，不执行任何操作",
        ) is None

    def test_current_general_md_shape_not_flagged(self):
        """当前运行时 general.md 的实际措辞必须不触发误报"""
        rules = "- 创建文件用 write_file 一次性写入完整代码\n- 修改代码用 edit_file（精确字符串替换）"
        spec = ("- 先判断用户意图：用户要求修改 → 必须实际调用 edit_file 或 write_file 修改文件；"
                "用户只问问题、不需要改文件时 → 用纯文字回复。\n"
                "- 不要在应该改文件的时候只输出文字，也不要在应该回复文字的时候强行写文件。")
        assert rl.detect_rules_conflict(rules, spec) is None, \
            "已修复的 general.md 现状不得误报"


class TestBuildPersonalityOrdering:
    def test_conflict_puts_rules_after_spec_with_note(self):
        role = _make_role("修改代码用 edit_file", "最终输出：文字消息回复给用户")
        _inject(role)
        out = rl.build_personality("t_role")
        assert out.index("输出规范：") < out.index("规则："), \
            "矛盾时动作规则必须排在输出规范之后 (后指令权重高)"
        assert "冲突" in out, "必须附冲突注记让 LLM 知道以哪套为准"

    def test_no_conflict_keeps_legacy_order(self):
        role = _make_role("先理解再行动", "最终输出: 简洁的中文回答")
        _inject(role)
        out = rl.build_personality("t_role")
        assert out.index("规则：") < out.index("输出规范："), \
            "无矛盾时保持原有顺序 (规则在前), 行为零变化"
        assert "冲突" not in out

    def test_readonly_role_prohibition_not_flagged(self):
        """analyze 型角色: 禁止性规则 ('不能使用 write_file') + 文字返回规范 = 合理, 不误报"""
        rules = "- 不能使用 write_file、edit_file、execute_shell\n- 优先用 codegraph_explore 做架构分析"
        assert rl.detect_rules_conflict(rules, "最终输出：文字消息返回给调用者") is None
