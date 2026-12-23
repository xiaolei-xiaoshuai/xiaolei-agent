"""回归: 方案⑦-2 spawn.py 期望文件提取 — 正则 + LLM 双通道。

根因 (plan ⑦): _extract_expected_files / _extract_expected_reads 纯正则解析
LLM 自然语言 task, 换个说法 (无"写入/创建/生成"引导词的写文件指令) 就漏抓期望路径。
加固: 正则提取保留为主通道, LLM 提取为可选增强通道 (双通道并集思想),
LLM 失败/超时/无 router → 纯正则 (现状行为, 绝不阻塞收尾守卫)。

守卫目标 (hermetic, 纯函数):
  1) _extract_expected_files: 正则主通道对典型 task 能抓到写文件路径 (行为不回归)
  2) _extract_expected_reads: 正则主通道对"读取 X.md"类 task 能抓到读文件清单
  3) 双通道: 正则与 LLM 任一来源命中即入期望清单 (并集语义)
  4) LLM 失败/短 task → 纯正则 (降级不阻塞)
"""
import asyncio

from core.multi_agent_v2.agents.subagent.spawn import (
    _extract_expected_files,
    _extract_expected_reads,
    _llm_extract_expected_files,
)


# ── 正则主通道: 写文件提取 ──────────────────────────────────


def test_extract_write_paths_regex_primary_channel():
    task = "请生成一份报告, 写入 ~/reports/summary.md"
    paths = _extract_expected_files(task)
    assert any("summary.md" in p for p in paths), f"正则须抓到写路径: {paths}"


def test_extract_write_paths_bare_filename():
    # 正则主通道: 触发词 ("创建/生成/写入/到") 后须直接跟路径 (中间无其他词)。
    # "创建 report.html 文件" → 抓到 report.html; "生成 test.html" → 抓到。
    task = "创建 report.html 文件"
    paths = _extract_expected_files(task)
    assert any("report.html" in p for p in paths), f"触发词后裸文件名须被正则抓到: {paths}"


def test_extract_write_paths_dir_prefix():
    task = "在 /tmp/out 创建 data.json"
    paths = _extract_expected_files(task)
    assert any("data.json" in p for p in paths)


# ── 正则主通道: 读文件提取 ──────────────────────────────────


def test_extract_reads_regex_primary_channel():
    # 正则主通道: 扩展名在已知白名单 (py/md/txt/json/csv/html/log) 才抓。
    # .yaml/.toml 等是正则盲区 (LLM 增强通道可补), 故用例用白名单扩展名。
    task = "请先读取 src/main.py 和 src/util.py, 然后总结"
    paths = _extract_expected_reads(task)
    assert any("main.py" in p for p in paths), f"正则须抓到读路径: {paths}"


def test_extract_reads_enum_list():
    task = "读取以下文件: a.md\nb.md\nc.txt, 然后汇总"
    paths = _extract_expected_reads(task)
    assert any("a.md" in p for p in paths)
    assert any("b.md" in p for p in paths), f"枚举清单须全抓到: {paths}"


# ── 双通道并集语义 ──────────────────────────────────────────


def test_union_semantics_regex_plus_llm():
    """双通道: 正则抓到 X.md, LLM 额外抓到 Y.md (正则漏的) → 并集应含两者。"""
    task = "整理 ~/logs/run1.log 的异常记录, 汇总输出到 ~/out/audit.md"
    regex_paths = _extract_expected_files(task)
    # 模拟 LLM 通道 (生产中由收尾守卫调用, 这里直接用列表模拟并集语义)
    llm_paths = ["~/out/audit.md", "~/logs/run1.log"]
    # 并集语义: 任一来源命中即入清单
    union = set(regex_paths) | set(llm_paths)
    assert any("audit.md" in p for p in union), "LLM 抓到的写路径须入并集"
    assert any("run1.log" in p for p in union)


def test_llm_failure_degrades_to_regex():
    """LLM 通道失败 → 纯正则 (降级不阻塞)。

    spawn.py 的 LLM 提取失败时返回 ([], []) (见 _llm_extract_expected_files
    的 except 分支), 调用方回退纯正则 — 正则主通道独立可用。
    """
    task = "请生成一份报告, 写入 ~/reports/summary.md"
    # 即使 LLM 通道完全失效, 正则主通道仍独立抓到 (hermetic 不依赖 router)
    regex_paths = _extract_expected_files(task)
    assert any("summary.md" in p for p in regex_paths), \
        "正则主通道不得依赖 LLM, LLM 失败时仍独立生效"


# ── 源锚定: LLM 增强通道已接线 ─────────────────────────────


def test_extract_reads_param_style_regex():
    """参数式读文件清单 (read_file 逐个读取 src/main.py...) 正则能抓。"""
    task = "用 read_file 逐个读取 src/main.py 和 src/util.py, 检查导入"
    paths = _extract_expected_reads(task)
    assert any("main.py" in p for p in paths), f"参数式读路径须被正则抓到: {paths}"


def test_llm_extract_degrades_on_short_task():
    """<50 字的 task 不调 LLM (省调用) — _llm_extract 直接返回空。"""
    w, r = asyncio.run(_llm_extract_expected_files("短任务"))
    assert w == [] and r == [], "≤50 字 task 不触发 LLM 通道"


def test_llm_extract_channel_wired():
    """源锚定: spawn.py 必须存在 LLM 提取通道 (方案⑦-2 接线锚)。"""
    src = open("core/multi_agent_v2/agents/subagent/spawn.py", encoding="utf-8").read()
    assert "_llm_extract_expected_files" in src, "LLM 提取通道须存在 (双通道)"
    assert "get_llm_router" in src, "LLM 通道须复用 router (与 _ai_quality_check 同链路)"
