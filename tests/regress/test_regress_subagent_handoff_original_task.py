"""失败子代理接盘卡必须保住"原任务"锚点 (对标 Hermes H10 — 保用户原话)。

根因: _mechanical_last_words (spawn.py:155) 只拼 读/写/终态/指路,
      不含主代理派给子代理的原始任务描述 → 零 LLM 场景下主代理接盘时
      不知道"子代理本来要干啥", 只能靠 did_read/did_write 猜。
      对标 Hermes 锚点抽取 (H10): 挂了还能把"用户到底要啥"原样捞回来。

修复:
  1. _build_handoff(result, task_text="") 新增 task_text 参数 →
     返回 dict 加 "original_task": task_text[:300] (空则省略, 零回归)
  2. task() 调用 _build_handoff(result, task_text=description) 透传
  3. orchestrate_subagents 调用 _build_handoff(result, task_text=task.description or prompt[:100])
  4. _render_handoff_card 渲染 <original_task> 节点 (有才出, 空则不出)
  5. _mechanical_last_words 加 "原任务 [xxx]" 前缀 (锚点保到遗言里)

验收: 子代理失败 (did_read/did_write 全空) → 卡片 <subagent_handoff> 里
      有 <original_task> 节点, 且 last_words 机械兜底也带原任务锚点。
      零 LLM (LLM 通道被桩掉 → 回退机械兜底)。

不改生产代码语义: 仅新增卡片节点, 成功且无读写时仍不出卡 (零回归)。
"""
import asyncio
import contextlib

import pytest

import core.multi_agent_v2.agents.react_core as react_mod
import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
from core.multi_agent_v2.agents.subagent.types import AgentProfile


class _FakeSession:
    def __init__(self, sid):
        self.session_id = sid
        self.state = "pending"
        self.phase = "exploring"
        self.result = ""
        self.error = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.metadata = {}


class _FakeSessionManager:
    artifacts_dir = ""

    def __init__(self):
        self._n = 0

    def create(self, **kwargs):
        self._n += 1
        return _FakeSession(f"fake_{self._n}")

    def get(self, sid):
        return None

    def _save_session(self, session):
        pass


async def _fake_run_react(**_kw):
    return {"success": False, "answer": "", "error": "stub",
            "iterations": 1, "phase": "blocked", "tool_results": []}

@pytest.fixture()
def hermetic(monkeypatch):
    """全 mock: 不碰真 SQLite / 不烧 LLM / 不写 ~/.xiaolei/。"""

    class _Harness:
        def __init__(self):
            self._pending = []

        def setattr(self, mod, name, val):
            old = getattr(mod, name)
            setattr(mod, name, val)
            self._pending.append((mod, name, old))

        def teardown(self):
            for mod, name, old in reversed(self._pending):
                setattr(mod, name, old)

    h = _Harness()
    monkeypatch.setattr(spawn_mod, "get_session_manager", lambda: _FakeSessionManager())
    monkeypatch.setattr(react_mod, "run_react", _fake_run_react)
    yield h
    h.teardown()


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def test_failure_card_has_original_task_anchor(hermetic):
    """失败子代理 (无读无写) → 卡片 <subagent_handoff> 带 <original_task> + last_words 机械兜底带原任务。"""

    async def fake_spawn_subagent(**kw):
        return {"success": False, "output": "", "session_id": "s_anchor",
                "error": "boom", "elapsed": 5.0, "artifacts_dir": "",
                "state": "error",
                "partial": {"rounds_done": 1, "phase": "exploring",
                            "error": "boom", "did_read": [], "did_write": []}}

    hermetic.setattr(spawn_mod, "spawn_subagent", fake_spawn_subagent)

    # LLM 通道桩掉 → 强制回退机械兜底 (确定性, 不烧 LLM)
    async def _no_llm(_h, **_kw):
        return None
    hermetic.setattr(spawn_mod, "_llm_last_words", _no_llm)

    out = _run(spawn_mod.task("帮我修好 auth 模块的登录 bug", agent="general"))

    assert out["success"] is False
    xml = out["output"]
    # 核心断言: <original_task> 节点在场且内容正确
    assert "<original_task>帮我修好 auth 模块的登录 bug</original_task>" in xml, \
        f"卡片缺原任务锚点: {xml}"
    # last_words 机械兜底也带原任务 (锚点保到遗言里)
    assert "原任务 [帮我修好 auth 模块的登录 bug]" in xml, \
        f"机械兜底遗言缺原任务锚点: {xml}"
    # 既有契约不破: 读/写/终态/指路句仍在
    assert '<did_read/>(无读记录)' in xml
    assert 'state="error"' in xml
    assert 'read_agent_history(session_id="s_anchor")' in xml


def test_success_no_rw_no_read_write_card_still_none(hermetic):
    """成功且无读无写 → 仍不出卡 (零回归 — 不因新增 original_task 改变出块规则)。"""

    async def fake_spawn_subagent(**kw):
        return {"success": True, "output": "done", "session_id": "s_ok",
                "error": None, "elapsed": 1.0, "artifacts_dir": "",
                "state": "completed", "partial": None}

    hermetic.setattr(spawn_mod, "spawn_subagent", fake_spawn_subagent)
    out = _run(spawn_mod.task("探针任务", agent="general"))

    assert out["success"] is True
    assert "<subagent_handoff" not in out["output"], "成功无读写不应出卡"
    assert "<original_task" not in out["output"], "成功无读写不应有原任务锚点节点"


def test_original_task_truncates_to_300_chars(hermetic):
    """原任务锚点截 300 字 (防撑爆卡片)。"""

    long_desc = "任务" * 200  # 400 字

    async def fake_spawn_subagent(**kw):
        return {"success": False, "output": "", "session_id": "s_long",
                "error": "boom", "elapsed": 1.0, "artifacts_dir": "",
                "state": "error",
                "partial": {"rounds_done": 0, "phase": "exploring",
                            "error": "boom", "did_read": [], "did_write": []}}

    hermetic.setattr(spawn_mod, "spawn_subagent", fake_spawn_subagent)
    async def _no_llm(_h, **_kw):
        return None
    hermetic.setattr(spawn_mod, "_llm_last_words", _no_llm)

    out = _run(spawn_mod.task(long_desc, agent="general"))
    xml = out["output"]
    # <original_task> 节点内容应是前 300 字 (截断), 不是全部 400 字
    expected_300 = long_desc[:300]
    assert f"<original_task>{expected_300}</original_task>" in xml, \
        f"原任务锚点未截 300 字: {xml}"
    assert "任务" * 200 not in xml, "不应有完整 400 字未截断"


def test_mechanical_last_words_includes_original_task():
    """_mechanical_last_words 直接调用: handoff 带 original_task → 遗言含原任务锚点。"""
    handoff = {
        "state": "error",
        "session_id": "s_direct",
        "did_read": ["a.py"],
        "did_write": ["b.py"],
        "original_task": "修复支付回调",
    }
    text = spawn_mod._mechanical_last_words(handoff)
    assert "原任务 [修复支付回调]" in text, f"机械遗言缺原任务锚点: {text}"
    assert "a.py" in text and "b.py" in text, "既有读/写锚点不得丢"


def test_mechanical_last_words_no_original_task_when_absent():
    """handoff 无 original_task 键 → 遗言不带原任务锚点 (零回归)。"""
    handoff = {
        "state": "error",
        "session_id": "s_no_orig",
        "did_read": [],
        "did_write": [],
    }
    text = spawn_mod._mechanical_last_words(handoff)
    assert "原任务" not in text, f"无 original_task 时不应出现原任务锚点: {text}"
    assert "已读 [无]" in text and "已写 [无]" in text, "既有空读/写形态不变"
