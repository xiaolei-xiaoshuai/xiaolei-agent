# tests/regress/test_regress_web_light_round_cap.py
"""网页/应用端「8 轮硬上限」回归守卫（2026-11-24，方案A同源修复）。

现场（截图 11/24 16:26）：命令面板的 /task /Users/Admin/Desktop/LLaMA-Factory 你来分析这个项目
在严格模式跑满 8 轮，页面显示：

    ✅ 任务完成（共 8 轮）
    (达到最大轮次, 未得出最终答复)

两处根因：
1. `web_app/engine.py` DEFAULT_MAX_ROUNDS=8 + `session_adapter._run_light(max_rounds=8)`
   —— 方案A（commit 707e5c7a）只把 react_core 的 15 步上限抬到 50 轮，
   执行记录 `2026-11-18-方案A取消15步硬上限实施.md` 遗留项明确写了
   「API 显式调用方 chat.py(10) / session_adapter.py(10/8) 未在本次范围」，
   轻引擎自身的 8 轮上限从未动过。命令面板凡走引擎的命令都卡在这条路上。
2. `_run_light` 把「(达到最大轮次, 未得出最终答复)」也套成绿色「✅ 任务完成」，
   且最终 done 恒 success=True —— 假完成。

修复口径（与方案A同源）：web/API 四条调用链统一到 50 轮；轮次耗尽 done.success=False，
失败不再假报完成；/limits 按真实双引擎额度显示。
"""

import ast
import asyncio
import inspect
from pathlib import Path
from unittest.mock import patch

import pytest

from api.routes import session_adapter
from web_app import engine as light_engine

ROOT = Path(__file__).resolve().parents[2]


class _Resp:
    """chat_structured_stream 的返回占位（只需 content / tool_calls / is_mock）。"""

    def __init__(self, content="", tool_calls=None):
        self.content = content
        self.tool_calls = tool_calls or []
        self.is_mock = False


class _ScriptedBackend:
    """按轮次回放脚本；最后一节之外一直重复最后一节。"""

    def __init__(self, script):
        self.script = script
        self.n = 0

    async def chat_structured_stream(self, messages, model=None, tools=None, on_text=None):
        content, calls = self.script[min(self.n, len(self.script) - 1)]
        self.n += 1
        if on_text and content:
            on_text(content)
        return _Resp(content, calls)


def _tool_round():
    return ("", [{"id": "tc", "function": {"name": "read_file", "arguments": "{}"}}])


async def _drive_engine(script, max_rounds=0, stop_check=None):
    backend = _ScriptedBackend(script)
    events = []
    with patch.object(light_engine, "_get_backend", return_value=backend), \
         patch.object(light_engine, "needs_approval", return_value=False), \
         patch.object(light_engine, "execute_tool", return_value="ok"):
        async for ev in light_engine.run_agent(
            [{"role": "user", "content": "分析项目"}],
            max_rounds=max_rounds,
            auto_approve=True,
            stop_check=stop_check,
        ):
            events.append(ev)
    return events


def _done(evs):
    return next(e for e in evs if e["type"] == "done")


# ── 1. 上限本身 ──

def test_light_engine_default_cap_is_50():
    assert light_engine.DEFAULT_MAX_ROUNDS == 50
    assert session_adapter.REACT_CORE_MAX_ROUNDS == 50


def _has_300s_wait_for(path: Path) -> bool:
    """AST 判定：是否存在 wait_for(..., timeout=300)（注释里引用字面不算）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fname = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if fname != "wait_for":
            continue
        for kw in node.keywords:
            if kw.arg == "timeout" and isinstance(kw.value, ast.Constant) and kw.value.value == 300:
                return True
    return False


def test_no_outer_300s_wall_clock_on_react_core_paths():
    """用户拍板 2026-11-24：真核路径不限时——两处不得再用 wait_for(timeout=300) 包 run_unified。"""
    for rel in ("api/routes/session_adapter.py", "api/routes/chat.py"):
        assert not _has_300s_wait_for(ROOT / rel), f"{rel} 又出现 300s 墙钟"
    src = inspect.getsource(session_adapter._run_react_core)
    assert "asyncio.wait_for" not in src
    assert "await run_unified(" in src


def test_no_hardcoded_8_or_10_round_caps_in_web_api_paths():
    """四处调用链不许再写死 8/10 轮（8/10 回归 = 本次现场）。"""
    for rel in ("web_app/engine.py", "web_app/agent_bridge.py",
                "api/routes/session_adapter.py", "api/routes/chat.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "max_rounds=8" not in text, f"{rel} 又出现 8 轮硬上限"
        assert "max_rounds=10" not in text, f"{rel} 又出现 10 轮硬上限"
    assert "DEFAULT_MAX_ROUNDS = 50" in (ROOT / "web_app/engine.py").read_text(encoding="utf-8")
    assert "REACT_CORE_MAX_ROUNDS = 50" in (ROOT / "api/routes/session_adapter.py").read_text(encoding="utf-8")
    assert "max_rounds=0" in inspect.getsource(session_adapter._run_light)


# ── 2. 功能：第 9 轮才给最终答复，必须能正常完成（旧 8 轮上限会判「达到最大轮次」）──

def test_task_needing_9_rounds_completes_instead_of_round_limit():
    script = [_tool_round()] * 8 + [("项目分析完成：共 6 章，已落盘", [])]
    done = _done(asyncio.run(_drive_engine(script)))

    assert done["rounds"] == 9
    assert done["success"] is True
    assert "项目分析完成" in done["answer"]
    assert "达到最大轮次" not in done["answer"]


def test_round_exhaustion_is_failure_not_fake_completion():
    """耗尽时 done 必须带 success=False，供 _run_light 如实显示。"""
    done = _done(asyncio.run(_drive_engine([_tool_round()], max_rounds=3)))

    assert done["rounds"] == 3
    assert done["success"] is False
    assert "未得出最终答复" in done["answer"]


def test_manual_stop_is_failure_too():
    events = asyncio.run(_drive_engine([_tool_round()], max_rounds=3,
                                       stop_check=lambda: True))
    done = _done(events)
    assert done["success"] is False
    assert done.get("stopped") is True


# ── 3. _run_light 失败口径：不许把「达到最大轮次」包成 ✅ 任务完成 ──

def _drive_light(done_event):
    sid = "regress-light-cap"
    s = {
        "messages": [{"role": "user", "content": "分析项目"}],
        "model": "",
        "auto_approve": False,
        "status": "running",
        "created": 0.0,
    }
    session_adapter._sessions[sid] = s
    q = asyncio.Queue()

    async def fake_run_agent(history, **kw):
        yield {"type": "round", "n": 9}
        yield done_event

    with patch("web_app.engine.run_agent", new=fake_run_agent), \
         patch.object(session_adapter, "_persist_sessions", lambda: None):
        asyncio.run(session_adapter._run_light(sid, s, "", "分析项目", q))

    events = []
    while not q.empty():
        events.append(q.get_nowait())
    return events, s["messages"][-1]["content"]


def test_round_limit_done_is_not_wrapped_as_task_complete():
    events, text = _drive_light({
        "type": "done", "answer": "(达到最大轮次, 未得出最终答复)",
        "rounds": 9, "success": False,
    })
    assert "✅ 任务完成" not in text
    assert "未得出最终答复" in text
    assert _done(events)["success"] is False


def test_real_answer_still_wrapped_as_task_complete():
    _, text = _drive_light({
        "type": "done", "answer": "项目分析完成", "rounds": 9, "success": True,
    })
    assert "✅ 任务完成（共 9 轮）" in text
    assert "项目分析完成" in text


def test_legacy_done_without_success_key_keeps_old_behavior():
    """旧事件生产者没有 success 键时按原口径兜底，不误伤。"""
    events, text = _drive_light({
        "type": "done", "answer": "项目分析完成", "rounds": 9,
    })
    assert "✅ 任务完成" in text
    assert _done(events)["success"] is True


# ── 3b. 命令面板的引擎命令（截图里就是 /task）必须走新的 50 轮默认 ──

def test_command_panel_task_command_uses_engine_default_rounds():
    sid = "regress-cmd-task"
    s = {"messages": [], "model": "", "auto_approve": False,
         "status": "running", "created": 0.0}
    session_adapter._sessions[sid] = s
    q = asyncio.Queue()
    captured = {}

    async def fake_run_agent(history, **kw):
        captured.update(kw)
        yield {"type": "round", "n": 9}
        yield {"type": "done", "answer": "项目分析完成", "rounds": 9, "success": True}

    with patch("web_app.engine.run_agent", new=fake_run_agent), \
         patch.object(session_adapter, "_persist_sessions", lambda: None):
        asyncio.run(session_adapter._run_command(
            sid, s, "/task /Users/Admin/Desktop/LLaMA-Factory 你来分析这个项目", q))

    # 旧版这里写死 max_rounds=8 → 命令面板所有引擎命令都跑不过 8 轮
    assert captured["max_rounds"] == 0  # 0 = 引擎默认 50 轮
    assert "✅ 任务完成（共 9 轮）" in s["messages"][-1]["content"]
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    assert _done(events)["success"] is True


# ── 4. /limits 命令面板显示真实额度 ──

@pytest.mark.parametrize("auto_approve", [False, True])
def test_cmd_limits_shows_real_50_round_caps(auto_approve):
    out = session_adapter._cmd_limits({"auto_approve": auto_approve, "messages": []})
    assert "50 轮" in out
    assert "10 轮" not in out
    assert "轻引擎" in out and "真核" in out
