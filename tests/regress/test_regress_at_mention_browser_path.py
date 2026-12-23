# tests/regress/test_regress_at_mention_browser_path.py
"""回归守卫：浏览器路径 @-mention 跨代理 + /index-xlb.html 端点。

锁死 commit 852c073e 的浏览器路径 @-mention 跨代理能力：
1. _parse_at_mention 提取 @explore/@build/@analyze/@<session_id>
2. _strip_at_mentions 去除 @-mention 标记，保留正文
3. _handle_at_mention 返回包含 skill="at_mention_subagent" 的结构
4. main.py /index-xlb.html 端点返回 FileResponse

所有测试通过 monkeypatch + tmp_path 隔离，绝不写生产 ~/.xiaolei/。
"""

import asyncio
from pathlib import Path

import pytest

from api.routes import chat
from api.routes.chat import _parse_at_mention, _strip_at_mentions, _handle_at_mention
import main

MEMBERS = [
    {"id": "explore", "name": "explore"},
    {"id": "build", "name": "build"},
    {"id": "analyze", "name": "analyze"},
    {"id": "sess_alpha", "name": "sess_alpha"},
]


# ---------- 1. _parse_at_mention ----------


def test_parse_at_mention_extracts_explore():
    targets, clean = _parse_at_mention("@explore help me", MEMBERS)
    assert targets == ["explore"]
    assert clean == "help me"


def test_parse_at_mention_extracts_build_and_analyze():
    targets, clean = _parse_at_mention("@build 构建一下 @analyze 分析结果", MEMBERS)
    assert targets == ["build", "analyze"]
    assert clean == "构建一下 分析结果"


def test_parse_at_mention_extracts_session_id():
    targets, clean = _parse_at_mention("查看 @sess_alpha 状态", MEMBERS)
    assert targets == ["sess_alpha"]
    assert clean == "查看 状态"


def test_parse_at_mention_no_mention_returns_original():
    targets, clean = _parse_at_mention("普通消息，无 at", MEMBERS)
    assert targets == []
    assert clean == "普通消息，无 at"


# ---------- 2. _strip_at_mentions ----------


def test_strip_at_mentions_keeps_body():
    clean = _strip_at_mentions("你好 @build 请帮忙", ["build"], MEMBERS)
    assert clean == "你好 请帮忙"


def test_strip_at_mentions_multiple():
    clean = _strip_at_mentions("@explore @analyze 完成了", ["explore", "analyze"], MEMBERS)
    assert clean == "完成了"


# ---------- 3. _handle_at_mention ----------


@pytest.fixture
def mocked_spawn(monkeypatch):
    """把 spawn_task 与落盘/读取历史的调用替换为无副作用的假实现（保持测试 hermetic）。"""

    async def fake_spawn_task(description, agent, parent_id, user_id):
        return {
            "success": True,
            "state": "completed",
            "output": "子代理已完成任务",
            "session_id": "sess_abc123def",
        }

    monkeypatch.setattr(chat, "spawn_task", fake_spawn_task)
    monkeypatch.setattr(chat, "save_chat_history", lambda *a, **k: None)

    class _DummyHistory:
        def add_message(self, *a, **k):
            pass

    monkeypatch.setattr(chat, "get_history_manager", lambda: _DummyHistory())
    return fake_spawn_task


async def test_handle_at_mention_returns_subagent_skill(mocked_spawn):
    resp = await _handle_at_mention("@explore help me", ["explore"], "help me", 1, "agent_1")
    assert resp is not None
    assert resp.skill == "at_mention_subagent"
    assert "子代理已完成任务" in resp.reply
    assert "@explore" in resp.reply


async def test_handle_at_mention_build_profile(mocked_spawn):
    resp = await _handle_at_mention("@build 构建", ["build"], "构建", 2, "agent_2")
    assert resp is not None
    assert resp.skill == "at_mention_subagent"


# ---------- 4. /index-xlb.html 端点 ----------


def test_index_xlb_route_registered():
    paths = [getattr(r, "path", None) for r in main.app.routes]
    assert "/index-xlb.html" in paths


def test_index_xlb_endpoint_returns_file_response(monkeypatch, tmp_path):
    html_file = tmp_path / "index-xlb.html"
    html_file.write_text("<html><body>ok</body></html>", encoding="utf-8")
    monkeypatch.setattr(main, "_index_xlb_path", html_file)
    resp = asyncio.run(main.index_xlb_page())
    from fastapi.responses import FileResponse

    assert isinstance(resp, FileResponse)


def test_index_xlb_endpoint_404_when_missing(monkeypatch):
    monkeypatch.setattr(
        main, "_index_xlb_path", Path("/nonexistent/does-not-exist/index-xlb.html")
    )
    resp = asyncio.run(main.index_xlb_page())
    from fastapi.responses import JSONResponse

    assert isinstance(resp, JSONResponse)
    assert resp.status_code == 404
