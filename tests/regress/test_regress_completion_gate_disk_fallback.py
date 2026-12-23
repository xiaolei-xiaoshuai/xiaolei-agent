"""回归守卫: 完成门零交付判定要认"磁盘上真实存在", 不能只看账本。

来源: 2026-10-31 21:47 真机 `/orchestrate 在桌面写一个超级马里奥游戏`
(run 1793454431)。6 个节点 5 个失败, 其中:

  · `ui_impl` 报 `missing_deliverable ... 系统中没有交付物写入记录`,
    但 `~/Desktop/mario_game/src/ui.js` 老老实实躺在磁盘上 (440 行);
  · `engine_impl` 同样被零交付门判死, 而 `src/engine.js` 已存在。

根因: `_has_real_deliverable` 只查两本账 —— TaskProgress 的 `file_written`
能力、以及主代理核实过的委派产物。沙箱自动导回桌面 / 写记录在超时前被冲掉
等场景账本是空的, 于是"文件在磁盘上"也判零交付。

修法: 增加第 3 条兜底 —— 节点**自己任务**（`_classification_task`,
优先 `_goal_anchor`）里声明的必需产物路径, 只要有一个真实存在且不在
系统临时根, 即视为有交付物。

注意边界:
  · 只认本节点自己的任务, 组合体 `task_description` 里夹带的上游回答路径
    不算（否则下游节点什么都没做也能蹭上游文件过关）;
  · 空文件不算交付物;
  · 临时根下的文件仍不算（防 scratch 当交付）。
"""

import os
import shutil
import tempfile
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.completion_contract import (
    extract_expected_write_paths,
)
from core.multi_agent_v2.agents.react_core import (
    _has_real_deliverable,
    _required_task_file_paths,
)


@pytest.fixture()
def plain_dir():
    """非临时根目录 (pytest 的 tmp_path 在 /var/folders 下, 会被判 scratch)。

    被测逻辑刻意把系统临时根排除在外, 所以这里在 cwd 下建目录, 用完删掉。
    """
    d = tempfile.mkdtemp(prefix="_gate_disk_fallback_", dir=os.getcwd())
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _ctx(task_text: str, *, anchor: str = "", task_description: str = ""):
    """最小 RunContext 桩: 账本为空, 只有任务文本。"""
    return SimpleNamespace(
        task_progress=None,
        _verified_deliverable_paths=[],
        task_description=task_description or task_text,
        _goal_anchor=anchor,
    )


def test_task_required_path_extraction_sanity(plain_dir):
    """前提校验: 提取器能从"写入 <abs path>"里拿到该路径。"""
    target = os.path.join(plain_dir, "ui.js")
    paths = extract_expected_write_paths(f"用 write_file 实现 UI，写入 {target}")
    assert target in paths, f"提取器没拿到任务里的产物路径: {paths}"


def test_existing_required_file_counts_as_deliverable(plain_dir):
    """文件在磁盘上、账本为空 → 算交付物（21:47 ui_impl 场景）。"""
    target = os.path.join(plain_dir, "ui.js")
    with open(target, "w", encoding="utf-8") as f:
        f.write("// ui\n")
    ctx = _ctx(f"用 write_file 实现 UI，写入 {target}")
    assert _required_task_file_paths(ctx) == [target]
    assert _has_real_deliverable(ctx) is True, (
        "文件真实存在却被判零交付 → 又会 missing_deliverable 误杀节点"
    )


def test_missing_required_file_still_blocks(plain_dir):
    """文件不存在 → 仍是零交付（不能把"什么都没做"放水）。"""
    ctx = _ctx(f"用 write_file 实现 UI，写入 {os.path.join(plain_dir, 'ui.js')}")
    assert _has_real_deliverable(ctx) is False


def test_empty_required_file_does_not_count(plain_dir):
    """空文件不算交付物（防"建个空壳就宣布完成"）。"""
    target = os.path.join(plain_dir, "ui.js")
    open(target, "w").close()
    ctx = _ctx(f"用 write_file 实现 UI，写入 {target}")
    assert _has_real_deliverable(ctx) is False


def test_temp_root_file_does_not_count():
    """临时根下的文件不算交付物（原语义: 防 scratch 当交付）。"""
    fd, target = tempfile.mkstemp(prefix="scratch_ui_deliverable_", suffix=".js")
    os.close(fd)
    try:
        ctx = _ctx(f"用 write_file 写入 {target}")
        assert _has_real_deliverable(ctx) is False, "临时根文件被当交付物"
    finally:
        try:
            os.remove(target)
        except OSError:
            pass


def test_task_description_noise_is_ignored(plain_dir):
    """组合体 task_description 里的上游路径不算本节点产物。

    子代理的 task_description 是 persona + 上游回答的拼接体, 里面常有
    "参考 /some/upstream/file.js"。若拿它提路径, 下游节点什么都不做也能
    蹭上游文件过关 → 必须只看本节点自己的任务（_goal_anchor）。
    """
    upstream = os.path.join(plain_dir, "engine.js")
    with open(upstream, "w", encoding="utf-8") as f:
        f.write("// upstream\n")
    final = os.path.join(plain_dir, "final.html")
    ctx = _ctx(
        f"整合工程，参考 {upstream}，最终写入 {final}",
        anchor=f"整合工程，最终写入 {final}",
        task_description=f"你是 Coder。参考 {upstream}，最终写入 {final}",
    )
    # 本节点要的 final.html 不存在; 上游 engine.js 存在但不算
    assert _has_real_deliverable(ctx) is False, (
        "上游文件被算成本节点交付物 → 下游可以空手过关"
    )


def test_no_task_text_returns_empty():
    """无任务文本 / 空 ctx → 不提路径, 行为与旧版一致。"""
    assert _required_task_file_paths(None) == []
    assert _required_task_file_paths(_ctx("")) == []
    assert _has_real_deliverable(None) is False
