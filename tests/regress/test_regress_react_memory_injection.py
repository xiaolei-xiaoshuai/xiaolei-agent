# tests/regress/test_regress_react_memory_injection.py
"""C4 / JSONL 单一真相源 — ReAct 记忆注入行为回归守卫

`_maybe_restore_memory_block(ctx)` 是切回旧会话时的记忆注入接缝（每 run 只一次）。
本守卫验证门控行为（零 LLM、纯数据层，monkeypatch 账本根到 tmp）：

  ① 续接会话（账本有该 sid 事件、任务无 <任务接续>/<恢复会话> 壳）→ 返回非空块；
  ② 全新会话（账本空）→ 返回 ""（不误伤）；
  ③ 任务已带 <任务接续> 壳（-c 权威续接）→ 返回 ""（不二次叠加）；
  ④ 子代理 / react_depth>0 / 无 sid / 已消费过 → 都返回 ""。
"""
import types

import pytest

from core.memory import conversation_ledger as cl
import core.multi_agent_v2.agents.react_core as rc


def _ctx(**kw) -> types.SimpleNamespace:
    base = dict(
        react_depth=0,
        task_description="",
        user_id="default_user",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", r)
    # 账本按进程级 _recent_writes 去重，每用例独立 tmp 文件，需清进程级
    # 状态避免前用例相同 (sid, role, 内容) 的键导致本用例的 append_entry
    # 被误判重复而不落盘（否则 restore_session 拿不到条目，注入块为空）。
    cl._recent_writes.clear()
    yield r
    cl._recent_writes.clear()


def test_continued_session_gets_restore_block(root):
    cl.append_entry("default_user", "s1", "user", "上个任务写了 foo.py", full=True)
    cl.append_entry("default_user", "s1", "assistant", "已交付 foo.py", full=True)
    block = rc._maybe_restore_memory_block(_ctx(_session_id="s1"))
    assert block, "续接会话必须注入记忆块"
    assert "恢复会话" in block
    assert "s1" in block


def test_fresh_session_not_injected(root):
    # 账本对 snew 无条目 → restore_session 空 → 不注
    cl.append_entry("default_user", "s1", "user", "别的会话", full=True)
    assert rc._maybe_restore_memory_block(_ctx(_session_id="snew")) == ""


def test_existing_continuation_shell_not_double_injected(root):
    cl.append_entry("default_user", "s1", "user", "任务", full=True)
    # -c 已经把 <任务接续> 挂进任务壳 → 不再叠 restore 块
    c = _ctx(_session_id="s1", task_description="<任务接续> … </任务接续>")
    assert rc._maybe_restore_memory_block(c) == ""


def test_subagent_not_injected(root):
    cl.append_entry("default_user", "s1", "user", "任务", full=True)
    assert rc._maybe_restore_memory_block(_ctx(_session_id="s1", _is_subagent=True)) == ""


def test_later_round_not_injected(root):
    cl.append_entry("default_user", "s1", "user", "任务", full=True)
    assert rc._maybe_restore_memory_block(_ctx(_session_id="s1", react_depth=3)) == ""


def test_no_sid_not_injected(root):
    cl.append_entry("default_user", "s1", "user", "任务", full=True)
    assert rc._maybe_restore_memory_block(_ctx()) == ""  # 无 _session_id


def test_consumed_once_per_run(root):
    cl.append_entry("default_user", "s1", "user", "任务", full=True)
    c = _ctx(_session_id="s1")
    assert rc._maybe_restore_memory_block(c) != "", "首次必须注入"
    assert c._restore_memory_injected is True, "消费标志必须置位"
    # 同 run 内再调（重入 / 后续轮）→ 不再读盘，返回空
    assert rc._maybe_restore_memory_block(c) == ""
