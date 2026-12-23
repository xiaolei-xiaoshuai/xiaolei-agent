"""P0-2C 回归: 子代理"读取完整性"守卫的文件清单解析率。

根因 (spawn.py _extract_expected_reads):
  当年"疑点整理"任务（16 份报告只读 1 份就 complete）暴露：
  task 文案里枚举文件清单的写法千变万化，旧正则解析率低，
  读取完整性守卫（_extract_expected_reads → 读齐才放行）因此形同虚设。

本次加固 (2026-09-17 解析率实测):
  1) 全角/中文文件名（疑点清单-实时.md）
  2) 顿号/空格连列 a.py、b.py 不再粘成坏路径
  3) 跨行文件清单（关键词行 + 独占文件行）
  4) 范围表达式 round1.md ~ round15.md 端点可解析
  5) 写入目标剔除（"汇总后写入 X" 不算必读）
  6) 不枚举文件 / 纯提及输出路径 → 返回空（不误伤）

守卫目标: 显式枚举文件的 task 能解析出真实文件集，非枚举 task 返回空。
"""
from core.multi_agent_v2.agents.subagent.spawn import _extract_expected_reads


def test_dunhao_connected_paths():
    # C: 顿号连列两个全路径 → 各自独立，不粘坏
    r = _extract_expected_reads(
        "读取以下文件并整理疑点：/Users/x/core/a.py、/Users/x/core/b.py。读满全部再收尾"
    )
    assert "/Users/x/core/a.py" in r
    assert "/Users/x/core/b.py" in r
    assert not any("、" in p for p in r), "顿号不应粘进路径"


def test_relative_paths_consecutive():
    # D: 空格连列相对路径
    r = _extract_expected_reads("请分析这三个文件: spawn.py, context_budget.py, react_core.py")
    for p in ("spawn.py", "context_budget.py", "react_core.py"):
        assert p in r, f"missing {p}"


def test_mixed_formats():
    # E: 混合绝对路径 + 参数式 + 相对路径
    r = _extract_expected_reads(
        "读取 ~/Desktop/report1.md 和 ./report2.txt；再 read_file(path='data/x.json') 核对"
    )
    assert any("report1.md" in p for p in r)
    assert any("report2.txt" in p for p in r)
    assert any("x.json" in p for p in r)


def test_multiline_enumeration():
    # I: 关键词行 + 独占文件行（跨行清单）
    r = _extract_expected_reads("读满以下全部报告：\nround1.md\nround2.md\nround15.md")
    for p in ("round1.md", "round2.md", "round15.md"):
        assert p in r, f"multiline missing {p}"


def test_chinese_filename():
    # H: 全角/中文文件名（旧正则 ASCII 词表漏配）
    r = _extract_expected_reads("1. 读取 疑点清单-实时.md 2. 分析 core/memory/ 下 3 个文件")
    assert "疑点清单-实时.md" in r


def test_range_expression_endpoints():
    # J: 真实事故 task 形态 "round1.md ~ round15.md"（同前缀 → 展开 1..15）
    r = _extract_expected_reads(
        "请提取 15 轮疑点整理报告：~/Desktop/疑点报告/round1.md ~ round15.md，"
        "汇总去重后写入 ~/Desktop/v2_result.txt"
    )
    # 同前缀范围表达式展开：round1..round15 共 15 个 + 裸端点 round15.md（已含在展开里）
    assert any(p.endswith("round1.md") for p in r), f"range start missing: {r}"
    assert any(p.endswith("round8.md") for p in r), f"range middle round8 missing: {r}"
    assert any(p.endswith("round15.md") for p in r), f"range end missing: {r}"
    # 写入目标 v2_result.txt 不得计入必读
    assert not any(p.endswith("v2_result.txt") for p in r), "写入目标被误计为必读"


def test_range_requires_same_extension():
    # 不同扩展名 "a1.py ~ b2.md" 不得展开（避免误炸）
    r = _extract_expected_reads("读取 a1.py ~ b2.md")
    assert len(r) == 2 and any(p.endswith("a1.py") for p in r) and any(p.endswith("b2.md") for p in r), \
        f"不同扩展名不应展开: {r}"


def test_range_reverse_not_expanded():
    # 反向范围 "round15.md ~ round1.md" 不展开（n1>n2），只取端点
    r = _extract_expected_reads("读取 round15.md ~ round1.md")
    assert not any(p.endswith("round8.md") for p in r), f"反向范围不应展开: {r}"
    assert len(r) == 2


def test_range_span_over_50_not_expanded():
    # 跨度 > 50 防爆炸：不展开，只留端点
    r = _extract_expected_reads("读取 round1.md ~ round200.md")
    assert not any(p.endswith("round50.md") for p in r), f"跨度>50 不应展开: {r}"


def test_write_target_excluded():
    # 纯写入目标 + 枚举读 → 只留读集
    r = _extract_expected_reads("读取 a.py 汇总后写入 out.md")
    assert "a.py" in r
    assert not any(p.endswith("out.md") for p in r), "out.md 是写入目标，应剔除"


def test_no_enumeration_returns_empty():
    # F: 不枚举文件 → 空（守卫跳过，不误伤）
    assert _extract_expected_reads("整理项目代码疑点，重点关注压缩逻辑") == []


def test_output_path_mention_only_not_expected():
    # G: 仅提及输出路径、无读取词 → 空
    assert _extract_expected_reads("生成的报告将写到 ~/Desktop/v2_result.txt") == []
