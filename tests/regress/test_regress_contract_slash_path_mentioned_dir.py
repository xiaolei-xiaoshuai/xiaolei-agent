"""回归: 含 / 相对路径 × 任务点名目录 物理检查 (2026-12-20).

## 现场 (oil-pipe 会话 b0f4a8a1 的伴生坑)

任务文本点名工作目录 `/Users/Admin/Desktop/oil-pipe`, 交付物写
`pipeline-auth/src/main/resources/application.yml` (含 / 的相对路径)。
契约按 **cwd** 严格判定 —— 而 cwd 是 agent 仓库 (小雷版agent), 不是任务所在
目录 → 原样 `os.path.exists` 永远 False → 「缺少必需文件」, 哪怕该子路径在
任务点名目录下物理存在。

## 修法 (completion_contract._required_file_present)

含 / 的必需路径在 cwd 判不存在后, 追加一道: **任务文本点名的目录**
(hint_dirs = _dirs_mentioned_in) 下按同一相对子路径原样物理存在 → 视为
present (cwd ≠ 任务目录 是路径解析口径问题, 不是「写错地方」)。
精确 join, 不做模糊 basename 匹配 —— 「写错地方仍判缺」的严口径不变
(目标子路径在点名目录下**不在** → 照旧 missing)。

## 守卫
  · 点名目录下子路径物理存在 → 满足 (含波浪号目录 expanduser);
  · 子路径哪儿都不在 → 仍判缺 (严口径不回退);
  · 写到了别的目录 (目标子路径不存在) → 仍判缺, 位置写错了照报。
"""
import os

import core.multi_agent_v2.agents.completion_contract as cc
from core.multi_agent_v2.agents.completion_contract import (
    _required_file_present,
)


def _with_file(root, rel):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    p = os.path.abspath(p)
    with open(p, "w", encoding="utf-8") as f:
        f.write("x")
    return p


def test_slash_relative_path_present_under_mentioned_dir(tmp_path):
    root = tmp_path / "oil-pipe"
    rel = "pipeline-auth/src/main/resources/application.yml"
    _with_file(str(root), rel)
    assert _required_file_present(
        rel, written=[], hint_dirs=[str(root)]
    ), "任务点名目录下按同一子路径物理存在 → present"


def test_slash_relative_path_missing_everywhere_still_missing(tmp_path):
    root = tmp_path / "oil-pipe"
    root.mkdir()
    rel = "pipeline-auth/src/main/resources/application.yml"
    assert not _required_file_present(
        rel, written=[], hint_dirs=[str(root)]
    ), "子路径哪儿都不在 → 严口径照判缺"


def test_written_elsewhere_still_missing(tmp_path):
    root = tmp_path / "oil-pipe"
    other = tmp_path / "repo"
    rel = "sub/x.yml"
    _with_file(str(root), rel + ".bak")  # 目标子路径本身不存在
    _with_file(str(other), rel)          # 真写到了别的目录
    written = [os.path.join(str(other), rel)]
    assert not _required_file_present(
        rel, written=written, hint_dirs=[str(root)]
    ), "写到别处且目标位置不存在 → 仍判缺 (不放宽)"


def test_no_hint_dirs_no_fallback(tmp_path):
    # 对照组: 未点名任何目录 (hint_dirs 空) → 不做物理兜底, 照旧判缺
    other = tmp_path / "repo"
    _with_file(str(other), "sub/x.yml")
    assert not _required_file_present("sub/x.yml", written=[], hint_dirs=[])
