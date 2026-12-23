"""确认门②回归守卫 — 沙盒产物导出到桌面须经确认/开关, 单次执行只确认一次。

背景 (用户拍板的出墙三原则, 2026-10-22): 沙盒产物自动落 ~/Desktop 是
"把改动搬出墙体"的动作, 原先无确认步、无开关。语义:
- XIAOLEI_SANDBOX_EXPORT=off → 不导出, notes 如实说明;
- 无人值守 (无确认回调) → 沿用放行 (非破坏性, 只写新文件);
- 交互会话 → 权限服务确认, 会话授权缓存 → 只问一次;
- 单次沙盒执行内多个文件只确认一次 (不许逐文件弹窗轰炸)。
"""

import pytest

from core.tools.sandbox_executor import SandboxExecutor


def _reset_permission_state(cb=None):
    """权限/澄清两个单例复位, 隔离测试间缓存"""
    from core.services.clarification_service import get_clarification_service
    from core.services.permission_service import get_permission_service
    cs = get_clarification_service()
    cs._permission_ask_callback = cb
    svc = get_permission_service()
    svc._permissions_cache.clear()
    svc._session_permissions.clear()
    return cs, svc


def _desktop_files(home):
    d = home / "Desktop"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


@pytest.fixture
def hermetic_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XIAOLEI_SANDBOX_EXPORT", raising=False)
    return tmp_path

_TEST_CMD = "echo hi > ~/out.txt"


@pytest.mark.asyncio
async def test_unaskable_export_still_flows(hermetic_home):
    """无人值守 (无回调) → 沿用既有自动导出, notes 留痕"""
    _reset_permission_state(None)
    ex = SandboxExecutor()
    sr = await ex.execute_shell(_TEST_CMD)
    assert sr.status.value == "completed", sr.error_message
    assert _desktop_files(hermetic_home) == ["out.txt"]
    assert any("已导出" in n for n in sr.notes), sr.notes


@pytest.mark.asyncio
async def test_export_disabled_by_env(hermetic_home, monkeypatch):
    """XIAOLEI_SANDBOX_EXPORT=off → 不导出, notes 说明产物去向"""
    _reset_permission_state(None)
    monkeypatch.setenv("XIAOLEI_SANDBOX_EXPORT", "off")
    ex = SandboxExecutor()
    sr = await ex.execute_shell(_TEST_CMD)
    assert sr.status.value == "completed"
    assert _desktop_files(hermetic_home) == [], "off 必须不导出"
    assert any("未导出" in n for n in sr.notes), sr.notes


@pytest.mark.asyncio
async def test_askable_deny_blocks_export_and_asks_once(hermetic_home):
    """交互会话用户拒绝 → 不导出; 单次执行只弹一次确认"""
    calls = []

    async def cb_deny(q):
        calls.append(q)
        return "deny"

    _reset_permission_state(cb_deny)
    ex = SandboxExecutor()
    sr = await ex.execute_shell("echo a > ~/a.txt; echo b > ~/b.txt")
    assert sr.status.value == "completed"
    assert _desktop_files(hermetic_home) == [], "拒绝后必须零导出"
    assert len(calls) == 1, f"单次执行只确认一次, 实际弹了 {len(calls)} 次"
    assert any("未导出" in n for n in sr.notes), sr.notes
    # 弹窗里必须说清要导出什么
    assert "导出" in str(calls[0]), calls


@pytest.mark.asyncio
async def test_askable_allow_exports(hermetic_home):
    """交互会话用户放行 (allow_session) → 导出成功"""
    async def cb_allow(q):
        return "allow_session"

    _reset_permission_state(cb_allow)
    ex = SandboxExecutor()
    sr = await ex.execute_shell(_TEST_CMD)
    assert sr.status.value == "completed"
    assert _desktop_files(hermetic_home) == ["out.txt"]
    assert any("已导出" in n for n in sr.notes), sr.notes
