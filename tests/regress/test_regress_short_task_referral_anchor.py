"""回归守卫: 短任务 + 多项目历史 → 指代锚定, 不得跨项目挪用旧交付物 (2026-11-08 orca 现场根因②)

现场: 会话 12a1cad6。历史里同时有 github-mcp 报告 (旧, 已完成) 和 orca 超级玛丽 DAG
(最近活跃, 待执行)。用户发短指令「你来跑吧」(4 字)。旧 wrap_current_task 只给一句
"忽略历史里的旧目标" 的笼统提醒 —— 模型仍把 "跑" 的宾语解到 github 报告线,
最终 write_file 了 github_mcp_report.html 当交付。

修法: turn_context.wrap_current_task 对 ≤20 字短任务 + 历史含项目路径锚点时,
追加【指代锚定】指令, 显式列出历史里最近的项目/交付物路径, 并要求指代宾语
"绑定最近一次活跃的项目", 不得挪用更早项目的产出。

守卫:
  A. 短任务 + 含双项目路径历史 → wrap 后含【指代锚定】+ 两条路径都列出 + 末条(最近)在后
  B. 短任务 + 无路径锚点的泛历史 → **不**追加锚定块 (保持既有提示形态, 不误伤)
  C. 长任务 + 含路径历史 → 不追加锚定块 (长任务指代不敏感)
  D. 无历史 → 原样返回 (单轮形态不变)
  E. 锚点提取: 路径须 ≥2 段 (防 "/之前的对话" 单段误匹配), 文件名须带扩展名
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import turn_context as tc


def _two_project_prior() -> str:
    return tc.build_prior_block([
        {"role": "user", "content": "用 github-mcp 列一下我账号下的仓库"},
        {"role": "assistant",
         "content": "你账号下共 2 个公开仓库, 报告 /Users/Admin/Desktop/github_mcp_report.html 已落盘。"},
        {"role": "user", "content": "通过 ORCA 让 Claude Code 写超级玛丽"},
        {"role": "assistant",
         "content": "Orca DAG 已建好, 报告 /Users/Admin/Desktop/orca_super_mario_编排报告.html 已落盘, 执行由你触发。"},
    ])


def test_short_task_gets_anchor_note_with_both_projects():
    """A: 短任务 + 双项目历史 → 指代锚定块在场, 两条路径都列, 最近或ca在后"""
    prior = _two_project_prior()
    wrapped = tc.wrap_current_task("你来跑吧", prior)
    assert "【指代锚定】" in wrapped
    assert "github_mcp_report.html" in wrapped
    assert "orca_super_mario" in wrapped
    # 指代锚定块必须在 <当前任务> 之后 (锚定是尾注, 不是前置)
    assert wrapped.index("【指代锚定】") > wrapped.index("<当前任务>")
    # 最近项目(orca) 排在更早项目(github) 之后 → "通常是上面列出的最后一个"语义成立
    assert wrapped.index("orca_super_mario") > wrapped.index("github_mcp_report.html")


def test_short_task_no_project_anchor_keeps_old_shape():
    """B: 短任务 + 无路径锚点的泛历史 → 不追加锚定块 (不误伤既有形态)"""
    prior = tc.build_prior_block([
        {"role": "user", "content": "帮我看看这个项目的目录结构"},
        {"role": "assistant", "content": "好的, 顶层是 core/ 与 cli/, 我已列出。"},
    ])
    assert prior, "前置: 泛历史也必须能产出 prior block"
    wrapped = tc.wrap_current_task("继续", prior)
    assert "【指代锚定】" not in wrapped, "无项目路径锚点时不得追加锚定块"
    # 旧尾注仍在
    assert "不要把历史里的旧任务当成当前任务" in wrapped


def test_long_task_does_not_get_anchor_note():
    """C: 长任务 (>20 字) + 含路径历史 → 不追加锚定块 (长任务指代不敏感)"""
    prior = _two_project_prior()
    wrapped = tc.wrap_current_task("帮我把这个或ca DAG 完整跑一遍并验收三个任务", prior)
    assert "【指代锚定】" not in wrapped


def test_no_prior_returns_verbatim():
    """D: 无历史 → 原样返回 (单轮任务形态不变)"""
    assert tc.wrap_current_task("写个冒泡排序", "") == "写个冒泡排序"


def test_anchor_extraction_filters_single_segment():
    """E: /之前的对话 之类单段 "路径" 不得被当锚点; 文件名须带扩展名"""
    prior = tc.build_prior_block([
        {"role": "user", "content": "看看 /Users/Admin/Desktop/ 下的文件"},
        {"role": "assistant", "content": "桌面的 a.txt 和 b.html 都在。"},
    ])
    anchors = tc._prior_project_anchors(prior)
    # /之前的对话 (单段) 不得出现
    assert "/之前的对话" not in anchors
    # 桌面目录 (≥2 段路径) 与 文件名 都要能抓到
    assert "/Users/Admin/Desktop/" in anchors or "Desktop" in anchors
    assert "a.txt" in anchors and "b.html" in anchors
