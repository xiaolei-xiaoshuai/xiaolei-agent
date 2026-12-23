"""回归守卫: spec_reconcile/spec_progress/spec_trim_signal 实质检查 (2026-12-06)。

来源: spec 质检门从 "token 在交付物文本里出现"（keyword-surface matching）
改为 OpenCode 风格实质检查：
  - 文件路径类 token → os.path.exists（磁盘文件实际存在）
  - flag 类 token（--xxx） → repo_root 下代码文件中搜索该 flag 实际使用
  - 其它 → 降级字面匹配

之前的假阳性：交付物里写了 "支持 --dry" 就算 done，实际代码未实现。
之前的假阴性：文件 test_x.py 实际已落盘，交付物没逐字写路径就算 missing。

修法: middleware.py 新增 _spec_token_present / _file_exists / _flag_implemented，
spec_progress/spec_trim_signal/spec_reconcile 统一走 _spec_token_present，并新增
repo_root 参数（默认 None 向后兼容，降级旧口径）。
"""
import os
import tempfile
from pathlib import Path

import pytest

from core.multi_agent_v2.agents.spec_evidence import (  # noqa: E402
    _spec_token_present,
    spec_progress,
    spec_reconcile,
    spec_trim_signal,
)


# ── 辅助：建立带已存在/不存在文件与 flag 代码的临时 repo_root ──


def _make_repo(files):
    """files: {rel_path: content}。在 tmp_path 下建 repo，返回 repo_root。"""
    tmp = Path(tempfile.mkdtemp(prefix="spec_substantive_"))
    for rel, content in files.items():
        p = tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    return str(tmp)


# ── _spec_token_present 单元测试 ──


class TestSpecTokenPresent:
    def test_file_path_exists_returns_true(self):
        repo = _make_repo({"pkg/mod.py": "print(1)"})
        assert _spec_token_present("pkg/mod.py", "whatever", repo) is True

    def test_file_path_missing_returns_false(self):
        repo = _make_repo({"pkg/exists.py": "x = 1"})
        assert _spec_token_present("pkg/missing.py", "whatever", repo) is False

    def test_absolute_path_exists_returns_true(self):
        fd, path = tempfile.mkstemp(suffix=".py")
        os.close(fd)
        Path(path).write_text("print(1)", encoding="utf-8")
        try:
            assert _spec_token_present(path, "whatever", None) is True
        finally:
            os.remove(path)

    def test_absolute_path_missing_returns_false(self):
        assert _spec_token_present("/tmp/nonexistent_xyz_12345.py", "whatever", None) is False

    def test_flag_implemented_in_code_returns_true(self):
        repo = _make_repo({"cli.py": "if args.dry: print('dry')"})
        assert _spec_token_present("--dry", "whatever", repo) is True

    def test_flag_implemented_with_equals_returns_true(self):
        repo = _make_repo({"cli.py": "verbose=args.get('verbose', False)"})
        assert _spec_token_present("--verbose", "whatever", repo) is True

    def test_flag_not_in_code_returns_false(self):
        repo = _make_repo({"cli.py": "print('hello')"})
        assert _spec_token_present("--dry", "whatever", repo) is False

    def test_flag_no_repo_root_degrades_to_text_match(self):
        # 无 repo_root 时降级为字面匹配：交付物里出现 flag → True
        assert _spec_token_present("--dry", "支持 --dry 选项", None) is True
        assert _spec_token_present("--dry", "未实现", None) is False

    def test_other_token_degrades_to_text_match(self):
        assert _spec_token_present("JSON 输出", "已支持 JSON 输出", None) is True
        assert _spec_token_present("XML 输出", "已支持 JSON 输出", None) is False

    def test_empty_token_returns_false(self):
        assert _spec_token_present("", "whatever", None) is False


# ── spec_progress ──


class TestSpecProgressSubstantive:
    def test_file_path_token_done_when_exists(self):
        repo = _make_repo({"app/store.py": "class Store: ..."})
        snap = {"items": ["app/store.py", "app/missing.py"]}
        p = spec_progress(snap, "实现了 app/store.py", repo)
        assert p["done"] == 1
        assert p["total"] == 2
        assert p["missing"] == ["app/missing.py"]
        assert p["ratio"] == 0.5

    def test_file_path_token_missing_when_not_exists(self):
        repo = _make_repo({"app/exists.py": "x = 1"})
        snap = {"items": ["app/absent.py"]}
        p = spec_progress(snap, "app/absent.py 已完成", repo)
        # 实质检查：文件不存在 → missing，即使交付物文本里出现了路径
        assert p["done"] == 0
        assert p["missing"] == ["app/absent.py"]
        assert p["ratio"] == 0.0

    def test_flag_token_done_when_in_code(self):
        repo = _make_repo({"cli.py": "if args.dry: print('dry')"})
        snap = {"items": ["--dry", "--verbose"]}
        # 文本只提 --dry，不提 --verbose；代码里只有 --dry 真实使用
        p = spec_progress(snap, "支持 --dry 选项", repo)
        assert p["done"] == 1  # 只有 --dry 在代码里真实使用
        assert p["missing"] == ["--verbose"]

    def test_flag_token_no_repo_root_degrades_text_match(self):
        snap = {"items": ["--dry", "--verbose"]}
        p = spec_progress(snap, "--dry --verbose 都实现了", None)
        assert p["done"] == 2
        assert p["missing"] == []

    def test_other_token_degrades_text_match(self):
        snap = {"items": ["自定义指令", "默认配置"]}
        p = spec_progress(snap, "支持 自定义指令", None)
        assert p["done"] == 1
        assert p["missing"] == ["默认配置"]

    def test_no_spec_degrades(self):
        assert spec_progress(None, "anything") == {"done": 0, "total": 0, "ratio": 0.0, "missing": []}
        assert spec_progress({"items": []}, "anything") == {"done": 0, "total": 0, "ratio": 0.0, "missing": []}


# ── spec_trim_signal ──


class TestSpecTrimSignalSubstantive:
    def test_missing_flag_with_rationalization_returns_verdict(self):
        repo = _make_repo({"cli.py": "print('hi')"})  # 代码里没 --dry
        snap = {"items": ["--dry"]}
        # 文本里不提 --dry，但有合理化措辞 → --dry 被判 missing，返回 verdict
        text = ("实现了基础版，先出基础版，以后再迭代，留待后续完善。")
        verdict = spec_trim_signal(snap, text, repo)
        assert verdict != ""
        assert "--dry" in verdict

    def test_all_present_returns_empty(self):
        repo = _make_repo({"cli.py": "if args.dry: ..."})
        snap = {"items": ["--dry"]}
        verdict = spec_trim_signal(snap, "--dry 已实现", repo)
        assert verdict == ""

    def test_no_rationalization_returns_empty(self):
        repo = _make_repo({"cli.py": "print('hi')"})  # 代码里没 --dry
        snap = {"items": ["--dry"]}
        verdict = spec_trim_signal(snap, "正常交付文本，没有合理化措辞", repo)
        assert verdict == ""

    def test_no_spec_returns_empty(self):
        assert spec_trim_signal(None, "先基础版", None) == ""


# ── spec_reconcile ──


class TestSpecReconcileSubstantive:
    def test_file_exists_implemented_missing_when_absent(self):
        repo = _make_repo({"app/store.py": "class Store: ..."})
        snap = {"items": ["app/store.py", "app/ghost.py"]}
        r = spec_reconcile(snap, "交付物文本", "", repo)
        assert r["implemented"] == ["app/store.py"]
        assert r["missing_in_deliverable"] == ["app/ghost.py"]
        assert r["verdict"] == "FAIL"

    def test_all_implemented_pass(self):
        repo = _make_repo({"app/store.py": "class Store: ..."})
        snap = {"items": ["app/store.py"]}
        r = spec_reconcile(snap, "交付物文本", "", repo)
        assert r["verdict"] == "PASS"
        assert r["missing_in_deliverable"] == []

    def test_flag_implemented_in_code(self):
        repo = _make_repo({"cli.py": "verbose = True"})
        snap = {"items": ["--verbose"]}
        r = spec_reconcile(snap, "交付物", "", repo)
        assert r["implemented"] == ["--verbose"]
        assert r["verdict"] == "PASS"

    def test_flag_not_implemented_fail(self):
        repo = _make_repo({"cli.py": "print(1)"})
        snap = {"items": ["--dry"]}
        # 文本里不提 --dry，代码里也没 --dry → missing_in_deliverable
        r = spec_reconcile(snap, "交付物文本，不提 flag", "", repo)
        assert r["missing_in_deliverable"] == ["--dry"]
        assert r["verdict"] == "FAIL"

    def test_no_spec_no_spec(self):
        assert spec_reconcile(None, "anything")["verdict"] == "NO_SPEC"

    def test_repo_root_none_degrades_text_match(self):
        # 无 repo_root 时：非路径非 flag token 降级为旧字面匹配口径
        snap = {"items": ["自定义指令"]}
        r = spec_reconcile(snap, "支持 自定义指令", "", None)
        assert r["verdict"] == "PASS"
        assert r["implemented"] == ["自定义指令"]
