"""回归: 收尾兜底总结 prompt 任务导向, 不套「分析报告」模板 (2026-11-13 现场 1ce9fc61)。

根因: react_core 收尾兜底链 (final_answer 缺失时 LLM 总结) 的**正常完成分支** prompt 是
「用完整详细的中文给出总结回答。覆盖项目概况、技术栈、目录结构、关键发现」—— 那是给
**分析项目类**任务写的报告模板, 却当**所有任务**的兜底。1ce9fc61 (6 道终端题任务)
落到该分支: 收尾输出变成「项目概况 / 技术栈 / 目录结构」分析报告腔, 根本没回答用户
关心的「哪道题过了 / 还缺什么 / 下一步怎么办」; 摘要器还基于截断流水硬套模板,
写出「当前环境缺少实际执行 shell 命令的能力」这类与工具账本矛盾的事实错误。

修法: 兜底 prompt 口径对齐 base.txt "Final answer discipline" (结果先行) —
直接回答用户原始任务: 做完什么 / 交付物在哪(真实路径) / 验证了什么(未验证实说) /
还缺什么 / 下一步; 「项目概况/技术栈/目录结构」模板措辞只在用户明确要报告时才许。
中断类分支 (2026-10-08 Bug C, 「如实说明/别伪装完整」) 本来已任务导向, 不动。

守卫目标 (hermetic, 源串断言 — 与刀5 移除守卫同法):
  1) 旧「覆盖项目概况、技术栈、目录结构、关键发现」模板措辞必须消失
  2) 正常完成分支兜底 prompt 必须任务导向 (直接回答原始任务 / 还缺什么 / 下一步 / 未验证实说)
  3) 中断类分支的「如实说明 + 别伪装完整」文案保留 (Bug C 回滚防线)
"""
import core.multi_agent_v2.agents.react_core as react_core_mod


def _src() -> str:
    return open(react_core_mod.__file__, encoding="utf-8").read()


def test_old_report_template_words_gone():
    """旧「项目概况、技术栈、目录结构、关键发现」报告模板措辞不许回来。"""
    s = _src()
    assert "覆盖项目概况、技术栈、目录结构、关键发现" not in s, (
        "旧分析报告模板措辞复活了 — 兜底总结必须任务导向 (1ce9fc61 现场)"
    )
    assert "用完整详细的中文给出总结回答" not in s, "「完整详细」诱导 LLM 硬套模板, 须删"


def test_normal_completion_fallback_prompt_task_oriented():
    """正常完成分支兜底 prompt: 直接回答原始任务 + 还缺什么/下一步 + 未验证实说。"""
    s = _src()
    assert "直接回答用户的原始任务" in s, "兜底必须直接回答用户任务, 不是套报告模板"
    assert "还缺什么" in s, "兜底必须回答「还缺什么」"
    assert "下一步" in s, "兜底必须给「下一步怎么继续」"
    assert "必须如实标注「未验证」" in s, "未验证内容必须如实标注 (防 1ce9fc61 类事实错误)"
    assert "除非用户明确要一份报告" in s, "报告模板只在用户明确要时才许套"


def test_interrupted_branch_bug_c_copy_kept():
    """2026-10-08 Bug C: 中断分支「如实说明/别伪装完整」文案保留, 不许被本次改动顺走。"""
    s = _src()
    assert "不要伪装成已完成的完整分析" in s, "中断分支 Bug C 文案必须保留"
    assert "如实说明哪些结论基于已抓到的工具结果" in s
