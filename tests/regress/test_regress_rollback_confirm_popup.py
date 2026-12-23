"""回归守卫: 「回滚续做」弹窗 + 断点续跑链路 (P1, 2026-12-15)

验证:
  1. maybe_mount_rollback_confirm: 有检查点 → True + 挂 ctx.rollback_confirm; 无 → False
  2. find_checkpoint: 精确 ID / 前缀匹配 / 未找到 → None
  3. rollback_action_selected: 逐文件回滚成功 → ok=True; 检查点不存在 → ok=False
  4. rollback_action_selected: 处理后 delattr(ctx, "rollback_confirm") (消费避免重复)
  5. RollbackConfirmPayload: 字段默认 action="rollback"
  6. list_available_checkpoints: 新→旧排序
  7. _attach_verification_blocked: 有检查点 → clarification_options 追加 action="rollback"
  8. _attach_verification_blocked: 无检查点 → 不追加 rollback 选项
  9. 回滚选项的 action 值透传到 CLI (meta 中的 clarification_options 含 rollback)
  10. react_core 元数据透传 rollback_confirm (asdict 字段完整)
  11. maybe_mount_rollback_confirm 异常不阻断主流程 (捕获并跳过)
  12. 单文件回滚失败不阻断其它文件 (部分成功 + 错误列表)
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.memory.compaction_checkpoint import (
    CompactionCheckpoint,
    CompactionManager,
    FileSnapshot,
    SessionState,
    reset_compaction_manager,
)
from core.memory.rollback_confirm import (
    RollbackConfirmPayload,
    find_checkpoint,
    list_available_checkpoints,
    maybe_mount_rollback_confirm,
    rollback_action_selected,
)


@pytest.fixture(autouse=True)
def _clean_manager():
    reset_compaction_manager()
    yield
    reset_compaction_manager()


def _make_ctx(**kw):
    ctx = SimpleNamespace()
    ctx.rollback_confirm = None
    ctx.clarification_options = None
    ctx.clarification_question = None
    ctx.last_error = ""
    ctx.exit_reason = ""
    ctx._verification_blocked = False
    ctx._verification_blocked_retries = kw.get("vb_retries", 0)
    ctx._is_subagent = kw.get("is_subagent", False)
    for k, v in kw.items():
        setattr(ctx, k, v)
    return ctx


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


# ── 1-6: rollback_confirm 模块单元 ─────────────────────────────────

def _mgr_add(cp: CompactionCheckpoint):
    """把检查点加入全局 compaction manager 单例。"""
    from core.memory.compaction_checkpoint import get_compaction_manager
    get_compaction_manager().checkpoints.append(cp)


def test_mount_rollback_confirm_with_checkpoints():
    """有检查点 → True + ctx.rollback_confirm 被挂载。"""
    _mgr_add(_make_cp("cp_1000", "第一阶段", ["/tmp/a.py"], 1000.0))
    ctx = _make_ctx()
    assert maybe_mount_rollback_confirm(ctx, "验证失败") is True
    rc = ctx.rollback_confirm
    assert rc is not None
    assert rc.checkpoint_id == "cp_1000"
    assert rc.action == "rollback"
    assert "/tmp/a.py" in rc.files_to_rollback


def test_mount_rollback_confirm_no_checkpoints():
    """无检查点 → False, 不挂载。"""
    ctx = _make_ctx()
    assert maybe_mount_rollback_confirm(ctx, "验证失败") is False
    assert not hasattr(ctx, "rollback_confirm") or ctx.rollback_confirm is None


def test_find_checkpoint_exact():
    """精确 ID 匹配。"""
    _mgr_add(_make_cp("cp_abc123", "sum", ["/tmp/a.py"], 1000.0))
    assert find_checkpoint("cp_abc123") is not None


def test_find_checkpoint_prefix():
    """前缀匹配。"""
    _mgr_add(_make_cp("cp_abc123_def", "sum", ["/tmp/a.py"], 1000.0))
    assert find_checkpoint("cp_abc") is not None
    assert find_checkpoint("cp_abc123") is not None


def test_find_checkpoint_not_found():
    """未找到 → None。"""
    assert find_checkpoint("cp_nonexistent") is None


def test_list_available_checkpoints_new_to_old():
    """返回新→旧排序。"""
    _mgr_add(_make_cp("cp_100", "old", [], 100.0))
    _mgr_add(_make_cp("cp_200", "new", [], 200.0))
    result = list_available_checkpoints()
    assert len(result) == 2
    assert result[0].checkpoint_id == "cp_200"
    assert result[1].checkpoint_id == "cp_100"


# ── 7-8: rollback_action_selected ──────────────────────────────────

def test_rollback_action_selected_success():
    """逐文件回滚成功 → ok=True, rolled_back 非空, 消费 ctx.rollback_confirm。"""
    _mgr_add(_make_cp("cp_rollback", "回滚目标", ["/tmp/a.py", "/tmp/b.py"], 1000.0))

    with patch("core.memory.rollback_confirm._patches_restore", return_value={"ok": True}), \
         patch("pathlib.Path.exists", return_value=True):
        ctx = _make_ctx()
        rc = RollbackConfirmPayload(
            checkpoint_id="cp_rollback",
            checkpoint_summary="回滚目标",
            files_to_rollback=["/tmp/a.py", "/tmp/b.py"],
        )
        ctx.rollback_confirm = rc
        result = rollback_action_selected(ctx, checkpoint_id="cp_rollback")

    assert result["ok"] is True
    assert set(result["rolled_back"]) == {"/tmp/a.py", "/tmp/b.py"}
    assert result["checkpoint_id"] == "cp_rollback"
    assert result["error"] is None
    # 已消费: 不再有 rollback_confirm
    assert not hasattr(ctx, "rollback_confirm") or ctx.rollback_confirm is None


def test_rollback_action_selected_checkpoint_not_found():
    """检查点不存在 → ok=False, error 非空。"""
    ctx = _make_ctx()
    result = rollback_action_selected(ctx, checkpoint_id="cp_nope")
    assert result["ok"] is False
    assert result["rolled_back"] == []
    assert "未找到" in result["error"]


def test_rollback_action_selected_partial_failure():
    """单文件失败不阻断其它文件 → ok=False, rolled_back 有部分, error 列出失败。"""
    _mgr_add(_make_cp("cp_partial", "部分失败", ["/tmp/a.py", "/tmp/b.py"], 1000.0))

    def side_effect(patch_file, force=False):
        if "a.py" in patch_file:
            return {"ok": True}
        return {"ok": False, "message": "patch 损坏"}

    with patch("core.memory.rollback_confirm._patches_restore", side_effect=side_effect), \
         patch("pathlib.Path.exists", return_value=True):
        ctx = _make_ctx()
        rc = RollbackConfirmPayload(
            checkpoint_id="cp_partial",
            checkpoint_summary="部分失败",
            files_to_rollback=["/tmp/a.py", "/tmp/b.py"],
        )
        ctx.rollback_confirm = rc
        result = rollback_action_selected(ctx, checkpoint_id="cp_partial")

    assert result["ok"] is False
    assert "/tmp/a.py" in result["rolled_back"]
    assert "/tmp/b.py" not in result["rolled_back"]
    assert "patch 损坏" in result["error"]


def test_rollback_payload_default_action():
    """RollbackConfirmPayload.action 默认 "rollback"。"""
    rc = RollbackConfirmPayload(
        checkpoint_id="cp_x",
        checkpoint_summary="s",
        files_to_rollback=["/tmp/a.py"],
    )
    assert rc.action == "rollback"


# ── 9-12: react_core _attach_verification_blocked 集成 ──────────────

def test_attach_verification_blocked_adds_rollback_option():
    """有检查点 → clarification_options 追加 action="rollback" 项。"""
    from core.multi_agent_v2.agents.react_core import _attach_verification_blocked

    _mgr_add(_make_cp("cp_vb", "验证阻塞点", ["/tmp/deliverable.py"], 1000.0))

    ctx = _make_ctx()
    ctx.task_description = "写一个交付物"
    ctx.final_answer = "未完成的答案"
    ctx.tool_results = []
    ctx._spec_fail_detail = []
    ctx._last_action_summary = None

    # 模拟 _spec_fail_detail 和 _agent_last_action_summary 返回空
    with patch("core.multi_agent_v2.agents.react_core._spec_fail_detail", return_value=[]), \
         patch("core.multi_agent_v2.agents.react_core._agent_last_action_summary", return_value=None), \
         patch("core.multi_agent_v2.agents.react_core._verification_blocked_line", return_value="验证门: 缺项"):
        _attach_verification_blocked(ctx, "verification_failed", "缺少引用")

    opts = ctx.clarification_options or []
    rollback_opts = [o for o in opts if o.get("action") == "rollback"]
    assert len(rollback_opts) == 1
    assert rollback_opts[0]["label"] == "回滚续做"
    assert "cp_vb" in rollback_opts[0]["description"]
    assert "/tmp/deliverable.py" in rollback_opts[0]["description"]


def test_attach_verification_blocked_no_checkpoints_no_rollback():
    """无检查点 → 不追加 rollback 选项, 只保留「继续修复/就此收手」。"""
    from core.multi_agent_v2.agents.react_core import _attach_verification_blocked

    ctx = _make_ctx()
    ctx.task_description = "任务"
    ctx.final_answer = "答案"
    ctx.tool_results = []
    ctx._spec_fail_detail = []
    ctx._last_action_summary = None

    with patch("core.multi_agent_v2.agents.react_core._spec_fail_detail", return_value=[]), \
         patch("core.multi_agent_v2.agents.react_core._agent_last_action_summary", return_value=None), \
         patch("core.multi_agent_v2.agents.react_core._verification_blocked_line", return_value="验证门: 缺项"):
        _attach_verification_blocked(ctx, "verification_failed", "缺少引用")

    opts = ctx.clarification_options or []
    rollback_opts = [o for o in opts if o.get("action") == "rollback"]
    assert len(rollback_opts) == 0
    acts = {o.get("action") for o in opts}
    assert "accepted" in acts and "rejected" in acts


def test_attach_verification_blocked_rollback_option_swallowed_exception():
    """maybe_mount_rollback_confirm 抛异常不阻断主流程。"""
    from core.multi_agent_v2.agents.react_core import _attach_verification_blocked

    ctx = _make_ctx()
    ctx.task_description = "任务"
    ctx.final_answer = "答案"
    ctx.tool_results = []
    ctx._spec_fail_detail = []
    ctx._last_action_summary = None

    with patch("core.multi_agent_v2.agents.react_core._spec_fail_detail", return_value=[]), \
         patch("core.multi_agent_v2.agents.react_core._agent_last_action_summary", return_value=None), \
         patch("core.multi_agent_v2.agents.react_core._verification_blocked_line", return_value="验证门: 缺项"), \
         patch("core.memory.rollback_confirm.maybe_mount_rollback_confirm",
               side_effect=RuntimeError("boom")):
        # 不应抛出
        _attach_verification_blocked(ctx, "verification_failed", "缺少引用")

    opts = ctx.clarification_options or []
    # 只有基础两项, 没有 rollback
    assert len(opts) == 2
    assert all(o.get("action") != "rollback" for o in opts)


def test_rollback_confirm_metadata_fields_complete():
    """RollbackConfirmPayload asdict 字段完整, 可供 react_core 元数据透传。"""
    rc = RollbackConfirmPayload(
        checkpoint_id="cp_meta",
        checkpoint_summary="元数据测试",
        files_to_rollback=["/tmp/x.py", "/tmp/y.py"],
        reason="验证未通过",
    )
    d = {
        "checkpoint_id": rc.checkpoint_id,
        "checkpoint_summary": rc.checkpoint_summary,
        "files_to_rollback": list(rc.files_to_rollback),
        "reason": rc.reason,
        "action": rc.action,
    }
    assert d["checkpoint_id"] == "cp_meta"
    assert d["checkpoint_summary"] == "元数据测试"
    assert d["files_to_rollback"] == ["/tmp/x.py", "/tmp/y.py"]
    assert d["reason"] == "验证未通过"
    assert d["action"] == "rollback"
