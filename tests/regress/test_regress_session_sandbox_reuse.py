"""回归守卫 — 会话级沙盒复用 + 镜像增量缓存 (2026-10-23 用户拍板"就这么改")。

真实成本 (2026-10-23 实测): 每条命令一个一次性沙盒 → 引用 ~/bigproj
(32MB/500 文件) 时, 20 条命令 = 20 次全量拷贝 ≈ 每次 143ms 纯搬运;
且上一条命令的 cwd 产物在沙盒销毁后丢失, 下一条命令看不见。
Trae 型内核沙箱原地读写零拷贝 — 对策: 会话内家目录复用 + 镜像按
宿主 mtime/size 增量同步 (命中零拷贝), 镜像内容保持"宿主视角"
(沙盒里删了镜像文件, 下条命令仍见过宿主版本), 产物只保留会话内。
"""

import os

import pytest

from core.tools.sandbox_executor import SandboxExecutor

_QUERY = "cat ~/demo_proj/README.md"
_APPEND = "echo tick >> ~/session_log.txt"


def _setup_demo(home, content="host-version\n"):
    proj = home / "demo_proj"
    proj.mkdir(exist_ok=True)
    (proj / "README.md").write_text(content, encoding="utf-8")


@pytest.fixture
def session_env(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_SANDBOX_EXPORT", raising=False)
    monkeypatch.setenv("XIAOLEI_SESSION_SANDBOX", "1")  # 显式开 (测试模式默认关)
    _setup_demo(tmp_path)
    return tmp_path


def _mk():
    return SandboxExecutor()


@pytest.mark.asyncio
async def test_session_products_persist_across_commands(session_env):
    """同一 session_id 的两条命令在一个家目录里 → 上一条的产物可见 (T1)"""
    ex = _mk()
    r1 = await ex.execute_shell(_APPEND, session_id="sess-T1")
    assert r1.status.value == "completed", r1.error_message
    r2 = await ex.execute_shell(_APPEND, session_id="sess-T1")
    assert r2.status.value == "completed", r2.error_message
    r3 = await ex.execute_shell("cat ~/session_log.txt", session_id="sess-T1")
    assert r3.status.value == "completed", r3.error_message
    assert r3.stdout.count("tick") == 2, f"复用会话必须攒起产物: {r3.stdout!r}"


@pytest.mark.asyncio
async def test_different_sessions_isolated(session_env):
    """不同 session_id 各自的家 → A 的产物 B 看不见 (T5)"""
    ex = _mk()
    await ex.execute_shell(_APPEND, session_id="sess-B-A")
    r = await ex.execute_shell("cat ~/session_log.txt 2>/dev/null || true", session_id="sess-B-B")
    assert "tick" not in r.stdout, f"B 会话不许看见 A 的产物: {r.stdout!r}"
    r2 = await ex.execute_shell("cat ~/session_log.txt", session_id="sess-B-A")
    assert r2.status.value == "completed", r2.error_message
    assert r2.stdout.count("tick") == 1


@pytest.mark.asyncio
async def test_mirror_hits_cache_and_stays_host_view(session_env):
    """T2+T4 分两个断言点: 第二条命令命中缓存零拷贝;
    命中前提是镜像文件还在——被 rm 过的场景单独在下一例验证宿主视角"""
    ex = _mk()
    r1 = await ex.execute_shell(_QUERY, session_id="sess-M")
    assert "host-version" in r1.stdout
    r2 = await ex.execute_shell(_QUERY, session_id="sess-M")
    assert r2.status.value == "completed", r2.error_message
    assert "host-version" in r2.stdout
    assert any("命中" in n for n in r2.notes), f"第二条必须命中镜像缓存: {r2.notes}"

    # T4 (宿主视角): 沙盒里删掉镜像文件 → 下条命令仍见宿主版本, 不带沙盒状态
    r3 = await ex.execute_shell("rm ~/demo_proj/README.md", session_id="sess-M")
    assert r3.status.value == "completed", r3.error_message
    r4 = await ex.execute_shell(_QUERY, session_id="sess-M")
    assert "host-version" in r4.stdout, "沙盒里的 rm 不许带到下条命令 (宿主视角)"


@pytest.mark.asyncio
async def test_mirror_increments_when_host_changes(session_env):
    """T3: 两条命令**之间**宿主文件变了 → 增量同步必须把新内容送进去"""
    ex = _mk()
    r1 = await ex.execute_shell(_QUERY, session_id="sess-I")
    assert "host-version" in r1.stdout
    _setup_demo(os.environ["HOME"] and __import__("pathlib").Path(os.environ["HOME"]),
                content="host-version-CHANGED\n")
    r2 = await ex.execute_shell(_QUERY, session_id="sess-I")
    assert r2 is not None
    assert "host-version-CHANGED" in r2.stdout, f"宿主变更必须增量同步: {r2.stdout!r}"


@pytest.mark.asyncio
async def test_one_shot_default_without_session(session_env):
    """不传 session_id (复用开着) → 旧的一次性沙盒语义不变 (T6): 产物不跨命令"""
    ex = _mk()
    await ex.execute_shell(_APPEND)
    r2 = await ex.execute_shell("cat ~/session_log.txt 2>/dev/null || true")
    assert "tick" not in r2.stdout, \
        f"无会话必须保持一次性沙盒 (上一条的产物不该可见): {r2.stdout!r}"


@pytest.mark.asyncio
async def test_env_off_disables_reuse(session_env, monkeypatch):
    """XIAOLEI_SESSION_SANDBOX=0 → 显式关掉, 传了 session_id 也不复用 (T7)"""
    monkeypatch.setenv("XIAOLEI_SESSION_SANDBOX", "0")
    ex = _mk()
    await ex.execute_shell(_APPEND, session_id="sess-OFF")
    r2 = await ex.execute_shell("cat ~/session_log.txt 2>/dev/null || true", session_id="sess-OFF")
    assert "tick" not in r2.stdout, "off 必须回到一次性沙盒"
