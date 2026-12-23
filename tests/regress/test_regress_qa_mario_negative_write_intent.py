"""回归: 负面写意图（"不要写 / 不写 / 别写 / 禁止"）不得把路径列为必需文件

## 现场（2026-11-22，/orchestrate 实跑 workflows/qa_mario/qa_mario_level1.js）

js_physics / js_level / js_render 三个 JS 引擎节点的任务里都含：

    只写 qa_mario_xxx.js 这一个文件。不要写关卡/渲染，不要碰 index.html。

`extract_expected_write_paths` 的 Rule 2 把 "不要写" 里的 "写" 当成写意图，
再用 [^。\n]{0,80}? 贪婪向后扫，把 "不要碰 index.html" 里的 index.html 提取为
必需交付物。JS 节点本来不该写 index.html（那是 html 节点的事），于是契约判
"缺少必需文件: index.html" → 三个 JS 节点全 failed → html 节点因 upstream 失败
被跳过 → index.html 永远不产出 → 整条 DAG 死锁。

修法：在写意图匹配点前最多 6 字内若以否定词（不 / 不要 / 别 / 禁止 /
不得 / 不应 / 不可 / 不再 / 无需 / 不需 / 不能 / 不许）收尾，视为负面构造，
跳过该匹配。
"""

import os

from core.multi_agent_v2.agents.completion_contract import (
    evaluate_completion_contract,
    extract_expected_write_paths,
)


def _wrote(path):
    return {
        "success": True,
        "tool_call": {"name": "write_file",
                      "arguments": {"path": path, "content": "x = 1\n"}},
        "result": "written",
    }


# ── 提取口径：负面写意图不提取路径 ──────────────────────────

def test_negative_bu_write_does_not_extract_path():
    """「不要写 index.html」→ index.html 不应被列为必需文件。"""
    assert extract_expected_write_paths("不要写 index.html") == []


def test_negative_bu_write_with_other_text():
    """「不写关卡/渲染，不要碰 index.html」→ 两个路径都不提取。"""
    paths = extract_expected_write_paths("不写关卡/渲染，不要碰 index.html")
    assert "index.html" not in paths, paths
    assert "qa_mario_level.js" not in paths, paths


def test_negative_bie_write():
    """「别写 /tmp/x.txt」→ 不提取。"""
    assert extract_expected_write_paths("别写 /tmp/x.txt") == []


def test_negative_jinzhi_shengcheng():
    """「禁止生成 results.md」→ 不提取。"""
    paths = extract_expected_write_paths("禁止生成 results.md")
    assert "results.md" not in paths, paths


def test_negative_bu_neng():
    """「不能写入 ~/Desktop/a.py」→ 不提取。"""
    paths = extract_expected_write_paths("不能写入 ~/Desktop/a.py")
    assert os.path.expanduser("~/Desktop/a.py") not in paths, paths


# ── 正面写意图不回归 ────────────────────────────────────────

def test_positive_write_still_extracts():
    """「写入 index.html」→ 应仍提取。"""
    paths = extract_expected_write_paths("写入 ~/Desktop/qa_mario/index.html")
    assert os.path.expanduser("~/Desktop/qa_mario/index.html") in paths, paths


def test_positive_zuojian_still_extracts():
    """「创建 index.html」→ 应仍提取。"""
    paths = extract_expected_write_paths("在 ~/Desktop/qa_mario/ 创建 index.html 游戏主页")
    assert any(p.endswith("index.html") for p in paths), paths


# ── 负面写意图在写意图与路径之间（中间夹否定）──────────────

def test_negative_zhi_xie_dou_bu_ti_index_html():
    """「只写这一个文件，不要碰 index.html」→ 只写意图匹配点前无否定，
    但否定词「不要碰」在写意图与路径之间，index.html 不得被提取。"""
    paths = extract_expected_write_paths(
        "只写这一个文件，不要写物理/关卡，不要碰 index.html。"
    )
    assert "index.html" not in paths, paths


def test_negative_zhi_xie_still_extracts_real_path():
    """「只写 qa_mario_physics.js，不要碰 index.html」→ qa_mario_physics.js
    仍被提取（路径紧跟写意图），index.html 不被提取。"""
    paths = extract_expected_write_paths(
        "只写 qa_mario_physics.js，不要碰 index.html。"
    )
    assert "qa_mario_physics.js" in paths, paths
    assert "index.html" not in paths, paths


# ── 端到端：qa_mario JS 节点任务 ────────────────────────────

def test_qa_mario_js_task_does_not_require_index_html():
    """JS 引擎节点任务里的 "不要碰 index.html" 不得让契约要求 index.html。"""
    task = (
        "你是 js_physics 工程师，在 ~/Desktop/qa_mario 下只写 qa_mario_physics.js "
        "这一个文件。不要写关卡/渲染，不要碰 index.html。三个文件互不 import，"
        "唯一共享是 window.Mario* 命名空间。"
    )
    paths = extract_expected_write_paths(task)
    assert "index.html" not in paths, paths
    assert "qa_mario_physics.js" in paths, paths


def test_qa_mario_js_contract_passes_without_index_html():
    """端到端：JS 节点只写了自己的 .py/.js，契约应通过（不要求 index.html）。"""
    task = (
        "你是 js_physics 工程师，在 ~/Desktop/qa_mario 下只写 qa_mario_physics.js "
        "这一个文件。不要写关卡/渲染，不要碰 index.html。"
    )
    results = [_wrote("~/Desktop/qa_mario/qa_mario_physics.js")]
    ev = evaluate_completion_contract(task, results)
    assert ev["ok"] is True, ev["detail"]
    assert "index.html" not in ev["missing_files"], ev["detail"]
