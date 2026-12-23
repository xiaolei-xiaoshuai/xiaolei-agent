# tests/regress/test_regress_session_adapter_answer.py
"""session_adapter 必须提取 run_react 返回的 agent 原文答案

根因 (2026-10-23, 小雷版 M0/M1 UI 引入后真后端冒烟): api/routes/session_adapter.py
的 _run_agent 旧实现解析 run_unified 结果时用了三个**不存在的键**
results/rounds/total_subtasks —— 而 run_unified 实际透传 run_react 的返回
{success, answer, iterations, tool_results, exit_reason, phase, diagnostic, error}
(react_core.run_react 的 return dict)。结果页面上用户只看到
「✅ 统一Agent 任务完成！共 0 轮，0 个子任务。」, LLM 真实答案 (result["answer"])
被整体吞掉。

修复: 读 answer/iterations/exit_reason/error, 回复文本 = 状态行 + agent 原文
(markdown 直出, 前端 OMB ChatMarkdown 渲染)。

守卫: 成功/失败两条路径都要把 answer 原文带进 done 事件与 messages。
"""

import asyncio
from unittest.mock import patch

from api.routes import session_adapter

FAKE_RESULT_OK = {
    "success": True,
    "answer": "你好！小雷在这里。",
    "iterations": 3,
    "tool_results": [],
    "exit_reason": "completed_with_answer",
    "phase": "done",
    "diagnostic": "",
    "error": "",
}

FAKE_RESULT_FAIL = {
    "success": False,
    "answer": "已尝试 read_file 但文件不存在",
    "iterations": 5,
    "tool_results": [],
    "exit_reason": "llm_error",
    "phase": "blocked",
    "diagnostic": "LLM 连续失败",
    "error": "401 invalid key",
}


def _drive(result: dict, message: str = "你好", model: str = "default") -> tuple[list, list]:
    """跑一次 _run_agent (mock 掉 run_unified), 返回 (全部事件, 透传实参列表)。

    auto_approve=True = 信任模式 → 走真核 run_unified 路径（本文件全部守卫的对象；
    M1.6b 双引擎分流后 False 会进轻引擎 + 审批门，由 test_regress_session_adapter_approve.py 管）。
    """
    sid = "regress-sid"
    session_adapter._sessions[sid] = {
        "messages": [{"role": "user", "content": message}],
        "model": model,
        "auto_approve": True,
        "status": "running",
        "created": 0.0,
    }
    q = asyncio.Queue()

    calls: list = []

    async def _fake_run_unified(msg, **kw):
        calls.append((msg, kw))
        return result

    def _patch_target():
        # _run_agent 内是函数体 import → patch 源模块属性即可
        from core.multi_agent_v2.agents import unified_agent
        return "core.multi_agent_v2.agents.unified_agent.run_unified"

    with patch(_patch_target(), new=_fake_run_unified):
        asyncio.run(session_adapter._run_agent(sid, message, q))

    events = []
    while not q.empty():
        events.append(q.get_nowait())
    return events, calls


def test_success_path_carries_agent_answer():
    events, _ = _drive(FAKE_RESULT_OK)
    types = [e.get("type") for e in events]
    assert "done" in types and "stream_end" in types
    done = next(e for e in events if e["type"] == "done")
    # 根因断言: agent 原文必须在 done.answer 里 (旧实现这里只有「0 轮 0 子任务」)
    assert "你好！小雷在这里。" in done["answer"]
    assert done["success"] is True
    # 轮次来自 iterations (旧键 rounds 恒 0)
    assert "3 轮" in done["answer"]
    # 服务端 messages 落账同一份文本
    assert session_adapter._sessions["regress-sid"]["messages"][-1]["content"] == done["answer"]
    assert session_adapter._sessions["regress-sid"]["status"] == "idle"


def test_failure_path_carries_error_and_partial_answer():
    events, _ = _drive(FAKE_RESULT_FAIL)
    done = next(e for e in events if e["type"] == "done")
    assert done["success"] is False
    assert "401 invalid key" in done["answer"]
    # 部分答案 (诊断上下文) 也要透给用户, 不能只报错误名
    assert "已尝试 read_file 但文件不存在" in done["answer"]


# 2026-10-25 (#7 定位, d2e355eb 09:03 replay 现场): 验证门驳回这类失败
# run_react 返回 success=False + 无 error/diagnostic（驳回信息在 answer/门警告里,
# 不在 error key）→ 旧版失败分支只剩「未知错误」占位, 用户看不到 exit_reason。
# 修法: 失败分支亮 exit_reason（verification_failed 等）。
FAKE_RESULT_VERIFY_GATE = {
    "success": False,
    "answer": "",
    "iterations": 2,
    "tool_results": [],
    "exit_reason": "verification_failed",
    "phase": "blocked",
    "diagnostic": "",
    "error": "",
}


def test_failure_without_error_key_shows_exit_reason():
    events, _ = _drive(FAKE_RESULT_VERIFY_GATE)
    done = next(e for e in events if e["type"] == "done")
    assert done["success"] is False
    assert "verification_failed" in done["answer"]
    assert "未知错误" not in done["answer"]


def test_failure_fallback_placeholder_only_when_nothing_known():
    # 连 exit_reason 都没有（进程被杀/异常路径）→ 仍保留「未知错误」兜底, 不崩不空
    events, _ = _drive({k: v for k, v in FAKE_RESULT_VERIFY_GATE.items() if k != "exit_reason"})
    done = next(e for e in events if e["type"] == "done")
    assert "未知错误" in done["answer"]


# ── M1.4: 会话级设置必须真正影响 agent 执行（不 commit 期间的优化项）──
# 根因 (2026-10-23, M1.3 收尾实测): _run_agent 调 run_unified 时既不传
# session.model (patch 落库只改 dict, 执行仍走 provider 默认), 也不传
# session_id (修复(B) 跨回合记忆) → 会话多轮之间 agent 失忆, 「然后呢」
# 追问拿不到上文。同仓 web_app/agent_bridge.py 早已按 session_id 双参调用,
# 本守卫对齐该口径 (user_id=session_id=sid)。
# (2026-10-24 迁移注) user_id 不再 = sid: 按会话散 history/{sid}/ 子目录导致
# CLI（default_user）查不到 UI 对话。现归口 _ui_user_id()（AGENT_USER_ID env /
# default_user, 同 CLI 口径）, 会话维度身份由 session_id 承载；新口径另锁于
# tests/regress/test_regress_ui_session_persistence.py。

def test_model_default_placeholder_normalized_to_empty():
    _, calls = _drive(FAKE_RESULT_OK, model="default")
    assert len(calls) == 1
    kw = calls[0][1]
    assert kw["model"] == ""  # "default" 是 UI 占位, 空串 = provider 默认路由


def test_explicit_model_passthrough():
    _, calls = _drive(FAKE_RESULT_OK, model="agnes-3.0-flash")
    kw = calls[0][1]
    assert kw["model"] == "agnes-3.0-flash"


def test_session_id_cross_turn_memory_passthrough():
    _, calls = _drive(FAKE_RESULT_OK, model="")
    kw = calls[0][1]
    # 修复(B): 同会话复用 session id → 多轮不失忆; 对齐 agent_bridge
    assert kw["session_id"] == "regress-sid"
    import os
    # (2026-10-24 迁移) 旧口径 kw["user_id"]=="regress-sid" 随 user_id 归口 CLI 口径作废, 见头部迁移注
    assert kw["user_id"] == os.environ.get("AGENT_USER_ID", "default_user")


# ── M1.5: stop 端点必须真取消在飞 task（旧实现只改 status，任务变幽灵）──

def test_stop_cancels_running_task_and_records():
    sid = "regress-stop"
    session_adapter._sessions[sid] = {
        "messages": [],
        "model": "",
        "auto_approve": True,  # 信任模式 → 真核路径（stop 语义引擎无关，用 _hang mock 真核）
        "status": "running",
        "created": 0.0,
    }
    q = asyncio.Queue()
    session_adapter._queues[sid] = q

    async def _hang(msg, **kw):
        await asyncio.Event().wait()  # 永远挂着，模拟在飞 agent
        return FAKE_RESULT_OK

    async def _scenario() -> str:
        task = asyncio.create_task(session_adapter._run_agent(sid, "做点事", q))
        session_adapter._tasks[sid] = task  # 与 chat route 同口径：stop 靠 _tasks 找到 task 才能取消
        await asyncio.sleep(0.02)  # 让 task 走到 run_unified 挂起点
        session_adapter.stop(sid)  # 真取消: task.cancel() + status=idle
        try:
            await task
            return "finished"
        except asyncio.CancelledError:
            return "cancelled"

    with patch("core.multi_agent_v2.agents.unified_agent.run_unified", new=_hang):
        verdict = asyncio.run(_scenario())

    assert verdict == "cancelled"
    assert session_adapter._sessions[sid]["status"] == "idle"
    # 取消要落账: 用户能看到「已停止」而不是悬空
    msgs = [m["content"] for m in session_adapter._sessions[sid]["messages"]]
    assert any("停止" in m for m in msgs)
    # 队列终态: error(cancelled) + stream_end 都在, SSE 消费端能收尾
    types = []
    while not q.empty():
        types.append(q.get_nowait().get("type"))
    assert "stream_end" in types
    assert "error" in types


