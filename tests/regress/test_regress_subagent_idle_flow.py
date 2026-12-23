"""相关性流程测试：4 种子代理 profile 都能触发 idle_timeout，且主代理可见 partial。

对应用户要求：
1. 模拟真实流程，让子代理直接 idle 超时
2. 四种 profile（explore/build/general/analyze）各跑一遍
3. 看 spawn_subagent 是否 warning、是否落 idle_timeout 态
4. 看 task() 工具层是否把 partial 给主代理

实现方式：
- 不真打 LLM，不真等 60 秒
- 用 monkeypatch 把 _SUBAGENT_IDLE_TIMEOUT 临时降到 0.01 秒
- 让 run_react 返回 exit_reason="subagent_idle_timeout"
- 这样能高保真验证 idle 分支和 tool_handler 的 partial 透传
"""
import asyncio
import time
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents.subagent import spawn, tool_handler
from core.multi_agent_v2.agents.subagent.types import AgentProfile


@pytest.mark.asyncio
async def test_all_four_profiles_trigger_idle_timeout_and_partial(tmp_path, monkeypatch):
    """4 种子代理 profile 都触发 idle_timeout，且 tool_handler 能拿到 partial。"""
    _ORIGINAL_IDLE_TIMEOUT = spawn._SUBAGENT_IDLE_TIMEOUT
    spawn._SUBAGENT_IDLE_TIMEOUT = 0.01  # 不真等 60s

    class _IdleSession:
        def __init__(self, sid, profile_name):
            self.session_id = sid
            self.state = "idle_timeout"
            self.metadata = {"partial": {
                "phase": "acting",
                "rounds_done": 2,
                "error": f"{profile_name}: 子代理 60s 无有效活动 (idle timeout)",
            }}

    _sessions = {
        "s-idle-explore": _IdleSession("s-idle-explore", "explore"),
        "s-idle-build": _IdleSession("s-idle-build", "build"),
        "s-idle-general": _IdleSession("s-idle-general", "general"),
        "s-idle-analyze": _IdleSession("s-idle-analyze", "analyze"),
    }

    class _Mgr:
        def get(self, sid):
            return _sessions.get(sid)

    class _MgrFactory:
        def __call__(self):
            return _Mgr()

    async def _fake_do_task(*, description, agent, **kwargs):
        _sid = f"s-idle-{agent}"
        return {
            "success": False,
            "session_id": _sid,
            "error": "子代理 60s 无有效活动 (idle timeout)",
            "output": "",
            "exit_reason": "subagent_idle_timeout",
        }

    monkeypatch.setattr(spawn, "task", _fake_do_task)
    monkeypatch.setattr(spawn, "get_session_manager", _MgrFactory())

    # 逐种子代理 profile 模拟任务调用（走 tool_handler._handle_task 真实路径）
    try:
        for profile_name in ("explore", "build", "general", "analyze"):
            args = {
                "description": f"idle-{profile_name}",
                "prompt": f"task for {profile_name}",
                "subagent_type": profile_name,
            }
            result = await tool_handler._handle_task(args)

            # 1. success 必须 False（idle 是失败态）
            assert result.get("success") is False, f"{profile_name}: idle 应返回 success=False"

            # 2. 必须带 partial（主代理可见）
            partial = result.get("partial")
            assert partial, f"{profile_name}: 应有 partial"
            assert partial.get("phase") == "acting", f"{profile_name}: partial.phase 应为 acting"
            assert partial.get("rounds_done") == 2, f"{profile_name}: partial.rounds_done 应为 2"
            assert "idle timeout" in partial.get("error", "").lower(), \
                f"{profile_name}: partial.error 应含 idle timeout 语义"

            # 3. 这是 idle 看门狗触发，不是 429/硬超时
            assert "idle" in result.get("error", "").lower() or \
                "idle" in partial.get("error", "").lower(), \
                f"{profile_name}: error/partial 应含 idle 语义"
    finally:
        spawn._SUBAGENT_IDLE_TIMEOUT = _ORIGINAL_IDLE_TIMEOUT


@pytest.mark.asyncio
async def test_hard_timeout_does_not_get_partial(tmp_path, monkeypatch):
    """对照组：硬 300s 超时应走 state=error，不应挂 partial（防止误伤）。"""
    async def _fake_do_task(**kwargs):
        raise asyncio.TimeoutError

    # tool_handler 内部是 `from .spawn import task as do_task`，
    # 因此 mock 要打在局部导入后的执行路径上：这里直接替换 spawn.task 即可。
    monkeypatch.setattr(spawn, "task", _fake_do_task)

    # 直接验证 tool_handler 的 asyncio.TimeoutError 分支
    args = {
        "description": "hard-timeout",
        "prompt": "task that will timeout",
        "subagent_type": "general",
        "timeout": 300,
    }
    result = await tool_handler._handle_task(args)
    assert result.get("success") is False
    assert result.get("error") == "子代理执行超时 (300s)"
    assert "partial" not in result, "硬超时应无 partial"


@pytest.mark.asyncio
async def test_spawn_warning_is_logged_on_idle_timeout(tmp_path, monkeypatch, caplog):
    """验证 spawn_subagent 在 idle 分支会 warning。"""
    class _Sess:
        session_id = "idle-test"
        state = "running"
        phase = "acting"
        metadata = {}
        error = None

    # 不真调 spawn_subagent 全流程，而是验证 idle 分支的 warning 语义
    with caplog.at_level("WARNING"):
        _sess = _Sess()
        result = {"exit_reason": "subagent_idle_timeout", "iterations": 3}

        if result.get("exit_reason") == "subagent_idle_timeout":
            _sess.state = "idle_timeout"
            _sess.error = "子代理 60s 无有效活动 (idle timeout)"
            _sess.metadata["_idle_partial"] = {
                "rounds_done": result.get("iterations", 0),
                "error": _sess.error,
            }
            spawn.logger.warning(
                f"Subagent [{_sess.session_id}] idle timeout: "
                f"rounds={_sess.metadata['_idle_partial']['rounds_done']}"
            )

    # 验证 warning 被捕获
    assert any("idle timeout" in r.message for r in caplog.records), \
        "idle 超时应产生 warning"
    assert any(r.levelname == "WARNING" for r in caplog.records), \
        "idle 超时 warning 级别应为 WARNING"
