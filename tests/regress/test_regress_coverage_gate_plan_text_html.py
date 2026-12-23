"""回归: 章节覆盖率门 2026-11-23 杭州报告现场 (session cfe4a154) 两个误判。

根因链: plan-only 规划轮产出 `plans/<sid>.md`（"已有 6 章：①预算总览…"），
用户点"✅ 执行计划"后 `cli/plan_gate.build_execution_request` 把**整份计划文本
拼进任务描述**；执行轮 `react_core._coverage_gate_block` 读 ctx.task_description
全文 → `6章` + `报告` 字样点亮"6 章分析型任务" → 交付物是 HTML（章节用
`<h2>一、二、` 中文数字）→ 旧 `_chapter_section_lengths` 只认 markdown `第N章`
→ 判 0/6 → 拒收 + 诚实降级，`v2_result.txt` 写满"⚠️ 覆盖提示 0/6 章"，
而报告 6 章正文全在、链接 68 个。

修法 (react_core.py):
  · 点亮口径收紧: `N章` 必须带分析语境 (分析/解读/总结/梳理/讲解 等) 才算分析型
    任务; 转述性的"已有 6 章/补齐 6 章"（规划文件拼进任务）不点亮。
  · 量法认 HTML: `_chapter_section_lengths` 增加 `<h1~h6>` 中文数字章节
    (一、二、三 / 第一章) 识别, HTML 报告不再永远 0/N。

守卫: 收紧不放回旧误杀 — markdown `第N章` 分析任务 3/11 仍拦、11/11 仍过。
"""
from types import SimpleNamespace

from core.multi_agent_v2.agents.react_core import (
    _analysis_coverage_status,
    _chapter_section_lengths,
    _expected_chapter_count,
    _is_coverage_task,
    _postcondition_gate,
)

# ── 点亮口径: 转述性"N章"不点亮, 分析语境仍点亮 ──────────────────────────

PLAN_TEXT = (
    "# 杭州 2000 元旅游报告 · 链接补齐计划\n\n"
    "## 现状核对（已完成只读探查）\n"
    "- 产物：`/Users/Admin/Desktop/hangzhou-2000-report.html`，220 行，结构完整。\n"
    "- 已有 6 章：①预算总览 ②交通与订票 ③住宿 ④景点门票 ⑤3天2夜路线 ⑥避坑与省钱。\n"
    "- 缺口（用户诉求「方便我订机票、景点、路线」）：\n"
    "  1. 订票入口只有首页链接，没有带「上海→杭州」参数的直达页；\n"
    "  2. 景点只有官网/购票页，没有高德/百度地图导航链接；\n"
    "  3. 住宿只给了区域建议，没有具体酒店平台链接；\n"
    "  4. 路线章节是纯文字，没有**高德/百度导航的路线链接**（点开就能导航）；\n"
    "  5. 没有「一键直达」速查卡（订票/订房/门票/导航 集中放一块）；\n"
    "  6. 景点章节的价格是参考价，没有给官方购票入口。\n"
    "## 计划步骤\n"
    "### 步骤 1：新增「一键直达」速查卡（插在第一章之后）\n"
    "- 动作：edit_file，在 `</section>`（第一章预算总览结束处）后插入新 `<section class=\"card\">`。\n"
)


def test_plan_file_text_is_not_coverage_task():
    """规划文件拼进任务: '已有 6 章' 是现状转述, 不是'要求分析 6 章'。"""
    assert _is_coverage_task(PLAN_TEXT) is False
    assert _is_coverage_task("你现在在桌面上写份2000元去杭州的旅游推荐报告 要求有一定的那种链接\n\n"
                              "## 已批准计划\n" + PLAN_TEXT) is False


def test_recounting_phrase_does_not_light_gate():
    """'6章' 不带分析语境 → 不点亮 (旧口径误杀点)。"""
    for t in (
        "已有 6 章, 检查并补齐缺的链接",
        "把报告 6 章都加上高德导航链接",
        "补齐 6 个章节缺的购票入口",
        "写份报告, 结构是 6 章, 内容自定",
    ):
        assert _is_coverage_task(t) is False, f"转述性 N章 误点亮: {t!r}"


def test_analysis_phrase_with_chapters_still_lights():
    """'分析 6 章' 这类明确分析要求照旧点亮 (收紧不放回旧能力)。"""
    for t in (
        "分析这份报告的 6 章",
        "梳理 3 章的核心内容",
        "逐章解读这 5 章 notebook",
        "总结 11 章, 每章给结论",
    ):
        assert _is_coverage_task(t) is True, f"分析语境 N章 被误关: {t!r}"


def test_expected_chapter_count_unchanged():
    """解析层不动: 范围/个/逐章 口径与旧守卫一致。"""
    assert _expected_chapter_count("分析 /Volumes/应用及项目扩展/dive-into-llms 的 11 章") == 11
    assert _expected_chapter_count("分析 chapter1-6 的 6 个 notebook") == 6
    assert _expected_chapter_count("分析 chapter7-11") == 5
    assert _expected_chapter_count("逐章解读这 11 个章节") == 11
    assert _expected_chapter_count("写个贪吃蛇") == 0


# ── 量法: HTML 中文数字章节要认得出 ──────────────────────────────────────

HTML_6CH = """<!DOCTYPE html>
<html lang="zh-CN"><head><title>杭州 3 天 2 夜</title></head>
<body>
<section class="card"><h2>一、预算总览</h2>
<p>按单人 3 天 2 夜测算, 2000 元分配如下。交通 600 元, 住宿 400 元, 餐饮 300 元, 门票 200 元, 机动 500 元。</p></section>
<section class="card"><h2>二、交通与订票</h2>
<p>高铁二等座约 100~300 元, 机票提前 2~4 周盯特价。12306 余票查询入口。</p></section>
<section class="card"><h2>三、住宿推荐</h2>
<p>住湖滨/龙翔桥一带, 地铁 1 号线直达, 步行到西湖 10 分钟, 人均 150~250 元。</p></section>
<section class="card"><h2>四、景点与门票</h2>
<p>西湖免费, 灵隐寺 75 元, 雷峰塔 40 元, 西溪湿地 60 元, 宋城 280 元。门票建议提前在线购。</p></section>
<section class="card"><h2>五、3 天 2 夜路线</h2>
<p>Day1 西湖环线, Day2 灵隐+龙井+九溪, Day3 西溪或宋城后返程, 不走回头路。</p></section>
<section class="card"><h2>六、避坑与省钱</h2>
<p>西湖环湖全免费, 把门票钱集中在灵隐寺和 1 个大景区, 吃饭选本地小馆。</p></section>
</body></html>
"""


def test_html_chinese_numeral_sections_are_counted():
    """`<h2>一、预算</h2>` 中文数字章节要算进覆盖率 (旧实现认 0 章)。"""
    lengths = _chapter_section_lengths(HTML_6CH)
    assert len(lengths) == 6, f"HTML 六章应检出 6 章, 实得 {lengths}"
    assert all(n >= 40 for n in lengths.values()), "每章正文都要有实质字数"


def test_html_mixed_numeral_forms():
    """第一章/第一 章/一、 三种写法混用也要认。"""
    html = (
        "<h2>第一章 总览</h2><p>" + "内容。" * 20 + "</p>"
        "<h3>第二 章 明细</h3><p>" + "正文。" * 20 + "</p>"
        "<h2>三、路线</h2><p>" + "详情。" * 20 + "</p>"
    )
    lengths = _chapter_section_lengths(html)
    assert set(lengths) == {1, 2, 3}, f"三种编号混用应检出 3 章: {lengths}"


def test_html_thin_chapter_not_counted():
    """标题在但正文 <60 字的不算覆盖 (与 markdown 口径一致)。"""
    html = "<h2>一、总览</h2><p>略。</p><h2>二、明细</h2><p>" + "正文。" * 40 + "</p>"
    lengths = _chapter_section_lengths(html)
    assert 1 not in lengths or lengths[1] < 60
    assert lengths.get(2, 0) >= 60


# ── 端到端: 规划文件拼进任务 + HTML 交付物 → 不再误判 0/6 ──────────────

def _ctx(answer: str, task: str):
    ns = SimpleNamespace()
    ns.task_description = task
    ns.final_answer = answer
    ns._agent_complete_reason = ""
    ns._pending_reply = ""
    ns.tool_results = []
    ns.plan = []
    ns.react_depth = 0
    ns._agent_declared_complete = True
    ns._deliverable_verified = False
    ns.task_progress = None
    ns.exit_reason = ""
    ns.forced_instructions = ""
    ns.interrupted = False
    ns.warnings = []
    return ns


def test_plan_text_task_with_html_report_passes_gate():
    """cfe4a154 现场: 任务含规划文件'已有 6 章', 交付物是六章齐全的 HTML。"""
    task = "你现在在桌面上写份2000元去杭州的旅游推荐报告\n\n## 已批准计划\n" + PLAN_TEXT
    ctx = _ctx("已完成链接补齐, 报告已写入桌面。", task)
    ctx.tool_results = [{
        "tool_call": {"name": "edit_file", "arguments": {"path": "/tmp/x.html"}},
        "success": True,
        "result": HTML_6CH,
    }]
    blocked, reason = _postcondition_gate(ctx)
    assert blocked is False, f"六章 HTML 被规划文件'6 章'字样误判: {reason!r}"
    assert "coverage" not in (reason or "")


def test_markdown_3_of_11_still_blocked():
    """旧守卫不回退: markdown 3/11 报告 + '分析 11 章' 任务仍拒收。"""
    md = "# 报告\n"
    for n in range(1, 12):
        md += f"## 第{n}章 主题{n}\n"
        if n <= 3:
            md += "- 实质正文。" * 20 + "\n"
    task = "分析 dive-into-llms 的 11 章"
    ctx = _ctx("分析完成。", task)
    ctx.tool_results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": "/tmp/r.md"}},
        "success": True,
        "result": md,
    }]
    blocked, reason = _postcondition_gate(ctx)
    assert blocked is True
    assert reason == "analysis_coverage_incomplete"


def test_html_report_thin_sections_still_warns(tmp_path):
    """HTML 报告章节正文不足也要拦: 量法认出了 1/6 章 (不再'永远 0'),
    但 1/6 < 80% 仍拒收。"""
    thin = (
        "<h2>一、总览</h2><p>预算总览正文内容足够长, 超过六十个非空白字符, "
        "这样才算有实质正文的一章。继续写点东西凑够字数。</p>"
        "<h2>二、明细</h2><p>略。</p>"
    )
    report = tmp_path / "r.html"
    report.write_text(thin, encoding="utf-8")
    task = "总结这份报告的 6 章"
    ctx = _ctx("报告只写了第一章, 其余未分析。", task)
    ctx.tool_results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": str(report)}},
        "success": True,
        "result": str(report),
    }]
    blocked, reason = _postcondition_gate(ctx)
    assert blocked is True, "章节正文不足仍要拦"
    assert reason == "analysis_coverage_incomplete"
    assert "1/6" in ctx.forced_instructions


def test_html_report_all_sections_passes_gate(tmp_path):
    """六章齐全的 HTML + 分析型任务 → 放行 (量法认 HTML 的核心收益)。"""
    report = tmp_path / "r.html"
    report.write_text(HTML_6CH, encoding="utf-8")
    task = "总结这份报告的 6 章"
    ctx = _ctx("报告已完成。", task)
    ctx.tool_results = [{
        "tool_call": {"name": "write_file", "arguments": {"path": str(report)}},
        "success": True,
        "result": str(report),
    }]
    blocked, reason = _postcondition_gate(ctx)
    assert blocked is False, f"六章齐全 HTML 应放行: {reason!r}"
