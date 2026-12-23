# tests/regress/test_regress_puzzle_playbook_injection.py
"""回归守卫: T3 · P1-2 puzzle/grid 任务分类 playbook (2026-11-30)。

来源: 交接报告 §T3 — ARC 14 号 44 次重推的根因: 谜题类任务没有专门的
解题 playbook (假设定量检验 / 级联补全 / 残块枚举 / 不变量声明 / 残块交接),
agent 每次重推都在"硬猜残块"。

机制: `react_core._derive_task_flags` 新增 "puzzle" 标志 (强词 arc/puzzle/网格/
宫格 单命中; 弱词 grid/pattern/图案/补全 需 train/test 数据词共现), 模块装配
(默认分支 + persona 分支) 命中即注入 `prompts/system/puzzle_playbook.txt`
(5 步), 并抬 `ctx.max_iterations` 到 50。

守卫点:
  1. 触发命中 → puzzle 标志 True;
  2. 非谜题任务 → puzzle 标志 False (负例必须, 零影响);
  3. playbook 文件存在且 5 步齐全;
  4. 源码接线: 两分支都注入 + 轮次抬升 + 标志进分类 (结构守卫)。
"""
import re
from pathlib import Path

import core.multi_agent_v2.agents.react_core as rc

REPO = Path(rc.__file__).resolve().parents[3]


class TestPuzzleFlag:
    def test_arc_task_triggers(self):
        f = _derive("根据 素材/puzzle.json 里的 train/test 样例, 补全 ARC 题的 test 网格, 写成 JSON")
        assert f["puzzle"] is True

    def test_strong_word_menwang(self):
        f = _derive("把这道网格推理题的空格按规律填上")
        assert f["puzzle"] is True

    def test_weak_word_needs_data_coccur(self):
        f = _derive("complete the pattern grid from the train/test examples")
        assert f["puzzle"] is True, "weak 词 + train/test 共现必须命中"

    def test_weak_word_without_data_no_trigger(self):
        f = _derive("写一个 grid 布局的 HTML 页面")
        assert f["puzzle"] is False, "普通 grid 代码任务不得触发"

    def test_code_task_no_trigger(self):
        f = _derive("实现一个 Flask 应用, 带 /api/test 端点")
        assert f["puzzle"] is False

    def test_arc_substring_no_false_positive(self):
        f = _derive("修改 markdown 文件里的表格")
        assert f["puzzle"] is False, "arc 子串 (mark/arcade) 不得误触发"

    def test_puzzle_strong_word(self):
        f = _derive("solve this ARC-AGI puzzle, data in train/test json")
        assert f["puzzle"] is True


def _derive(task_text: str) -> dict:
    # _derive_task_flags 吃 task 描述字符串 (内部取前 500 字小写)
    return rc._derive_task_flags(task_text)


class TestPlaybookFile:
    def test_file_exists_with_five_steps(self):
        p = REPO / "prompts" / "system" / "puzzle_playbook.txt"
        assert p.exists(), "playbook 文件必须存在"
        text = p.read_text(encoding="utf-8")
        for marker in ("定量检验", "不动点", "残块", "self_check", "下一步"):
            assert marker in text, f"playbook 缺步骤关键词 {marker!r}"


class TestWiringStructure:
    def test_both_branches_inject_module(self):
        src = (REPO / "core" / "multi_agent_v2" / "agents" / "react_core.py").read_text(encoding="utf-8")
        # 模块装配两处分支 + max_iterations 抬升
        assert src.count('modules.append("puzzle_playbook")') == 2, "默认 + persona 两分支都要注入"
        m = re.search(
            r'if _task_flags\.get\("puzzle"\):\s*\n(?:[ \t]*#[^\n]*\n)*'
            r'[ \t]*ctx\.max_iterations\s*=\s*max\(ctx\.max_iterations,\s*50\)',
            src,
        )
        assert m, "puzzle 任务轮次预算必须抬到 50"

    def test_flag_in_derivation(self):
        f = _derive("puzzle")
        assert "puzzle" in f, "标志必须进 _derive_task_flags 输出"
