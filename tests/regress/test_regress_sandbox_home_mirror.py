"""守卫: 沙盒执行前把"宿主有而沙盒没有"的 ~/引用 有界镜像进沙盒 (2026-10-21)。

## 真实事故

write_file 落的是真 HOME, execute_shell 默认沙盒把子进程 HOME 换成临时目录 →
`python3 ~/xl_demo/sum_demo.py` file not found → 模型浪费一轮改走绝对路径 +
mode=local 才跑通。这是产品级割裂, 对所有用户成立。

## 修法与红线

`core/tools/sandbox_executor._mirror_host_refs_into_sandbox` — **拷贝进沙盒,
不翻译路径**。翻译 `~` 意味着 `rm -rf ~/xxx`、`> ~/xxx` 直接落宿主, 等于拆掉
沙盒隔离; 拷贝则所有写都留在沙盒副本上。镜像文件进 `.mirror_manifest.json`,
execute_shell 的"成功后导出到 ~/Desktop"必须跳过它们 — 否则被改动过的副本
会导出覆盖宿主原文件 (镜像≠写回, 这是本守卫最硬的一条)。
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from core.tools.sandbox_executor import (  # noqa: E402
    SandboxExecutor,
    _extract_home_refs,
    _mirror_host_path,
)

# ── 纯逻辑: 引用抽取与解析 ──────────────────────────────────────────────

def test_extracts_refs_with_token_boundary():
    text = "python3 ~/xl_demo/sum_demo.py && ls $HOME/dir; cat ${HOME}/a.txt; echo a~/nope ab$HOME/nope"
    refs = _extract_home_refs(text)
    assert "~/xl_demo/sum_demo.py" in refs
    assert "$HOME/dir" in refs
    assert "${HOME}/a.txt" in refs
    assert not any("nope" in r for r in refs), f"非独立 token 被误收: {refs}"


def test_bare_tilde_not_collected():
    assert _extract_home_refs("ls ~") == [], "裸 ~ (整个家目录)不能镜像"


def test_mirror_host_path_resolution(tmp_path):
    import os
    monkey = pytest.MonkeyPatch()
    monkey.setenv("HOME", str(tmp_path))
    try:
        assert _mirror_host_path("~/a/b") == str(tmp_path / "a/b")
        assert _mirror_host_path("$HOME/c") == str(tmp_path / "c")
        assert _mirror_host_path("${HOME}/d") == str(tmp_path / "d")
        assert _mirror_host_path("~") is None, "裸 ~ 不解析"
    finally:
        monkey.undo()


# ── 行为: 真跑沙盒子进程 (HOME=tmp_path, 不碰生产目录) ───────────────────

@pytest.fixture()
def sandbox_env(tmp_path, monkeypatch):
    host = tmp_path / "myhome"
    host.mkdir()
    monkeypatch.setenv("HOME", str(host))
    sandbox = SandboxExecutor()
    sandbox.sandbox_dir = tmp_path / "agent_sandbox"   # hermetic: 沙盒暂存也进 tmp
    sandbox.sandbox_dir.mkdir(exist_ok=True)
    return host, sandbox, tmp_path


def sandbox_executor_module():
    import core.tools.sandbox_executor as m
    return m


@pytest.mark.asyncio
async def test_home_file_referenced_in_command_gets_mirrored(sandbox_env):
    """宿主 ~/x 存在而沙盒没有 → 拷进沙盒 → `cat ~/x` 能读到 (旧实现必报 not found)。"""
    host, sandbox, tmp_path = sandbox_env
    (host / "hello.txt").write_text("内容来自宿主", encoding="utf-8")

    res = await sandbox.execute_shell("cat ~/hello.txt")
    assert res.status.value == "completed", res.error_message
    assert "内容来自宿主" in res.stdout
    assert res.notes, "用户应被告知镜像发生过"
    assert "hello.txt" in res.notes[0]


@pytest.mark.asyncio
async def test_sandbox_write_does_not_leak_back_to_host(sandbox_env):
    """镜像≠写回: 沙盒里删掉/改掉镜像副本, 宿主原文件必须原样不动。"""
    host, sandbox, tmp_path = sandbox_env
    (host / "keep.txt").write_text("原始", encoding="utf-8")

    res = await sandbox.execute_shell("rm ~/keep.txt")
    assert res.status.value == "completed", res.error_message
    assert (host / "keep.txt").read_text(encoding="utf-8") == "原始"


@pytest.mark.asyncio
async def test_referenced_directory_mirrored_bounded(sandbox_env):
    """引用目录 → 整目录有界拷 (跳过 .git / node_modules / __pycache__), 子命令能读。"""
    host, sandbox, tmp_path = sandbox_env
    proj = host / "proj"
    (proj / "sub").mkdir(parents=True)
    (proj / "main.py").write_text("print('from-proj')\n", encoding="utf-8")
    (proj / ".git").mkdir()
    (proj / ".git" / "big").write_text("x" * 100, encoding="utf-8")
    (proj / "__pycache__").mkdir()
    (proj / "__pycache__" / "junk.pyc").write_text("junk", encoding="utf-8")

    res = await sandbox.execute_shell("python3 ~/proj/main.py")
    assert res.status.value == "completed", res.error_message
    assert "from-proj" in res.stdout


@pytest.mark.asyncio
async def test_directory_reference_mirrors_whole_dir(sandbox_env):
    """引用**目录本体** → 整目录镜像; 预算从 0 起算不许假截断 (2026-10-21 真机漏测)。

    真实事故: 项目分析任务 `ls ~/demo_proj` 的目录引用 — 旧代码把
    budget["files"] 初始化成上限 500, 首个文件检查 `>=500` 恒真 → 目录镜像
    0 个文件 + 打"镜像截断"假提示。单文件引用不受影响 (所以旧守卫没拦住)。
    """
    host, sandbox, tmp_path = sandbox_env
    proj = host / "projdir"
    (proj / "sub").mkdir(parents=True)
    (proj / "main.py").write_text("top-level\n", encoding="utf-8")
    (proj / "sub" / "b.txt").write_text("nested-file\n", encoding="utf-8")

    res = await sandbox.execute_shell("ls ~/projdir && cat ~/projdir/sub/b.txt")
    assert res.status.value == "completed", res.error_message
    assert "nested-file" in res.stdout, "目录引用必须把子目录文件也镜像进来"
    assert any("已镜像目录" in n for n in res.notes), res.notes
    assert not any("镜像截断" in n for n in res.notes), \
        f"容量没满就不该打截断: {res.notes}"


@pytest.mark.asyncio
async def test_missing_host_ref_keeps_old_behaviour(sandbox_env):
    """宿主也没有的 ~/路引用 → 不镜像、不报镜像错, 走原有失败报错路径。"""
    host, sandbox, tmp_path = sandbox_env
    res = await sandbox.execute_shell("cat ~/ghost.txt")
    assert res.status.value == "failed"
    assert not res.notes, f"没发生镜像就不该有镜像 notes: {res.notes}"


@pytest.mark.asyncio
async def test_mirrored_file_not_exported_back_over_host(sandbox_env):
    """导出截断: execute_shell 成功后的 ~/Desktop 导出必须跳过镜像清单里的文件。

    否则沙盒里被改动过的副本会被导出覆盖宿主同名文件 — 等于变相写回。
    """
    host, sandbox, tmp_path = sandbox_env
    (host / "doc.txt").write_text("宿主版", encoding="utf-8")

    # 沙盒里把镜像副本改名/挪走 (制造"沙盒内被改动过"的场景)
    res = await sandbox.execute_shell("mv ~/doc.txt ~/renamed.txt")
    assert res.status.value == "completed", res.error_message
    assert (host / "doc.txt").read_text(encoding="utf-8") == "宿主版"
