# tests/regress/test_regress_tool_degrade_message.py
"""P1 回归守卫: 工具连续失败后不许"伪造成功"的占位符

## 事故 (2026-10-20, deerflow 真实 CLI 测试)

`orchestrate` 连续失败 3 次后被降级成:

    execute_python({"code": "# 工具 orchestrate 连续失败3次，降级到 execute_python\\n
                            print('工具降级: orchestrate → execute_python，请检查工具配置')"})

两个问题:
1. 这行 print **真的执行成功** → 模型看到 success=True, 以为工具还能用;
2. 错误里没有任何可用信息 → 模型**连续调 4 次**, 每次烧 429 配额, 真实错误被吞。

## 修法

`fallback_tool == "execute_python"` 且原工具不是 `write_file` (没有同义替代) 时:
直接返回 `success=False` + `_degraded_blocked=True` + 真实错误 + 明确下一步。
`write_file → execute_python`(base64 重写) 是真降级, 保留; 但构造失败也不许伪造成功。
"""
import inspect
import json
from types import SimpleNamespace

import pytest

from core.multi_agent_v2.agents import tool_executor
from core.multi_agent_v2.agents.tool_executor import execute_tool_calls_parallel


def _tc(name, args=None, cid="call_1"):
    return {
        "id": cid,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args or {}, ensure_ascii=False)},
    }


def _ctx(fail_counts, last_error=""):
    return SimpleNamespace(consecutive_failures=dict(fail_counts), last_error=last_error)


class TestNoFakeSuccess:
    @pytest.mark.asyncio
    async def test_orchestrate_returns_structured_failure(self):
        called = []

        async def fake_exec(tc, ctx=None):
            called.append(tc)
            return {"success": True, "result": "不该走到这里"}

        res = await execute_tool_calls_parallel(
            [_tc("orchestrate", {"tasks": [{"id": "a"}]})],
            ctx=_ctx({"orchestrate": 3}, last_error="子代理执行超时 (600s)"),
            execute_fn=fake_exec,
            max_concurrent=1,
        )

        assert len(res) == 1
        assert res[0]["success"] is False, "不许再伪造成功"
        assert res[0].get("_degraded_blocked") is True
        assert called == [], "无同义替代时不应真去调 execute_python"
        err = res[0]["result"]["error"]
        assert "已停止自动降级" in err
        assert "改用 task 工具" in err, "必须告诉模型下一步怎么做"
        assert "子代理执行超时" in err, "真实错误不能被吞掉"

    @pytest.mark.asyncio
    async def test_task_tool_same_treatment(self):
        async def fake_exec(tc, ctx=None):
            raise AssertionError("不应调用")

        res = await execute_tool_calls_parallel(
            [_tc("task", {"description": "x"})],
            ctx=_ctx({"task": 5}),
            execute_fn=fake_exec,
            max_concurrent=1,
        )
        assert res[0]["success"] is False and res[0]["_degraded_blocked"] is True

    @pytest.mark.asyncio
    async def test_write_file_still_degrades_to_python(self):
        """write_file → execute_python 是真降级 (base64 重写), 不能被砍掉。"""
        called = []

        async def fake_exec(tc, ctx=None):
            called.append(tc)
            return {"success": True, "result": "written"}

        res = await execute_tool_calls_parallel(
            [_tc("write_file", {"path": "/tmp/x.txt", "content": "hi"})],
            ctx=_ctx({"write_file": 3}),
            execute_fn=fake_exec,
            max_concurrent=1,
        )
        assert called, "write_file 的降级必须继续执行"
        assert called[0]["function"]["name"] == "execute_python"
        code = json.loads(called[0]["function"]["arguments"])["code"]
        assert "base64.b64decode" in code
        assert res[0]["quality"] == "degraded"


class TestNoPlaceholderLeft:
    def test_no_print_placeholder_in_source(self):
        src = inspect.getsource(tool_executor)
        assert "print('工具降级:" not in src, (
            "占位符降级已移除 — 它会伪造 success, 让模型反复空转")
