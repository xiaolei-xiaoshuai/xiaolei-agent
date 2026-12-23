"""回归守卫：任务点名的测试目标必须真的跑了才算验证过（任务↔事实精确绑定）。

背景（2026-11-09 demo5 暴露的最后一块缺口）：
契约门已经能认「任务要求跑 pytest tests/test_a.py」，但旧匹配口径下
`_command_matches_required` 对"任务点名了具体测试文件/类、实际命令没点名"
这类情况会误放行 —— 跑了 `pytest` 全量、甚至跑了别的脚本，都算"跑过了"。

修法：`_command_targets()` 提取命令里的测试目标 token（tests/ 目录、
test_*.py 文件、TestXxx 类名），`_command_matches_required` 要求
**任务点名的目标必须在实际命令的目标里被覆盖**（同名子串 / 目录包含）
才算同一件事；任务没点名目标（裸 pytest / npm test）→ 保持同族口径不误杀。

红线：
- 目录包含（跑了 pytest tests/ 覆盖 tests/test_a.py）必须放行
- 完全没点名目标（pytest 全量）顶替「点名文件/类」的要求必须拦截
"""
from core.multi_agent_v2.agents import completion_contract as cc

MATCH = cc._command_matches_required


def test_named_file_requires_named_run():
    """任务点名 tests/test_a.py，实际跑 pytest 全量（无目标）→ 不算跑过。"""
    assert MATCH("pytest", "pytest tests/test_a.py") is False


def test_named_class_requires_named_run():
    """任务点名类 TestSorter，实际跑 pytest 全量 → 不算跑过。"""
    assert MATCH("pytest", "pytest TestSorter") is False


def test_named_file_passed_by_dir_run():
    """任务点名 tests/test_a.py，实际跑 pytest tests/（目录覆盖）→ 算跑过。"""
    assert MATCH("pytest tests/", "pytest tests/test_a.py") is True


def test_named_file_passed_by_exact_run():
    """任务点名 tests/test_a.py，实际跑同名命令 → 算跑过。"""
    assert MATCH("pytest tests/test_a.py", "pytest tests/test_a.py") is True


def test_named_class_passed_by_exact_run():
    """任务点名 TestSorter，实际跑 pytest TestSorter → 算跑过。"""
    assert MATCH("pytest TestSorter", "pytest TestSorter") is True


def test_no_named_target_keeps_family_caliber():
    """任务没点名目标（裸 pytest），实际跑 pytest → 同族放行，不误杀。"""
    assert MATCH("pytest", "pytest") is True
    assert MATCH("npm test", "npm test") is True
    # 同族不同命令写法也算
    assert MATCH("python3 -m pytest", "pytest") is True


def test_python_smoke_cannot_substitute_named_pytest():
    """任务点名 pytest，实际跑 python app.py（冒烟）→ 不算验证。"""
    assert MATCH("python3 app.py", "pytest") is False


def test_cross_family_never_matches():
    """跨族（go test vs npm test）永远不算同一件事。"""
    assert MATCH("go test ./...", "npm test") is False
    assert MATCH("npm test", "go test ./...") is False
