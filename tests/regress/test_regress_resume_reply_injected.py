"""2026-11-29 D 组第 5 坑回归守卫：重驱输入正文必须随任务下发内层（现场 cf934e6e）。

根因：`cli/handlers/loop_handler.try_resume_pending_loop` 旧来把用户输入
**只用来识别重驱哪个循环**（短语词表 / 任务换词相似度），正文本身被丢弃。
内层每次重驱都只看得见账本里存的任务 desc（含过程约束附注），看不见用户
刚说的那句确认 → 在同一个交接点反复重问（现场 cf934e6e 轮 4/5/6 连驱三
次，内层三次都以「需要您的确认」收尾，循环永远停在 waiting_for_user，
任务 0/1，而用户侧其实早把 API Key 拿到手了）。

修法（本文件守护）：
  ① `LoopManager.latest_user_reply` 字段（最近一次重驱的用户回复正文）；
  ② `run_iteration` 拼任务 prompt 时附注「【用户最新回复】…直接按回复的
     结论行动，不要重复追问」块（无回复时行为与旧版完全一致）；
  ③ 账本 meta.latest_user_reply 持久化 + restore_from_state 还原（新账本
     恒带键，写 "" 即清；旧账本缺键保持当前值，防御性）；
  ④ `try_resume_pending_loop` 两条通道（继续短语 / 换词折叠）共用收尾：
     驱动前 `lm.latest_user_reply = text.strip()` + persist。

红线：
  - 无回复时 run_react_fn 收到的 desc 必须与任务 desc 完全一致（不注水）；
  - 正文截断上限 4000 字（防超长粘贴撑爆 prompt）；
  - 同步 / 异步两条 run_react_fn 路径都要拿到回复块。
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from core.memory import conversation_ledger as cl
from core.memory import loop_continuation as lc
from core.multi_agent_v2.agents.loop_manager import LoopManager
import cli.handlers.loop_handler as lh

import pytest


@pytest.fixture()
def ledger_env(tmp_path, monkeypatch):
    """把账本根指到 tmp_path，绝不碰 ~/.xiaolei/。"""
    root = tmp_path / "history"
    monkeypatch.setattr(cl, "HISTORY_ROOT", root)
    return root


def _lm_with_task(task_desc: str, reply: str = "") -> LoopManager:
    lm = LoopManager("u", "s")
    lm.start_loop([task_desc], [])
    lm.latest_user_reply = reply
    return lm


class TestRunIterationInjectsReply:
    def test_sync_fn_gets_reply_block(self):
        lm = _lm_with_task("打开魔塔社区注册免费的APIKey", reply="用户已确认：任务完成")
        captured = []

        def fake(task_desc):
            captured.append(task_desc)
            return {"success": True}

        asyncio.run(lm.run_iteration(fake))
        assert len(captured) == 1
        assert "【用户最新回复】用户已确认：任务完成" in captured[0]
        assert "不要重复追问" in captured[0]
        # 原任务 desc 仍在最前（回复是附注不是替换）
        assert captured[0].startswith("打开魔塔社区注册免费的APIKey")

    def test_async_fn_gets_reply_block(self):
        lm = _lm_with_task("任务X", reply="继续，用默认令牌")
        captured = []

        async def fake(task_desc):
            captured.append(task_desc)
            return {"success": True}

        asyncio.run(lm.run_iteration(fake))
        assert "【用户最新回复】继续，用默认令牌" in captured[0]

    def test_no_reply_desc_unchanged(self):
        # 红线：无回复时不注水 —— 收到的 desc 与任务 desc 完全一致
        lm = _lm_with_task("任务X", reply="")
        captured = []

        def fake(task_desc):
            captured.append(task_desc)
            return {"success": True}

        asyncio.run(lm.run_iteration(fake))
        assert captured == ["任务X"]

    def test_reply_capped_at_4000_chars(self):
        big = "证" * 6000
        lm = _lm_with_task("任务X", reply=big)
        captured = []

        def fake(task_desc):
            captured.append(task_desc)
            return {"success": True}

        asyncio.run(lm.run_iteration(fake))
        assert "证" * 4000 in captured[0]
        assert "证" * 4001 not in captured[0]

    def test_reply_injected_on_every_pending_task(self):
        lm = _lm_with_task("任务A", reply="确认过了")
        lm.tasks.append({"desc": "任务B", "done": False})
        captured = []

        def fake(task_desc):
            captured.append(task_desc)
            return {"success": True}

        asyncio.run(lm.run_iteration(fake))
        assert all("【用户最新回复】确认过了" in d for d in captured)
        assert len(captured) == 2


class TestPersistRestoreRoundTrip:
    def test_reply_persisted_and_restored(self, ledger_env):
        lm = _lm_with_task("任务X", reply="注册完了，继续")
        lm.persist()
        state = lc.load_loop_state(lm.loop_id, "u")
        assert state is not None
        assert state.get("latest_user_reply") == "注册完了，继续"
        lm2 = LoopManager("u", "s2")
        lm2.restore_from_state(state)
        assert lm2.latest_user_reply == "注册完了，继续"

    def test_new_ledger_empty_reply_clears_on_restore(self, ledger_env):
        lm = _lm_with_task("任务X", reply="旧回复")
        lm.persist()
        lm.latest_user_reply = ""
        lm.persist()
        state = lc.load_loop_state(lm.loop_id, "u")
        lm2 = LoopManager("u", "s2")
        lm2.latest_user_reply = "不该被保留"
        lm2.restore_from_state(state)
        assert lm2.latest_user_reply == ""

    def test_old_ledger_without_key_keeps_current_value(self):
        # 防御旧账本：键缺失 → 保持当前值（restore 前设好的不被抹掉）
        state = {
            "loop_id": "L-OLD",
            "iteration": 1,
            "tasks": [{"desc": "t", "done": False}],
            "conditions": [],
            "exit_reason": "",
            "done": False,
            "max_iterations": 10,
            "_stuck": {},
        }
        lm = LoopManager("u", "s")
        lm.latest_user_reply = "手上已有的"
        lm.restore_from_state(state)
        assert lm.latest_user_reply == "手上已有的"


def _save_pending_wait(loop_id, task_desc="使用ego浏览器来帮我打开魔塔社区注册免费的APIKey"):
    state = {
        "iteration": 6,
        "tasks": [{"desc": task_desc, "done": False}],
        "conditions": [],
        "exit_reason": "waiting_for_user",
        "done": False,
        "max_iterations": 10,
        "_stuck": {},
    }
    lc.save_loop_state(loop_id, "u", "s", state)
    return state


def _cli():
    return SimpleNamespace(user_id="u", session_id="s", loop_manager=None)


def _patch_driver(monkeypatch, calls):
    async def fake_run(cli, lm, run_react_fn, *, single_iteration=False):
        calls.append((lm, lm.latest_user_reply))
        lm.done = True
        lm.exit_reason = "all_done"
    monkeypatch.setattr(lh, "_run_loop_iterations", fake_run)
    monkeypatch.setattr(lh, "_build_run_react_fn", lambda cli: lambda d: {})


class TestDChannelSetsReply:
    def test_rephrase_channel_carries_full_text(self, ledger_env, monkeypatch):
        full = ("使用ego浏览器来帮我打开魔塔社区注册免费的APIKey。"
                "用户最终确认：任务已完成，直接标记完成")
        _save_pending_wait("L-PEND")
        calls = []
        _patch_driver(monkeypatch, calls)
        hit = asyncio.run(lh.try_resume_pending_loop(full, _cli()))
        assert hit is True
        lm, reply = calls[0]
        assert lm.loop_id == "L-PEND"
        assert reply == full  # 正文原样（strip 后）注入，不再是丢弃

    def test_phrase_channel_carries_phrase(self, ledger_env, monkeypatch):
        _save_pending_wait("L-PEND")
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop("继续", _cli())) is True
        assert calls[0][1] == "继续"

    def test_reply_persisted_before_drive(self, ledger_env, monkeypatch):
        # 驱动前就 persist —— 账本条目已带正文（跨会话 -c 续接同口径可见）
        _save_pending_wait("L-PEND")
        calls = []
        _patch_driver(monkeypatch, calls)
        assert asyncio.run(lh.try_resume_pending_loop("注册完了继续", _cli())) is True
        lm = calls[0][0]
        state = lc.load_loop_state(lm.loop_id, "u")
        assert state.get("latest_user_reply") == "注册完了继续"

    def test_source_wiring_guard(self):
        # 防「接线上忘了正文」回归：收尾段必须显式赋值 + persist
        # （try_resume_pending_loop 是文件里最后一个 async def，切片到文末）
        src = Path(lh.__file__).read_text()
        fn_src = src[src.index("async def try_resume_pending_loop"):]
        assert "lm.latest_user_reply = text.strip()" in fn_src
        assert "lm.persist()" in fn_src


def test_run_iteration_consumes_reply_even_on_failed_task(ledger_env):
    """回复块与 success/failure 无关：任务失败（下轮重试）时同样可见回复。"""
    lm = _lm_with_task("任务X", reply="换用默认令牌即可")
    captured = []

    def fake(task_desc):
        captured.append(task_desc)
        return {"success": False, "answer": "需要您的确认：选 A 还是 B？"}

    out = asyncio.run(lm.run_iteration(fake))
    assert "【用户最新回复】换用默认令牌即可" in captured[0]
    assert lm.tasks[0]["waiting"] is True          # 等待交接照常打标
    assert lm.tasks[0]["done"] is False            # 等待不算完成
    assert out["waiting"] is True
