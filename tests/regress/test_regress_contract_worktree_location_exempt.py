"""回归: 完成契约的 worktree/主仓 落点豁免（session 51849de0 P1-3 现场）

## 现场（2026-12-05, session 51849de0, P1-3 任务）

agent 的计划 §1 要求它在 git worktree（vtr-class-activity-p13, baseline 6047e25）
里干活，实际却把功能代码写进了主仓 `/Users/Admin/Desktop/vtr-class`
（漂移到分支 feature/activity-admin-discussion @ 9aadc87）。完成契约按
**worktree 基线**前缀解析必需文件 → 报「位置写错了 / 缺少必需文件」，
而每个必需文件在主仓里都物理存在。

修法（`completion_contract` 单一来源）：必需文件在预期路径（含 basename
兜底）不存在、但在**会话本次真写过的根目录**（`_written_paths` 父目录里
出现 ≥2 次的绝对根）下按同一子路径真在盘上 → 视为 PRESENT，硬拒降级
放行（不再产生「位置写错了」硬拒文案）。备选根全部没有 → 照旧硬拦，
门不是 no-op。备选根只从写证据面推导，不硬编码 Desktop/任何仓路径。
"""
import os

from core.multi_agent_v2.agents.completion_contract import (
    _alternative_roots_from_written,
    _exists_in_alternative_root,
    evaluate_completion_contract,
    extract_expected_write_paths,
)


def _wrote(path: str, content: str = "x = 1\n") -> dict:
    return {
        "success": True,
        "tool_call": {"name": "write_file", "arguments": {"path": path, "content": content}},
        "result": "written",
    }


def _make_deep_dir(tmp_path, *segments: str) -> str:
    """在 tmp_path 下造 3 层深的目录（绝对深度保证 ≥3），返回绝对路径。"""
    d = tmp_path.joinpath(*segments)
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


# ── 备选根推导口径 ─────────────────────────────────────────

def test_roots_require_two_writes_in_same_parent(tmp_path):
    wt = _make_deep_dir(tmp_path, "repo", "vtr-class", "wt-root")
    main = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root")
    scratch = _make_deep_dir(tmp_path, "repo", "vtr-class", "scratch-root")
    written = [
        os.path.join(wt, "a.py"),
        os.path.join(wt, "b.py"),
        os.path.join(main, "c.py"),
        os.path.join(main, "d.py"),
        os.path.join(scratch, "e.py"),  # 只写过一次 → 不构成本会话工作根
    ]
    roots = _alternative_roots_from_written(written)
    assert os.path.normpath(wt) in roots
    assert os.path.normpath(main) in roots
    assert os.path.normpath(scratch) not in roots


def test_shallow_root_not_accepted(tmp_path):
    """绝对深度 3 的根（/tmp/x 这类 scratch）不认作会话工作根。"""
    shallow = os.path.join("/", "tmp", f"sr_test_{os.getpid()}")
    os.makedirs(shallow, exist_ok=True)
    written = [os.path.join(shallow, "a.py"), os.path.join(shallow, "b.py")]
    roots = _alternative_roots_from_written(written)
    assert roots == [], roots


# ── (a) 预期前缀下缺、会话真写过的根下有 → 放行，不硬拒 ─────

def test_missing_under_expected_prefix_but_present_at_written_root_passes(tmp_path):
    """现场形态：必需文件按 worktree 前缀查缺，但主仓（会话真写过的根）下有 → ok。"""
    main = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root")
    wt_root = _make_deep_dir(tmp_path, "repo", "vtr-class", "wt-root")
    req = os.path.join(wt_root, "src", "feature.py")
    # 物理落点：主仓同子路径（会话真写进主仓的两处 + 功能代码）
    os.makedirs(os.path.join(main, "src"), exist_ok=True)
    with open(os.path.join(main, "src", "feature.py"), "w") as f:
        f.write("print('feature')\n")
    # 写证据面：会话真写进过主仓（≥2 处 → main 被认作根）
    written = [
        os.path.join(main, "a.py"),
        os.path.join(main, "b.py"),
        os.path.join(main, "src", "feature.py"),
    ]
    for p in written:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("x = 1\n")
    task = f"在 {wt_root} 下创建 src/feature.py 并实现活动管理。"
    ev = evaluate_completion_contract(task, [_wrote(p) for p in written])
    assert ev["ok"] is True, ev
    assert ev["missing_files"] == []
    assert ev["wrong_locations"] == {}
    assert "位置写错了" not in ev["detail"]
    assert "缺少必需文件" not in ev["detail"]


# ── (b) 预期位置有 → 照常放行（豁免不影响正路）──────────────

def test_present_at_expected_location_passes(tmp_path):
    wt_root = _make_deep_dir(tmp_path, "repo", "vtr-class", "wt-root")
    req = os.path.join(wt_root, "feature.py")
    with open(req, "w") as f:
        f.write("x = 1\n")
    task = f"在 {wt_root} 下创建 feature.py。"
    ev = evaluate_completion_contract(task, [_wrote(req)])
    assert ev["ok"] is True, ev
    assert ev["missing_files"] == []


# ── (c) 所有根都没有 → 照旧硬拦（门不是 no-op）─────────────

def test_missing_at_every_root_still_hard_reject(tmp_path):
    main = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root")
    wt_root = _make_deep_dir(tmp_path, "repo", "vtr-class", "wt-root")
    req = os.path.join(wt_root, "feature.py")
    # 会话写进过主仓（构成根），但 feature.py 哪儿都没有
    for p in (os.path.join(main, "a.py"), os.path.join(main, "b.py")):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("x = 1\n")
    task = f"在 {wt_root} 下创建 feature.py。"
    ev = evaluate_completion_contract(
        task, [_wrote(os.path.join(main, "a.py")), _wrote(os.path.join(main, "b.py"))]
    )
    assert ev["ok"] is False, ev
    assert any(os.path.basename(p) == "feature.py" for p in ev["missing_files"]), ev
    assert "缺少必需文件" in ev["detail"]


# ── (d) 「位置写错了」降级为放行（备选根有 → 不产生硬拒文案）─

def test_wrong_location_downgraded_when_alternative_root_has_file(tmp_path):
    main = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root")
    wt_root = _make_deep_dir(tmp_path, "repo", "vtr-class", "wt-root")
    # 物理落点：会话把 feature.py 写进了主仓（同 basename），且主仓有 ≥2 处写证据
    with open(os.path.join(main, "feature.py"), "w") as f:
        f.write("print('feature')\n")
    written = [os.path.join(main, "a.py"), os.path.join(main, "b.py"), os.path.join(main, "feature.py")]
    for p in written:
        with open(p, "w") as f:
            f.write("x = 1\n")
    task = f"在 {wt_root} 下创建 feature.py。"
    ev = evaluate_completion_contract(task, [_wrote(p) for p in written])
    assert ev["ok"] is True, ev
    # 被豁免 → 不再出现在 wrong_locations（旧口径会硬拒 + 「位置写错了」文案）
    assert ev["wrong_locations"] == {}
    assert "位置写错了" not in ev["detail"]


def test_wrong_location_still_flagged_when_nowhere_has_file(tmp_path):
    """对照：写到别处且备选根没有 → 「位置写错了」照旧硬拒（不误放）。"""
    main = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root")
    wt_root = _make_deep_dir(tmp_path, "repo", "vtr-class", "wt-root")
    scratch = _make_deep_dir(tmp_path, "repo", "vtr-class", "scratch-root")
    # feature.py 只写进了 scratch（该目录仅 1 次写 → 不构成根），且 main/wt 都没有
    with open(os.path.join(scratch, "feature.py"), "w") as f:
        f.write("print('feature')\n")
    for p in (os.path.join(main, "a.py"), os.path.join(main, "b.py")):
        with open(p, "w") as f:
            f.write("x = 1\n")
    task = f"在 {wt_root} 下创建 feature.py。"
    ev = evaluate_completion_contract(
        task,
        [
            _wrote(os.path.join(main, "a.py")),
            _wrote(os.path.join(main, "b.py")),
            _wrote(os.path.join(scratch, "feature.py")),
        ],
    )
    assert ev["ok"] is False, ev
    assert ev["wrong_locations"], ev
    assert "位置写错了" in ev["detail"]


# ── 单元口径 ────────────────────────────────────────────────

def test_exists_in_alternative_root_subpath(tmp_path):
    main = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root")
    req = os.path.join(main, "src", "feature.py")
    os.makedirs(os.path.join(main, "src"), exist_ok=True)
    with open(os.path.join(main, "src", "feature.py"), "w") as f:
        f.write("x = 1\n")
    written = [os.path.join(main, "a.py"), os.path.join(main, "b.py")]
    roots = _alternative_roots_from_written(written)
    hit = _exists_in_alternative_root(req, roots)
    assert hit is not None and os.path.normpath(hit) == os.path.normpath(main)


def test_exists_in_alternative_root_not_bare_prefix_collision(tmp_path):
    """/a/b 不该误认 /a/bc 为同根（os.sep 边界比对）。"""
    main = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root")
    other = _make_deep_dir(tmp_path, "repo", "vtr-class", "main-root2")
    with open(os.path.join(main, "feature.py"), "w") as f:
        f.write("x = 1\n")
    written = [os.path.join(main, "a.py"), os.path.join(main, "b.py")]
    roots = _alternative_roots_from_written(written)
    req = os.path.join(other, "feature.py")  # 在别的目录下，main 根下没有该子路径
    assert _exists_in_alternative_root(req, roots) is None
