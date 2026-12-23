"""P0-2 + ③ 守卫: 便签补进度地图 (todos/已改文件) + 末尾强制二选一看历史 (2026-11-30, 10e5011d 现场)。

P0-2: 便签任务段以前只渲染 任务/状态/摘要 三行 — todos 落盘了 JSON 但正文不
     渲染, files_written 连存都没有。下一 run 开场没有进度地图 → 从头重读打转。
     修法: _render_segment 单一来源, 每段补「- 进度: N/M · 未完成: …」与
     「- 已改文件: …」两行; save_turn_summary 新增 files_written 参数
     (react_core 调用点接 run_state._files_written, 与 goal 快照同源)。
③:   便签末尾强制二选一 — 开工前必须去看历史, 且只走一条路 (判定发生在生成时,
     代码判不靠模型掂量): RUN 目录记录完整 → 读 RUN 目录
     (task.md + evidence.md + turn_summary.json); 不完整 → search_history 翻
     会话账本。两条指令互斥, 不许两边都翻、不许跳过。

红线:
- 缺 todos / 缺 files 的旧数据回退不破 (对应行不出现, 既有 3 行语义不变)。
- runs_root monkeypatch 到 tmp_path, 永不写生产 ~/.xiaolei/。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.memory import run_state as _rs
from core.multi_agent_v2.agents import turn_summary as _ts


@pytest.fixture(autouse=True)
def _hermetic_runs(tmp_path, monkeypatch):
    """runs_root 指到 tmp — save/load/hint 全部落在测试目录内。"""
    monkeypatch.setattr(_rs, "runs_root", lambda: tmp_path / "runs")
    yield tmp_path


def _mk_run_dir(sid: str, files: dict) -> Path:
    """造 runs/<sid>/ + 指定文件 (内容任意非空即可)。"""
    d = Path(_rs.runs_root()) / sid
    d.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (d / name).write_text(content, encoding="utf-8")
    return d


def _save(sid: str, **kw) -> None:
    _ts.save_turn_summary(
        sid,
        task="教学班写入 (class-domain-writes)",
        final_answer="干了一部分",
        exit_reason="idle_round_limit",
        completed=False,
        **kw,
    )


def _tail_of(block: str) -> str:
    """便签最后一行 (2026-12-19 迁移后 = 事实账本 facts.json 行, 见 _facts 注释)。"""
    return block.strip().splitlines()[-1]


def _instr_of(block: str) -> str:
    """「开工前强制」指令行 (完整/不完整二选一那条)。
    2026-12-19 迁移: fact-ledger 线在指令行之后追加了「完成判定以客观事实为准:
    先读 facts.json」行 → 指令行从块末上移一位, 原对 _tail_of 的断言改对本行。"""
    return next(l for l in block.splitlines() if l.startswith("**开工前强制"))


def _facts_line(block: str) -> str:
    """事实账本行 (ledger 默认开时在指令行之后追加, 现为块末行)。"""
    return _tail_of(block)


# ── P0-2: 便签正文补进度地图 ─────────────────────────────────────────────────


class TestStickyNoteProgressMap:
    def test_save_with_todos_and_files_renders_map(self, tmp_path):
        _save("s1", todos=[
            {"content": "确认分支", "status": "completed"},
            {"content": "写 class.yaml", "status": "pending"},
            {"content": "跑全量单测", "status": "in_progress"},
        ], files_written=["/repo/class.yaml", "/repo/router.py"])
        s = _ts.load_turn_summary("s1")
        assert s and "body" in s
        body = s["body"]
        # 进度行: 1/3 + 未完成清单 (in_progress 也算未完成)
        assert "进度: 1/3" in body
        assert "未完成: 写 class.yaml / 跑全量单测" in body
        # 文件行
        assert "已改文件: /repo/class.yaml, /repo/router.py" in body
        # 旧三行语义保留
        assert "## 任务: 教学班写入 (class-domain-writes)" in body
        # 2026-12-19 迁移: 状态行措辞「在途」→「❌ 未完成 (exit=…)」
        # (turn_summary._render_segment 单一来源, 非完成类统一渲染 ❌ 未完成 + exit_reason)
        assert "- 状态: ❌ 未完成" in body
        # 2026-12-19 迁移: 摘要行在 facts 账本在场时被包「(agent 自述·仅供参考)」
        # 前缀 (自述降级, 完成判定以客观账本为准)
        assert "（agent 自述·仅供参考）干了一部分" in body

    def test_save_without_todos_or_files_renders_no_new_lines(self, tmp_path):
        """旧调用方 (不传 todos/files) → 正文仍是旧 3 行, 不破既有守卫。"""
        _save("s2")
        body = _ts.load_turn_summary("s2")["body"]
        assert "## 任务:" in body
        assert "进度:" not in body
        assert "已改文件:" not in body
        # json 里字段缺省存在但为空
        seg = json.loads((_rs.run_dir("s2") / "turn_summary" / "turn_summary.json")
                         .read_text())["tasks"][-1]
        assert seg["todos"] == []
        assert seg["files_written"] == []

    def test_real_10e5011d_shape_renders_3_of_7(self, tmp_path):
        """10e5011d 真实 turn_summary.json 形状: 7 todo 完成 3 个 → 进度 3/7。"""
        _save("s3", todos=[
            {"content": "确认分支", "status": "completed"},
            {"content": "class.yaml", "status": "completed"},
            {"content": "router.py", "status": "completed"},
            {"content": "main_agent 接入", "status": "in_progress"},
            {"content": "tests≥25", "status": "pending"},
            {"content": "全量单测", "status": "pending"},
            {"content": "README/文档", "status": "pending"},
        ], files_written=["/Users/Admin/Desktop/vtr-class/class.yaml"])
        body = _ts.load_turn_summary("s3")["body"]
        assert "进度: 3/7" in body
        assert "未完成: main_agent 接入 / tests≥25 / 全量单测 / README/文档" in body
        # 10e5011d 的教训: completed 字段错判"已完成"后, 正文的"未完成"清单
        # 是下一 run 唯一能自救的地图 — 它必须渲染出来。
        assert "已改文件: /Users/Admin/Desktop/vtr-class/class.yaml" in body

    def test_files_dedup_and_capped_at_20(self, tmp_path):
        files = [f"/repo/f{i}.py" for i in range(25)] + ["/repo/f0.py"] * 3
        _save("s4", files_written=files, todos=[])
        seg = json.loads((_rs.run_dir("s4") / "turn_summary" / "turn_summary.json")
                         .read_text())["tasks"][-1]
        assert len(seg["files_written"]) == 20
        assert seg["files_written"][0] == "/repo/f0.py"  # 保序
        assert seg["files_written"].count("/repo/f0.py") == 1  # 去重


# ── ③: 便签末尾强制二选一 ────────────────────────────────────────────────────


class TestForcedHistoryTail:
    def test_run_dir_complete_points_to_run_dir(self, tmp_path):
        _mk_run_dir("s5", {"task.md": "原任务", "evidence.md": "read_file ✅ ..."})
        _save("s5")
        block = _ts.build_summary_fold_block("s5", [], "继续做")
        assert block is not None
        tail = _instr_of(block)  # 2026-12-19 迁移: 断言目标从块末行改到指令行
        assert "记录完整" in tail
        assert f"{_rs.runs_root()/'s5'}/task.md" in tail
        assert "evidence.md" in tail
        assert "turn_summary.json" in tail
        assert "search_history" not in tail
        assert "禁止从头重读全部源码" in tail
        # fact-ledger 线新增: 块末行 = 完成判定以客观事实为准 (facts.json)
        facts = _facts_line(block)
        assert "完成判定以客观事实为准" in facts
        assert "facts.json" in facts

    def test_run_dir_missing_falls_back_to_logs(self, tmp_path):
        """RUN 目录不存在 (子代理/老会话) → 走日志通道。"""
        _save("s6")
        block = _ts.build_summary_fold_block("s6", [], "继续做")
        assert block is not None
        tail = _instr_of(block)  # 2026-12-19 迁移: 断言目标从块末行改到指令行
        assert "记录不完整" in tail
        assert "search_history" in tail
        assert "会话账本" in tail
        assert "task.md" not in tail
        # 事实账本行照常在块末 (指路的 facts.json 路径存在与否不影响追加)
        assert "完成判定以客观事实为准" in _facts_line(block)

    def test_run_dir_without_task_md_is_incomplete(self, tmp_path):
        """目录在但缺 task.md (原任务锚) → 不算完整, 走日志。"""
        _mk_run_dir("s7", {"evidence.md": "..."})
        _save("s7")
        tail = _instr_of(_ts.build_summary_fold_block("s7", [], "继续做"))
        assert "记录不完整" in tail
        assert "search_history" in tail

    def test_notes_md_alone_counts_complete(self, tmp_path):
        """task.md + notes.md (无 evidence) → 也够完整。"""
        _mk_run_dir("s8", {"task.md": "原任务", "notes.md": "进度快照"})
        _save("s8")
        tail = _instr_of(_ts.build_summary_fold_block("s8", [], "继续做"))
        assert "记录完整" in tail

    def test_mutual_exclusion_only_one_path(self, tmp_path):
        """两条指令互斥: 同一块里只出现一条强制路径。
        2026-12-19 迁移: 互斥判定对象 = 指令行 (_instr_of); 事实账本行
        (fact-ledger 线追加在指令行之后) 不属于互斥二选一, 两种情况都在。"""
        _mk_run_dir("s9", {"task.md": "x", "evidence.md": "y"})
        _save("s9")
        block_c = _ts.build_summary_fold_block("s9", [], "t")
        tail_c = _instr_of(block_c)
        assert "search_history" not in tail_c
        assert "记录完整" in tail_c
        assert "完成判定以客观事实为准" in _facts_line(block_c)

        _save("s10")  # 无 RUN 目录
        block_i = _ts.build_summary_fold_block("s10", [], "t")
        tail_i = _instr_of(block_i)
        assert "记录完整" not in tail_i
        assert "search_history" in tail_i
        assert "完成判定以客观事实为准" in _facts_line(block_i)

    def test_hint_path_comes_from_runs_root(self, tmp_path):
        """指路路径走 run_state.runs_root 单一来源 (测试里指到 tmp, 生产 ~/.xiaolei)。
        2026-12-19 迁移: 指路路径在指令行 (facts.json 行只是账本行, 非指路)。"""
        _mk_run_dir("s11", {"task.md": "x", "evidence.md": "y"})
        _save("s11")
        block = _ts.build_summary_fold_block("s11", [], "t")
        tail = _instr_of(block)
        assert str(tmp_path / "runs") in tail
        assert "~/.xiaolei" not in tail  # monkeypatch 后不许漏出生产路径


# ── 接线结构守卫: react_core 调用点必须传 files_written ─────────────────────


class TestWiring:
    def test_persist_run_state_passes_files_written(self):
        """_persist_run_state 的便签落盘点必须接上 run_state._files_written
        (与 goal 快照同源), 否则 P0-2 的『已改文件』行永远是空的。"""
        import core.multi_agent_v2.agents.react_core as rc
        src = Path(rc.__file__).read_text(encoding="utf-8")
        assert "files_written=_tsum_files" in src
        assert "_rs_tsum._files_written(ctx)" in src
        # _tsum_files 的兜底: 取不到就空列表, 不阻断落盘
        assert "_tsum_files: list = []" in src
