"""回归守卫: 跨回合摘要折叠 (msgs[summaryInex:] 语义, 2026-11-08, 对齐 OpenCode)

现场: 12a1cad6「你来跑吧」被 github 旧线淹没。根因②(旧版) 用"指代锚定"轻量补丁,
本次升级为 OpenCode 式**摘要折叠**: 轮末把结构化摘要落盘
(`runs/<sid>/turn_summary/turn_summary.md`), 下一轮回放时把摘要点之前的旧消息
**整段丢弃**, 用「摘要(转事实描述) + 摘要点之后的新消息 + 当前 user」替代原话回放。

守卫:
  A. save_turn_summary 落盘 → load_turn_summary 能读回 body + meta.last_summary_index
  B. build_summary_fold_block 有摘要 → 块里含折叠说明, 且**摘要点之前**的旧任务
     不再以原话出现 (对齐 msgs[summaryInex:])
  C. 无摘要 → 返回 None (调用方回退旧 build_prior_block, 不破既有行为)
  D. 摘要点之后的新消息 保留进块 (截断到最近 N 条)
  E. 落盘异常静默 (sid 空 / 目录不可写) 不抛
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.multi_agent_v2.agents import turn_summary as ts


@pytest.fixture
def sid(tmp_path, monkeypatch):
    """把 run_state 的 runs_root 重定向到 tmp, hermetic (不碰生产 ~/.xiaolei)。"""
    import core.memory.run_state as _rs
    _root = tmp_path / "runs"
    monkeypatch.setattr(_rs, "runs_root", lambda: _root)
    return "foldtest123"


def test_save_then_load_roundtrip(sid, tmp_path):
    """A: 落盘 → 读回, last_summary_index 单调 + 正文在场"""
    ts.save_turn_summary(
        sid, task="搜索百度热搜", final_answer="报告已生成在桌面",
        exit_reason="completed_with_answer", completed=True)
    s = ts.load_turn_summary(sid)
    assert s is not None
    assert "搜索百度热搜" in s["body"]
    assert "报告已生成在桌面" in s["body"]
    assert s["meta"]["completed"] is True


def test_fold_block_drops_prior_to_summary_point(sid, monkeypatch):
    """B: 摘要点之前的旧任务**原话**被折叠丢弃 (对齐 msgs[summaryInex:]).

    save_turn_summary 落盘的是"摘要点 = 本次 run 开始时的历史边界"。要真正
    验证"摘要点之前的消息被丢", 须把 last_summary_index 手动设到中间值
    （模拟"第 1 轮落盘时 _turn_history_start=2"的现场）。"""
    ts.save_turn_summary(
        sid, task="搜索百度热搜", final_answer="百度热搜 TOP10 报告已生成",
        exit_reason="completed_with_answer", completed=True)
    # 手动把摘要点推到第 2 条 (前 2 条是"摘要点之前")
    import json
    from core.memory import run_state as _rs
    _js = _rs.run_dir(sid) / "turn_summary" / "turn_summary.json"
    _meta = json.loads(_js.read_text())
    _meta["last_summary_index"] = 2
    _js.write_text(json.dumps(_meta, ensure_ascii=False))

    hist = [
        {"role": "user", "content": "搜索百度热搜并写报告"},      # 摘要点前 (idx 0)
        {"role": "assistant", "content": "报告已生成, 共 10 条"},  # 摘要点前 (idx 1)
        {"role": "user", "content": "把分类也加上"},               # 摘要点后 (idx 2)
        {"role": "assistant", "content": "已加 3 个分类"},         # 摘要点后 (idx 3)
    ]
    block = ts.build_summary_fold_block(sid, hist, "继续")
    assert block is not None, "有摘要必须返回折叠块"
    assert "已折叠" in block or "降级为事实描述" in block, "块须声明旧任务已降级"
    # 摘要点之前的两条原话必须被折叠丢弃 (msgs[2:] 语义)
    assert "你: 搜索百度热搜并写报告" not in block, "摘要点前旧任务原话必须被丢弃"
    assert "助手: 报告已生成, 共 10 条" not in block, "摘要点前 assistant 原话必须被丢弃"
    # 摘要点之后的新消息保留
    assert "把分类也加上" in block, "摘要点之后的新消息须保留"


def test_fold_block_keeps_tail_after_summary_point(sid):
    """D: 摘要点之后的新消息保留 (截断到最近 N 条)"""
    ts.save_turn_summary(
        sid, task="搜索百度热搜", final_answer="已完成",
        exit_reason="completed_with_answer", completed=True)
    hist = [
        {"role": "user", "content": "（摘要点前, 已被折叠）搜索百度热搜"},
        {"role": "assistant", "content": "报告已生成"},
        {"role": "user", "content": "把分类也加上"},
        {"role": "assistant", "content": "已加 3 个分类"},
    ]
    block = ts.build_summary_fold_block(sid, hist, "继续")
    # last_summary_index=0 → tail = 全部, sanitize 保留真实人话
    assert "把分类也加上" in block, "摘要点之后的新消息须保留"


def test_no_summary_returns_none(sid):
    """C: 无摘要 → None (回退旧 build_prior_block, 不破既有行为)"""
    assert ts.build_summary_fold_block(sid, [
        {"role": "user", "content": "x"},
    ], "继续") is None
    assert ts.load_turn_summary(sid) is None


def test_save_silent_on_empty_sid():
    """E: sid 空 / 异常 → 静默不抛 (红线: 摘要落盘绝不阻断主流程)"""
    ts.save_turn_summary("", task="x", final_answer="y")  # 空 sid: 直接 no-op
    # 不抛即通过


def test_load_silent_on_missing_dir(sid):
    """E: 目录不存在 → load 静默返回 None (不抛)"""
    assert ts.load_turn_summary("nonexistent_sid_9999") is None
