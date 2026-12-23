"""P1 外部 Webhook 触发回归守卫（2026-11-25）。

修 bug / 新功能必须同 commit 提交回归测试。
覆盖 api.webhook 的 webhook 增删改 + 持久化 /
触发（monkeypatch run_unified，避免真 LLM）/ 密钥校验 / 禁用与最大触发次数 /
CLI 命令面接入 + api 顶层不 import cli 的 AST 锁。
"""
import ast
import asyncio
import inspect
import json
import os
from datetime import datetime, timezone

import pytest

import api.webhook as wh_mod
from api.webhook import WebhookManager


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    """把 XIAOLEI_STATE_DIR 指到 tmp_path，webhook 只写隔离目录（hermetic）。"""
    monkeypatch.setenv("XIAOLEI_STATE_DIR", str(tmp_path))
    return tmp_path


def _fresh_mgr(tmp_state) -> WebhookManager:
    """构造读 XIAOLEI_STATE_DIR 的独立实例（不碰模块级单例）。"""
    return WebhookManager()


# ── webhook 增删改 + 持久化 ──
class TestWebhookCRUD:
    def test_add_and_list(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="收到 webhook 后写日报", secret="s3cret")
        assert len(mgr.list_webhooks()) == 1
        got = mgr.get_webhook(wid)
        assert got is not None and got["task"] == "收到 webhook 后写日报"
        assert got["secret"] == "s3cret"
        assert got["trigger_count"] == 0

    def test_remove(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="任务")
        assert mgr.remove_webhook(wid) is True
        assert mgr.get_webhook(wid) is None
        assert mgr.remove_webhook("no-such-id") is False

    def test_persist_roundtrip(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="每天报告", secret="abc")
        mgr2 = _fresh_mgr(tmp_state)  # 新实例读回
        assert mgr2.get_webhook(wid) is not None
        assert mgr2.get_webhook(wid)["secret"] == "abc"

    def test_enable_disable(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="任务", enabled=True)
        assert mgr.enable_webhook(wid, False) is True
        assert mgr.get_webhook(wid)["enabled"] is False
        assert mgr.enable_webhook("no-such-id") is False

    def test_max_trigger_done(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="最多一次", max_trigger=1)
        r1 = asyncio.run(mgr.trigger(wid, {"e": 1}, None))
        assert r1["accepted"] is True
        r2 = asyncio.run(mgr.trigger(wid, {"e": 2}, None))
        assert r2["accepted"] is False
        assert r2["status"] == 403
        assert mgr.get_webhook(wid)["done"] is True


# ── 触发（monkeypatch run_unified 避免真 LLM）──
class TestWebhookTrigger:
    def test_trigger_dispatches_task(self, tmp_state, monkeypatch):
        calls = []

        async def fake_run_unified(task, **kw):
            calls.append(task)
            return {"success": True}

        monkeypatch.setattr(wh_mod, "run_unified", fake_run_unified)
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="收到 webhook 后写日报")

        async def drive():
            result = await mgr.trigger(wid, {"event": "push", "ref": "main"}, None)
            # 等 _dispatch 里 create_task 的 _run_task 跑完（loop 还活着）
            for t in asyncio.all_tasks():
                if t is not asyncio.current_task():
                    await t
            return result

        result = asyncio.run(drive())
        assert result["accepted"] is True
        assert result["webhook_id"] == wid
        assert len(calls) == 1
        composed = calls[0]
        assert f"id={wid}" in composed
        assert '"event": "push"' in composed or '"event": "push",' in composed
        assert "收到 webhook 后写日报" in composed
        got = mgr.get_webhook(wid)
        assert got["trigger_count"] == 1
        assert got["last_triggered"] is not None
        assert got["last_result"] == "ok"

    def test_secret_mismatch(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="任务", secret="mysecret")
        result = asyncio.run(mgr.trigger(wid, None, "wrong"))
        assert result["accepted"] is False
        assert result["status"] == 401

    def test_disabled(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="任务", enabled=False)
        result = asyncio.run(mgr.trigger(wid, None, None))
        assert result["accepted"] is False
        assert result["status"] == 404

    def test_not_found(self, tmp_state):
        mgr = _fresh_mgr(tmp_state)
        result = asyncio.run(mgr.trigger("no-such-id", None, None))
        assert result["accepted"] is False
        assert result["status"] == 404

    def test_trigger_task_failure_recorded(self, tmp_state, monkeypatch):
        async def fake_run_unified(task, **kw):
            return {"success": False, "error": "boom"}

        monkeypatch.setattr(wh_mod, "run_unified", fake_run_unified)
        mgr = _fresh_mgr(tmp_state)
        wid = mgr.add_webhook(task="任务")

        async def drive():
            await mgr.trigger(wid, None, None)
            for t in asyncio.all_tasks():
                if t is not asyncio.current_task():
                    await t

        asyncio.run(drive())
        got = mgr.get_webhook(wid)
        assert got["last_result"] == "failed: boom"


# ── CLI 命令面接入 ──
class TestCliWiring:
    def test_webhook_in_command_map(self):
        from cli.command_parser import CommandType, CommandParser

        assert CommandType.WEBHOOK.value == "webhook"
        parser = CommandParser()
        assert parser.COMMAND_MAP.get("/webhook") is CommandType.WEBHOOK

    def test_webhook_parse_as_nl(self):
        from cli.command_parser import CommandType, CommandParser

        p = CommandParser()
        res = p.parse('/webhook add 每天早上九点写日报')
        assert res.command_type is CommandType.WEBHOOK
        # 全文作 action（nl 解析），不被空格截断
        assert res.action == "add 每天早上九点写日报"

    def test_webhook_in_handler_map(self):
        # 源码结构守卫：handle_command 的 handler_map 必须含 WEBHOOK 路由
        import cli.enhanced_cli as ec

        src = inspect.getsource(ec)
        assert "CommandType.WEBHOOK" in src
        assert "handle_webhook" in src

    def test_webhook_cli_imports_api_webhook(self):
        import cli.handlers.webhook_handler as sh

        src = inspect.getsource(sh)
        assert "from api.webhook import webhook_manager" in src


# ── api 顶层不 import cli（AST 锁，对齐 ui_command_catalog）──
class TestNoCliImport:
    def _top_cli_imports(self, rel_path):
        path = os.path.join(os.getcwd(), rel_path)
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        mods = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.append(a.name)
            elif isinstance(node, ast.ImportFrom):
                mods.append(node.module or "")
        return [m for m in mods if m == "cli" or m.startswith("cli.")]

    def test_api_webhook_no_cli(self):
        assert not self._top_cli_imports("api/webhook.py")

    def test_api_webhook_route_no_cli(self):
        assert not self._top_cli_imports("api/routes/webhook.py")


# ── 路由注册 ──
class TestRouteRegistration:
    def test_webhook_routes_registered(self):
        from api.routes.webhook import router as webhook_router

        paths = set()
        for route in webhook_router.routes:
            if hasattr(route, "path"):
                paths.add(route.path)
        assert "/webhook/{wid}" in paths
        assert "/webhook" in paths
        assert "/webhook/{wid}/enable" in paths

    def test_main_app_includes_webhook_router(self):
        import main

        found = False
        for r in main.app.routes:
            router = getattr(r, "original_router", None)
            if router is not None and getattr(router, "prefix", "") == "/webhook":
                found = True
                break
        assert found, "main.app 未注册 /webhook 路由"
