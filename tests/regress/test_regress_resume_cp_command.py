"""回归守卫: /resume <cp_id> 断点续跑命令 (P1, 2026-12-15)

验证:
  1. handle_resume 无参数 + 无检查点 → 提示「暂无可用检查点」
  2. handle_resume 无参数 + 有检查点 → 列出检查点 (新→旧, 含短 ID + 摘要)
  3. handle_resume <无效 cp_id> → 错误提示 + 列表提示
  4. handle_resume <有效 cp_id> → 回滚成功 + 成功消息 (短 ID + 文件列表)
  5. handle_resume <短 ID 前缀> → 前缀匹配成功回滚
  6. handle_resume 回滚失败 → 错误消息
  7. handle_resume 回滚后自动续跑 (handle_smart_request 被调用)
  8. handle_resume 续跑抛异常 → 警告, 不阻断回滚结果
  9. handle_resume 检查点摘要显示
  10. _short: 12 字符截断 / 空值保护
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from cli.handlers.resume_cp_handler import _short, handle_resume
from core.memory.compaction_checkpoint import (
    CompactionCheckpoint,
    CompactionManager,
    FileSnapshot,
    SessionState,
    reset_compaction_manager,
)
from core.memory.rollback_confirm import RollbackConfirmPayload


@pytest.fixture(autouse=True)
def _clean_manager():
    reset_compaction_manager()
    yield
    reset_compaction_manager()


def _make_cli(chat_handler=None):
    cli = SimpleNamespace()
    cli.chat_handler = chat_handler or SimpleNamespace(handle_smart_request=MagicMock())
    return cli


def _make_cp(cid: str, summary: str, files: list, ts: float) -> CompactionCheckpoint:
    state = SessionState(phase="coding", next_action="continue")
    snapshots = [
        FileSnapshot(
            path=p,
            sha256="abc",
            size=100,
            mtime=ts,
            saved_at=ts,
            patch_path=f"/tmp/patches/{p.replace('/', '_')}.patch",
        )
        for p in files
    ]
    return CompactionCheckpoint(
        summary=summary,
        tool_calls=[],
        state=state,
        timestamp=ts,
        token_estimate=50,
        checkpoint_id=cid,
        file_snapshots=snapshots,
    )


# ── 10: _short 工具函数 ──


def test_short_truncates_to_12():
    """短 ID 截断到 12 字符。"""
    assert _short("cp_abcdefghijk12345") == "cp_abcdefghi"


def test_short_empty():
    """空值返回破折号。"""
    assert _short("") == "—"
    assert _short(None) == "—"


# ── 1-3: 列表 / 无效 ID ──


@pytest.mark.asyncio
async def test_resume_no_args_no_checkpoints():
    """无参数 + 无检查点 → 提示暂无。"""
    cli = _make_cli()
    printed = []

    def _capture_print(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("cli.handlers.resume_cp_handler.print_info", side_effect=_capture_print), \
         patch("cli.handlers.resume_cp_handler.print_success"), \
         patch("cli.handlers.resume_cp_handler.print_error"), \
         patch("cli.handlers.resume_cp_handler.print_warning"):
        await handle_resume(SimpleNamespace(action=""), cli)

    assert any("暂无可用检查点" in p for p in printed)


@pytest.mark.asyncio
async def test_resume_no_args_lists_checkpoints():
    """无参数 + 有检查点 → 列出 (新→旧)。"""
    mgr = None  # 使用全局 manager, 通过 _make_cp 构造后需手动加入
    # 直接构造并加入全局 manager
    from core.memory.compaction_checkpoint import get_compaction_manager
    mgr = get_compaction_manager()
    cp_old = _make_cp("cp_100", "旧摘要", ["/tmp/a.py"], 100.0)
    cp_new = _make_cp("cp_200", "新摘要", ["/tmp/b.py"], 200.0)
    mgr.checkpoints = [cp_old, cp_new]

    cli = _make_cli()
    printed = []

    def _capture(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("cli.handlers.resume_cp_handler.print_info", side_effect=_capture):
        await handle_resume(SimpleNamespace(action=""), cli)

    output = "\n".join(printed)
    assert "新摘要" in output
    assert "旧摘要" in output
    assert "cp_200" in output
    assert "cp_100" in output
    # 新→旧: cp_200 应该在前面
    assert output.index("cp_200") < output.index("cp_100")


@pytest.mark.asyncio
async def test_resume_invalid_cp_id():
    """无效 cp_id → 错误提示 + 列表提示。"""
    cli = _make_cli()
    printed = []

    def _capture(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("cli.handlers.resume_cp_handler.print_error", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_info", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_success"), \
         patch("cli.handlers.resume_cp_handler.print_warning"):
        await handle_resume(SimpleNamespace(action="cp_nonexistent"), cli)

    output = "\n".join(printed)
    assert "未找到检查点" in output


# ── 4-6: 回滚执行 ──


@pytest.mark.asyncio
async def test_resume_valid_cp_rollback_success():
    """有效 cp_id → 回滚成功 + 成功消息 (短 ID + 文件列表)。"""
    from core.memory.compaction_checkpoint import get_compaction_manager
    mgr = get_compaction_manager()
    cp = _make_cp("cp_success_target", "成功回滚目标", ["/tmp/deliverable.py"], 1000.0)
    mgr.checkpoints.append(cp)

    cli = _make_cli()
    printed = []

    def _capture(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("core.memory.rollback_confirm._patches_restore", return_value={"ok": True}), \
         patch("pathlib.Path.exists", return_value=True), \
         patch("cli.handlers.resume_cp_handler.print_success", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_info", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_error"), \
         patch("cli.handlers.resume_cp_handler.print_warning"), \
         patch.object(cli.chat_handler, "handle_smart_request", new=MagicMock()):
        await handle_resume(SimpleNamespace(action="cp_success_target"), cli)

    output = "\n".join(printed)
    assert "已回滚到检查点" in output
    assert "cp_success" in output  # 短 ID
    assert "/tmp/deliverable.py" in output


@pytest.mark.asyncio
async def test_resume_short_id_prefix_match():
    """短 ID 前缀 → 匹配成功。"""
    from core.memory.compaction_checkpoint import get_compaction_manager
    mgr = get_compaction_manager()
    cp = _make_cp("cp_prefix_long_id_12345", "前缀测试", ["/tmp/x.py"], 1000.0)
    mgr.checkpoints.append(cp)

    cli = _make_cli()
    printed = []

    def _capture(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("core.memory.rollback_confirm._patches_restore", return_value={"ok": True}), \
         patch("pathlib.Path.exists", return_value=True), \
         patch("cli.handlers.resume_cp_handler.print_success", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_info"), \
         patch("cli.handlers.resume_cp_handler.print_error"), \
         patch("cli.handlers.resume_cp_handler.print_warning"), \
         patch.object(cli.chat_handler, "handle_smart_request", new=MagicMock()):
        await handle_resume(SimpleNamespace(action="cp_prefix"), cli)

    output = "\n".join(printed)
    assert "已回滚到检查点" in output


@pytest.mark.asyncio
async def test_resume_rollback_failure():
    """回滚失败 → 错误消息。"""
    from core.memory.compaction_checkpoint import get_compaction_manager
    mgr = get_compaction_manager()
    cp = _make_cp("cp_fail_target", "失败目标", ["/tmp/z.py"], 1000.0)
    mgr.checkpoints.append(cp)

    cli = _make_cli()
    printed = []

    def _capture(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("core.memory.rollback_confirm._patches_restore",
               return_value={"ok": False, "message": "patch 已损坏"}), \
         patch("pathlib.Path.exists", return_value=True), \
         patch("cli.handlers.resume_cp_handler.print_error", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_success"), \
         patch("cli.handlers.resume_cp_handler.print_info"), \
         patch("cli.handlers.resume_cp_handler.print_warning"), \
         patch.object(cli.chat_handler, "handle_smart_request", new=MagicMock()):
        await handle_resume(SimpleNamespace(action="cp_fail_target"), cli)

    output = "\n".join(printed)
    assert "回滚失败" in output
    assert "patch 已损坏" in output


# ── 7-9: 续跑 ──


@pytest.mark.asyncio
async def test_resume_auto_continues_after_rollback():
    """回滚成功后自动调用 handle_smart_request 续跑。"""
    from core.memory.compaction_checkpoint import get_compaction_manager
    mgr = get_compaction_manager()
    cp = _make_cp("cp_continue", "继续目标", ["/tmp/m.py"], 1000.0)
    mgr.checkpoints.append(cp)

    captured = []

    async def fake_smart_request(text):
        captured.append(text)

    cli = _make_cli(chat_handler=SimpleNamespace(handle_smart_request=fake_smart_request))

    with patch("core.memory.rollback_confirm._patches_restore", return_value={"ok": True}), \
         patch("pathlib.Path.exists", return_value=True), \
         patch("cli.handlers.resume_cp_handler.print_success"), \
         patch("cli.handlers.resume_cp_handler.print_info"), \
         patch("cli.handlers.resume_cp_handler.print_error"), \
         patch("cli.handlers.resume_cp_handler.print_warning"):
        await handle_resume(SimpleNamespace(action="cp_continue"), cli)

    assert len(captured) == 1
    assert "已回滚到检查点" in captured[0]
    assert "cp_con" in captured[0]  # 短 ID


@pytest.mark.asyncio
async def test_resume_continue_exception_non_blocking():
    """续跑抛异常 → 警告, 不阻断回滚已完成结果。"""
    from core.memory.compaction_checkpoint import get_compaction_manager
    mgr = get_compaction_manager()
    cp = _make_cp("cp_exc", "异常目标", ["/tmp/e.py"], 1000.0)
    mgr.checkpoints.append(cp)

    async def boom(text):
        raise RuntimeError("续跑通道断开")

    cli = _make_cli(chat_handler=SimpleNamespace(handle_smart_request=boom))
    printed = []

    def _capture(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("core.memory.rollback_confirm._patches_restore", return_value={"ok": True}), \
         patch("pathlib.Path.exists", return_value=True), \
         patch("cli.handlers.resume_cp_handler.print_success", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_info", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_error"), \
         patch("cli.handlers.resume_cp_handler.print_warning", side_effect=_capture):
        await handle_resume(SimpleNamespace(action="cp_exc"), cli)

    output = "\n".join(printed)
    # 回滚成功消息应出现
    assert "已回滚到检查点" in output
    # 自动续跑失败警告应出现
    assert "自动续跑未触发" in output


@pytest.mark.asyncio
async def test_resume_checkpoint_summary_shown():
    """检查点摘要在回滚后显示。"""
    from core.memory.compaction_checkpoint import get_compaction_manager
    mgr = get_compaction_manager()
    cp = _make_cp("cp_summary_test", "这里是详细的检查点摘要内容", ["/tmp/s.py"], 1000.0)
    mgr.checkpoints.append(cp)

    cli = _make_cli()
    printed = []

    def _capture(*args, **kwargs):
        printed.append(" ".join(str(a) for a in args))

    with patch("core.memory.rollback_confirm._patches_restore", return_value={"ok": True}), \
         patch("pathlib.Path.exists", return_value=True), \
         patch("cli.handlers.resume_cp_handler.print_success", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_info", side_effect=_capture), \
         patch("cli.handlers.resume_cp_handler.print_error"), \
         patch("cli.handlers.resume_cp_handler.print_warning"), \
         patch.object(cli.chat_handler, "handle_smart_request", new=MagicMock()):
        await handle_resume(SimpleNamespace(action="cp_summary_test"), cli)

    output = "\n".join(printed)
    assert "检查点摘要" in output
    assert "这里是详细的检查点摘要内容" in output
