"""回归守卫: 等人类点权限弹窗的时间, 不得计入工具执行超时预算。

2026-10-24 真机 (agent-benchmark-pipeline-repair, session ddded356):
  · 子代理连着弹权限框; 用户离开 46 分钟没点。
  · 权限弹窗是**阻塞式** UI (`cli/popups.select_option` 里同步调
    `curses_radiolist` / `console.input`), 事件循环在等按键期间完全停摆 ——
    asyncio 定时器一个都发不出来。
  · 用户终于点了"允许", 循环恢复的**第一瞬间**, 早已过期的 60s 定时器补刀:
        ✗ execute_shell · 工具 execute_shell 执行超时(60s) · 2752.3s
    → 命令**一次都没跑**, 用户的授权被丢掉, 墙钟却是 2752s。

语义修正: 工具超时只量"机器时间"。人类授权是外部等待, 弹窗关掉后预算重新起算。

守卫点:
  1. 阻塞式权限弹窗 (同步 sleep 模拟) 超过工具超时 → 命令仍要真正执行;
  2. 权限闸必须把人类等待时长记账 (`human_wait_total()` 单调增长);
  3. 真的跑太慢的工具仍然超时 (别把超时改成摆设);
  4. 拒绝路径不受影响 (仍零副作用)。
"""
import asyncio
import time

import pytest

from core.multi_agent_v2.agents.tool_executor import (
    TOOL_TIMEOUTS,
    _execute_tool_call_impl,
    await_excluding_human_wait,
)
from core.multi_agent_v2.tools import permission_gate
from core.multi_agent_v2.tools.permission_gate import (
    check_tool_permission,
    denial_result,
    human_wait_total,
)
from core.services.clarification_service import get_clarification_service


def _install(cb):
    get_clarification_service().set_permission_ask_callback(cb, requires_tty=False)


def _tc(command: str, *, timeout: int = 60, tool: str = "execute_shell"):
    import json
    return {"function": {"name": tool,
                         "arguments": json.dumps({"command": command, "timeout": timeout})}}


class _Ctx:
    """_execute_tool_call_impl 需要的最小 ctx 形状。"""
    user_id = "t"
    _session_id = "regress-perm-wait"
    session_id = "regress-perm-wait"
    _perm_batch_in_flight = False
    _perm_batch_denied = False


class _Chain:
    """最小中间件链: 只跑权限闸 + 一段模拟工具耗时。"""

    def __init__(self, wrap):
        self._wrap = wrap

    async def on_wrap_tool_call(self, ctx, tool_args):
        return await self._wrap(ctx, tool_args)


class TestHumanWaitNotInBudget:
    @pytest.mark.asyncio
    async def test_blocking_prompt_beyond_timeout_still_runs_tool(self, monkeypatch):
        """阻塞式弹窗 0.4s + 工具超时 0.15s → 命令必须照常执行, 不得判超时。

        修复前: 弹窗返回后过期定时器立刻补刀 → quality=timeout, 命令没跑。
        """
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        monkeypatch.setitem(TOOL_TIMEOUTS, "execute_shell", 0.15)
        ran = []

        async def blocking_allow(_q):
            # 同步 sleep = 真实 curses 弹窗把事件循环堵住 (定时器无法触发)
            time.sleep(0.4)
            return "allow"

        _install(blocking_allow)

        async def fake_chain(_ctx, tool_args):
            gate = await check_tool_permission(
                "execute_shell", tool_args["arguments"], _ctx)
            if not gate.allowed:
                return denial_result("execute_shell", tool_args["arguments"], gate)
            await asyncio.sleep(0.05)          # 模拟真正的工具执行
            ran.append(tool_args["arguments"]["command"])
            return {"success": True, "result": {"stdout": "ok"}}

        t0 = time.monotonic()
        out = await _execute_tool_call_impl(_tc("rm -rf /tmp/regress-x"), _Chain(fake_chain), _Ctx())
        elapsed = time.monotonic() - t0

        assert out.get("quality") != "timeout", (
            f"人类等待时间被算进了工具预算, 命令被误杀: {out}"
        )
        assert out["success"] is True, out
        assert ran == ["rm -rf /tmp/regress-x"], "授权后命令必须真的执行"
        assert elapsed >= 0.4, "前提没成立: 弹窗并未阻塞到超过预算"

    @pytest.mark.asyncio
    async def test_gate_records_human_wait(self, monkeypatch):
        """权限闸必须把"等人类"的时长记进 human_wait_total (供预算剔除)。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)

        async def slow_allow(_q):
            time.sleep(0.2)
            return "allow"

        _install(slow_allow)
        before = human_wait_total()
        out = await check_tool_permission(
            "execute_shell", {"command": "python3 -c pass"}, ctx=None)
        assert out.allowed is True
        assert human_wait_total() - before >= 0.2, (
            "闸没有记账人类等待时长 → 上层无法把这段从超时预算里剔除"
        )

    @pytest.mark.asyncio
    async def test_genuinely_slow_tool_still_times_out(self, monkeypatch):
        """没有权限等待时, 超时仍然必须生效 (不能把超时改成摆设)。

        2026-11-15 迁移（语义换防, 测试未删）: `execute_shell` / `execute_python`
        现在**自己**按预算到点并把已产出输出带回去（外层 guard 晚 15s 只是兜底,
        否则外层先到点, 那份部分输出永远拿不到）。所以"真慢工具必超时"这条契约
        改用不自己握超时的 `read_file` 证明; handler 侧的执行超时另由
        `test_regress_command_timeout_is_upper_bound.py` 端到端锁死。
        """
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        monkeypatch.setitem(TOOL_TIMEOUTS, "read_file", 0.1)

        async def fake_chain(_ctx, _tool_args):
            await asyncio.sleep(2.0)
            return {"success": True, "result": {"stdout": "never"}}

        t0 = time.monotonic()
        out = await _execute_tool_call_impl(
            _tc("echo hi", timeout=0.1, tool="read_file"), _Chain(fake_chain), _Ctx())
        assert out.get("quality") == "timeout", out
        assert out["success"] is False
        assert time.monotonic() - t0 < 1.5, "超时没有及时生效"

    @pytest.mark.asyncio
    async def test_deny_still_zero_side_effect(self, monkeypatch):
        """拒绝路径不变: 不执行、不重试、结构化拒绝标记在场。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        monkeypatch.setitem(TOOL_TIMEOUTS, "execute_shell", 5)
        ran = []

        async def blocking_deny(_q):
            time.sleep(0.15)
            return "deny"

        _install(blocking_deny)

        async def fake_chain(_ctx, tool_args):
            gate = await check_tool_permission(
                "execute_shell", tool_args["arguments"], _ctx)
            if not gate.allowed:
                return denial_result("execute_shell", tool_args["arguments"], gate)
            ran.append(True)
            return {"success": True, "result": {}}

        out = await _execute_tool_call_impl(_tc("rm -rf /tmp/regress-y"), _Chain(fake_chain), _Ctx())
        assert out["success"] is False
        assert out["result"].get("permission_denied_by_user") is True, out
        assert ran == []


class TestAsyncPanelWaitNotBudget:
    """2026-11-11 (session 55a72461, 计划模式现场): 面板化 (Step ③④) 后 TUI
    权限弹窗是**异步**询问 —— 用户读面板期间事件循环活着, asyncio 定时器照发。
    上面对 TestHumanWaitNotInBudget 只覆盖**阻塞式**弹窗 (循环停摆 → 定时器
    发不出来, 天然免疫); 异步时代靠 `human_ask_inflight(scope)` live 冻结
    预算 (权限闸在 ask 开跑时登记、结束时注销)。

    修复前现场: 第一条 `rm -rf` 的用户还在读危险地板面板时, 30s deadline
    等满补刀 → "工具执行超时(30.0s)", 命令没跑、授权丢失。
    """

    @pytest.mark.asyncio
    async def test_async_panel_wait_beyond_timeout_still_runs_tool(self, monkeypatch):
        """异步弹窗 0.5s + 工具超时 0.15s → 命令必须照常执行, 不得判超时。
        核心差异: await 而不是 time.sleep —— 事件循环活着, 定时器**能**触发。
        timeout 走 arguments (execute_shell 是重活类, 模型参数优先, 现场即
        "任务强制 timeout=30") —— 打 TOOL_TIMEOUTS 对它无效, 别抄错。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        ran = []

        async def async_allow(_q):
            await asyncio.sleep(0.5)
            return "allow"

        _install(async_allow)

        async def fake_chain(_ctx, tool_args):
            gate = await check_tool_permission(
                "execute_shell", tool_args["arguments"], _ctx)
            if not gate.allowed:
                return denial_result("execute_shell", tool_args["arguments"], gate)
            await asyncio.sleep(0.05)          # 模拟真正的工具执行
            ran.append(tool_args["arguments"]["command"])
            return {"success": True, "result": {"stdout": "ok"}}

        t0 = time.monotonic()
        out = await _execute_tool_call_impl(
            _tc("rm -rf /tmp/regress-z", timeout=0.15), _Chain(fake_chain), _Ctx())
        elapsed = time.monotonic() - t0

        assert out.get("quality") != "timeout", (
            f"面板阅读期的人类等待被算进工具预算, 命令被误杀: {out}"
        )
        assert out["success"] is True, out
        assert ran == ["rm -rf /tmp/regress-z"], "授权后命令必须真的执行"
        assert elapsed >= 0.5, "前提没成立: 异步等待未超过预算"

    @pytest.mark.asyncio
    async def test_async_deny_still_zero_side_effect(self, monkeypatch):
        """异步拒绝路径不变: 等待期结束后 deny → 不执行、结构化拒绝标记在场,
        且在途登记必须清干净 (不许给同会话后续调用残留冻结)。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        ran = []

        async def async_deny(_q):
            await asyncio.sleep(0.2)
            return "deny"

        _install(async_deny)

        async def fake_chain(_ctx, tool_args):
            gate = await check_tool_permission(
                "execute_shell", tool_args["arguments"], _ctx)
            if not gate.allowed:
                return denial_result("execute_shell", tool_args["arguments"], gate)
            ran.append(True)
            return {"success": True, "result": {}}

        out = await _execute_tool_call_impl(
            _tc("rm -rf /tmp/regress-w", timeout=5), _Chain(fake_chain), _Ctx())
        assert out["success"] is False
        assert out["result"].get("permission_denied_by_user") is True, out
        assert ran == []
        assert not permission_gate.human_ask_inflight("regress-perm-wait"), (
            "询问结束 (拒绝) 后在途登记必须注销")

    @pytest.mark.asyncio
    async def test_inflight_flag_live_visible_in_main_ask(self, monkeypatch):
        """主路径括弧: 回调在途时可 live 读到在途标记; 询问结束即清。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        seen = []

        async def sampler(_q):
            seen.append(permission_gate.human_ask_inflight("regress-perm-wait"))
            await asyncio.sleep(0.1)
            return "allow"

        _install(sampler)
        out = await check_tool_permission(
            "execute_shell", {"command": "python3 -c pass"}, _Ctx())
        assert out.allowed is True
        assert seen and all(seen), f"ask 在途期回调必须读到 True: {seen}"
        assert not permission_gate.human_ask_inflight("regress-perm-wait"), (
            "ask 结束后在途标记必须清掉")

    @pytest.mark.asyncio
    async def test_inflight_flag_live_visible_in_priv_ask(self, monkeypatch):
        """提权括弧 (priv 分支) 同样登记: 两个括弧都接线, 别漏一个。"""
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
        seen = []

        async def sampler(_q):
            seen.append(permission_gate.human_ask_inflight("_global"))
            await asyncio.sleep(0.1)
            return "allow"

        _install(sampler)
        out = await check_tool_permission(
            "execute_shell", {"command": "sudo ls /root"}, ctx=None)
        assert out.allowed is True, out
        assert seen and all(seen), f"priv 括弧在途期必须读到 True: {seen}"
        assert not permission_gate.human_ask_inflight("_global")

    def test_inflight_counter_nesting_balanced(self):
        """计数器语义: 嵌套/相邻登记, 减到零才清; 多注销不误伤 (负值兜底)。"""
        s = "regress-inflight-nest"
        permission_gate.human_ask_begin(s)
        permission_gate.human_ask_begin(s)
        assert permission_gate.human_ask_inflight(s)
        permission_gate.human_ask_end(s)
        assert permission_gate.human_ask_inflight(s), "减一个嵌套登记不能清掉另一个"
        permission_gate.human_ask_end(s)
        assert not permission_gate.human_ask_inflight(s)
        permission_gate.human_ask_end(s)  # 多 end 不许炸 (字典里已无 key)
        assert not permission_gate.human_ask_inflight(s)


class TestAwaitExcludingHumanWait:
    """契约级: 预算只在"没有人在看弹窗"时才走表。"""

    @pytest.mark.asyncio
    async def test_returns_result_when_no_wait(self):
        async def quick():
            await asyncio.sleep(0.01)
            return "ok"
        assert await await_excluding_human_wait(quick(), 1.0) == "ok"

    @pytest.mark.asyncio
    async def test_raises_timeout_when_tool_is_slow(self):
        async def slow():
            await asyncio.sleep(0.5)
            return "ok"
        with pytest.raises(asyncio.TimeoutError):
            await await_excluding_human_wait(slow(), 0.1)

    @pytest.mark.asyncio
    async def test_human_wait_credits_back_budget(self, monkeypatch):
        """人类等待 0.3s + 预算 0.15s → 预算复位, 任务正常完成。"""
        clock = {"v": 0.0}
        # 2026-10-24 语义迁移: 记账改为按会话分桶 (human_wait_total(scope)),
        # stub 必须接受 scope 形参; 断言口径不变 (人类等待只冻结预算, 不扣机器时间)。
        monkeypatch.setattr(permission_gate, "human_wait_total",
                            lambda scope="_global": clock["v"])

        async def human_then_work():
            time.sleep(0.3)          # 阻塞式弹窗
            clock["v"] += 0.3        # 闸记账
            await asyncio.sleep(0.05)
            return "done"

        assert await await_excluding_human_wait(human_then_work(), 0.15) == "done"

    @pytest.mark.asyncio
    async def test_cancel_cleans_up_task(self):
        started = asyncio.Event()
        finished = []

        async def slow():
            started.set()
            try:
                await asyncio.sleep(5)
                finished.append("no")
            except asyncio.CancelledError:
                finished.append("cancelled")
                raise

        task = asyncio.create_task(await_excluding_human_wait(slow(), 0.1))
        with pytest.raises(asyncio.TimeoutError):
            await task
        await asyncio.sleep(0)
        assert finished == ["cancelled"], "超时后内层任务必须被取消, 不能泄漏"

    @pytest.mark.asyncio
    async def test_inflight_freezes_deadline(self, monkeypatch):
        """契约级: 询问在途 (异步面板) + 结束时记账 → deadline 冻结, 预算不扣。
        2026-11-11: 没这个分支时, 在途期 `remaining <= 0` 直接补刀 (现场根因)。"""
        state = {"inflight": 0, "wait": 0.0}
        # 与既有用例同口径: 打模块属性 (函数内 import 取的是打桩后的引用)
        monkeypatch.setattr(permission_gate, "human_ask_inflight",
                            lambda scope="_global": state["inflight"] > 0)
        monkeypatch.setattr(permission_gate, "human_wait_total",
                            lambda scope="_global": state["wait"])

        async def panel_then_work():
            state["inflight"] = 1
            await asyncio.sleep(0.4)          # 用户读面板 (事件循环活着)
            state["wait"] = 0.4              # 闸在询问结束时记账
            state["inflight"] = 0
            await asyncio.sleep(0.05)        # 真正的工具执行
            return "done"

        assert await await_excluding_human_wait(panel_then_work(), 0.15) == "done"

    @pytest.mark.asyncio
    async def test_inflight_absorbs_wait_recorded_at_end(self, monkeypatch):
        """现场根因形态: **读取期无任何记账**, 记账落账晚于 deadline。
        1.0s 读面板 (在途) + 结束才记账 + 0.5s 工具执行, 预算 1.0s:
        修复前 deadline 在 1.0s 触发时 `human_wait_total` 还是 0 → 补刀误杀;
        修复后在途冻结, 记账由吸收分支吃掉, 命令照常完成。"""
        state = {"inflight": 0, "wait": 0.0}
        monkeypatch.setattr(permission_gate, "human_ask_inflight",
                            lambda scope="_global": state["inflight"] > 0)
        monkeypatch.setattr(permission_gate, "human_wait_total",
                            lambda scope="_global": state["wait"])

        async def slow_read_panel():
            state["inflight"] = 1
            await asyncio.sleep(1.0)      # 用户读面板: 事件循环活着, 尚未记账
            state["wait"] = 1.0          # 询问结束时才落账 (闸 finally 顺序: 先记账)
            state["inflight"] = 0        # 再清在途
            await asyncio.sleep(0.5)     # 真正的工具执行
            return "ok"

        assert await await_excluding_human_wait(slow_read_panel(), 1.0) == "ok"
