"""回归守卫: 探查意图去重 + 完成门词表 + 中间态声明拒绝。

根因 (2026-09-17 open-design 实测): 任务"分析这个项目"空转 9 轮 ls|grep 变体
检查"是否已有报告", 最后拿一句中间态思考 "Let me check existing report files..."
被 agent_declared_complete 分支当 final_answer 放行 complete (无交付物)。

三层修复:
  1. tool_registry._shell_intent_key — 不同写法的 ls|grep 归一为同一探查意图,
     同一意图 ≥3 次被拦截 (原精确字符串去重对此免疫)
  2. react_core 三处生产型词表补 "分析/研究/调研" — "分析项目" 判为生产型任务,
     无交付物不能 complete
  3. react_core._is_interim_statement — "Let me check.../接下来..." 中间态声明
     拒收为 final_answer (完成门分支套用)

守卫目标: 任何后续改动不得让 探查变体重查 再次免疫, 也不得让 分析类任务
拿中间态思考当答案完成。
"""
import os
import re

from core.multi_agent_v2.tools.tool_registry import _shell_intent_key
from core.multi_agent_v2.agents.react_core import _is_interim_statement


class TestShellIntentKey:
    """同一探查意图的不同写法必须归一为同一 key"""

    def test_ls_desktop_variants_collapse(self):
        """9 条真实 open-design trace 变体(引号/模式/~/绝对路径混用) → 同一 key"""
        desktop = os.path.expanduser("~/Desktop")
        cmds = [
            f'ls -la {desktop}/ | grep -iE "open-design|报告|report|analysis"',
            f'ls -la {desktop}/ | grep -iE "open-design|设计系统"',
            f'ls -la {desktop}/ | grep -i -E "open.design|分析|report"',
            f'ls {desktop}/ | grep -i "分析|report|open-design"',
            f"ls -la {desktop}/ | grep -iE '分析|report|设计'",
            f'ls {desktop}/ | grep -iE "open-design|设计系统"',
        ]
        keys = {_shell_intent_key(c) for c in cmds}
        assert len(keys) == 1, f"6 条 ls Desktop 变体应收敛为 1 个 key, 实际: {keys}"
        k = keys.pop()
        assert k.startswith("ls:"), f"key 应以命令名开头: {k}"
        assert "F" in k, f"带 grep 管道应有过滤标记: {k}"

    def test_different_targets_stay_separate(self):
        """不同目标路径/命令 → 不同 key (不把所有 ls 合并)"""
        desktop = os.path.expanduser("~/Desktop")
        a = _shell_intent_key(f'ls {desktop}/ | grep -i report')
        b = _shell_intent_key(f'find {desktop}/open-design-设计系统 -maxdepth 2 -type f')
        assert a != b

    def test_no_pipe_no_filter_flag(self):
        k = _shell_intent_key('ls /tmp')
        assert "F" not in k

    def test_fallback_to_full_string(self):
        """无命令名无路径(纯管道 grep 等) → 退化为完整串, 不崩"""
        k = _shell_intent_key('grep -i report')
        assert k


class TestInterimStatementGate:
    """中间态声明检测 — 完成门拒绝 'Let me ...' 类答案"""

    def test_let_me_check_is_interim(self):
        # 真实 trace 里被当 final_answer 的那句
        assert _is_interim_statement(
            "Let me check existing report files on the desktop and in the project to determine what's already done."
        )

    def test_chinese_interim(self):
        assert _is_interim_statement("接下来我要检查桌面已有的报告文件。")
        assert _is_interim_statement("现在我需要读取 package.json 继续分析。")

    def test_real_answer_not_interim(self):
        """有结论/完成信号的正常答案必须放行, 不误伤"""
        assert not _is_interim_statement("分析报告已生成在桌面: open-design.html")
        assert not _is_interim_statement("该项目是 Node.js/pnpm 前端设计系统，技术栈为 React+Vite。")
        assert not _is_interim_statement("✅ 已完成 PDF 合并，输出 5 个文件。")

    def test_empty_is_not_interim(self):
        assert not _is_interim_statement("")
        assert not _is_interim_statement(None)

    # 词表层: 生产型词表收敛为 _PRODUCTION_KEYWORDS 单源
    def test_analyze_in_production_keyword_list(self):
        """单源词表必须含 '分析/研究' 且检测位点接线引用常量 (缺一处 = 分析任务重回查询型放行)。

        2026-10-08 A2 三处内联词表收敛进 _PRODUCTION_KEYWORDS, 守卫改判单源+接线。
        """
        import core.multi_agent_v2.agents.react_core as rc
        src = open(rc.__file__, encoding="utf-8").read()
        # (a) 单源语义: 分析/研究类任务必须判为生产型
        assert "分析" in rc._PRODUCTION_KEYWORDS, "单源词表缺 '分析'"
        assert "研究" in rc._PRODUCTION_KEYWORDS, "单源词表缺 '研究'"
        # (b) 接线: 任何位点回潮内联 for kw in [...] 词表 → 红
        inline_lists = re.findall(r"for kw in \[", src)
        assert not inline_lists, (
            f"内联词表回潮 {len(inline_lists)} 处, 应全部收敛进 _PRODUCTION_KEYWORDS"
        )
        # (c) _is_production 检测位点必须仍引用常量 (防单源定义了但位点改成别的来源)
        wired = re.findall(
            r"_is_production = any\(kw in _\w+ for kw in _PRODUCTION_KEYWORDS\)", src)
        assert len(wired) >= 2, (
            f"_is_production 位点应引用 _PRODUCTION_KEYWORDS (>=2 处), 实际接线 {len(wired)} 处"
        )
