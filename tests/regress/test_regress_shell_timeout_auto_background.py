# -*- coding: utf-8 -*-
"""回归守卫: shell 超时自动转后台 + wait_shell (2026-12-20 P0, 对齐 CC auto-background)。

来源: 用户现场「超时处理没达到 Claude Code 那种」→ 2.1.346 逆向结论
（Hermes 执行记录 2026-12-20-ClaudeCode超时机制逆向调研）: 到点不杀、转后台继续跑、
输出流 spill 文件、完成发事件、模型用 wait 类工具拉取、后台 ~2h 硬顶。

本守卫钉的行为:
  ①  env 矩阵: XIAOLEI_SHELL_BG_ON_TIMEOUT 默认 on / 关法; XIAOLEI_SHELL_BG_CAP 默认 7200 / <=0 不设顶;
  ②  本地 mode=local 超时(默认开) → 进程**不杀**, 结果 metadata 带 auto_backgrounded +
     background_task + spill 路径, 文案引导 wait_shell / read_file, 明令不要重发原命令;
  ③  后台命令跑完 → wait_shell 报 done + exit 0 + 尾部输出 + 存档路径;
  ④  XIAOLEI_SHELL_BG_ON_TIMEOUT=0 → 回滚旧杀行为（原 2026-11-15 语义原样保留,
     由 test_regress_command_timeout_is_upper_bound.py 换防钉住）;
  ⑤  wait_shell: 未知 task / 列表 / cancel 停任务 / 硬顶 killed_cap / 完成事件上总线;
  ⑥  结构守卫: wait_shell 注册进工具表 + SELF_BOUNDED_TOOLS + TOOL_TIMEOUTS + 接线点。
"""
import asyncio
import os
import time

import pytest


# ── 工具函数 ────────────────────────────────────────────────────────────

def _bg_env_off(monkeypatch):
    monkeypatch.setenv("XIAOLEI_SHELL_BG_ON_TIMEOUT", "0")


def _run_shell(command, timeout, monkeypatch=None):
    from core.multi_agent_v2.tools.tool_registry import _handle_execute_shell
    return asyncio.run(_handle_execute_shell({"command": command, "mode": "local", "timeout": timeout}))


def _run_wait(args, monkeypatch=None):
    from core.multi_agent_v2.tools.tool_registry import _handle_wait_shell
    return asyncio.run(_handle_wait_shell(args))


def _text(res):
    return res["result"]["content"][0]["text"]


# ── ① env 矩阵 ──────────────────────────────────────────────────────────

class TestEnvMatrix:
    @pytest.mark.parametrize("val,expect", [
        (None, True), ("1", True), ("on", True), ("true", True), ("yes", True),
        ("0", False), ("off", False), ("false", False), ("no", False), ("garbage", True),
    ])
    def test_on_flag(self, monkeypatch, val, expect):
        from core.multi_agent_v2.tools import background_shell as bg
        if val is None:
            monkeypatch.delenv("XIAOLEI_SHELL_BG_ON_TIMEOUT", raising=False)
        else:
            monkeypatch.setenv("XIAOLEI_SHELL_BG_ON_TIMEOUT", val)
        assert bg.bg_on_timeout_enabled() is expect

    @pytest.mark.parametrize("val,expect", [
        (None, 7200), ("3600", 3600), ("0", 0), ("-5", 0), ("abc", 7200),
    ])
    def test_cap(self, monkeypatch, val, expect):
        from core.multi_agent_v2.tools import background_shell as bg
        if val is None:
            monkeypatch.delenv("XIAOLEI_SHELL_BG_CAP", raising=False)
        else:
            monkeypatch.setenv("XIAOLEI_SHELL_BG_CAP", val)
        assert bg.bg_cap_seconds() == expect


# ── ②③ 超时转后台 → wait_shell 收终态 ─────────────────────────────────

class TestAutoBackground:
    def test_timeout_moves_to_background_and_waits_to_done(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SHELL_BG_CAP", "120")   # 收紧顶, 别留 2h 孤儿
        tok = f"bg-{os.getpid()}-{int(time.time())}"
        res = _run_shell(f"echo first-{tok}; sleep 3; echo second-{tok}", 1, monkeypatch)
        md = res["metadata"]
        assert md["timed_out"] is True and md["exit"] == 124
        assert md["auto_backgrounded"] is True
        task_id = md["background_task"]
        assert task_id.startswith("shbg_")
        assert os.path.exists(md["spill"]), "spill 文件必须真存在"
        text = _text(res)
        assert "自动转入后台" in text and task_id in text
        assert "不要重发原命令" in text, "必须明令禁止双开"
        assert "wait_shell" in text
        # 到点前已产出的输出必须留在结果里
        assert f"first-{tok}" in text

        # 等它跑完（sleep 3 + reaper 节拍）
        wres = _run_wait({"task_id": task_id, "timeout": 8}, monkeypatch)
        assert wres["metadata"]["state"] == "done", f"wait_shell 没收尾: {_text(wres)}"
        wtxt = _text(wres)
        assert f"second-{tok}" in wtxt, "完成后尾部输出必须可见"
        assert "成功" in wtxt

    def test_fast_command_completes_inline(self, monkeypatch):
        # 预算内完成 → 普通成功结果（不走 bg 分支, 不谎报后台）
        res = _run_shell(f"echo inline-{os.getpid()}", 5, monkeypatch)
        assert res["metadata"]["exit"] == 0
        assert "auto_backgrounded" not in res["metadata"]
        assert "后台" not in _text(res)

    def test_rollback_env_kills_as_before(self, monkeypatch):
        _bg_env_off(monkeypatch)
        res = _run_shell(f"echo rb-{os.getpid()}; sleep 5", 1, monkeypatch)
        md = res["metadata"]
        assert md["timed_out"] is True and "auto_backgrounded" not in md
        text = _text(res)
        assert "进程树已终止" in text, "回滚路径必须是旧杀行为文案"
        # 回滚路径不注册后台任务
        from core.multi_agent_v2.tools import background_shell as bg
        assert not any(r["state"] == "running" for r in bg.list_tasks(50)), \
            "回滚路径（杀掉）不许留下后台任务"


# ── ⑤ wait_shell 各态 ──────────────────────────────────────────────────

class TestWaitShell:
    def test_unknown_task(self, monkeypatch):
        res = _run_wait({"task_id": "shbg_no_such", "timeout": 0}, monkeypatch)
        assert "未知 task_id" in _text(res)
        assert res["metadata"]["state"] == "unknown"

    def test_list_empty_or_shows_running(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SHELL_BG_CAP", "120")
        tok = f"lst-{os.getpid()}"
        res = _run_shell(f"echo {tok}; sleep 2", 1, monkeypatch)
        task_id = res["metadata"]["background_task"]
        lst = _run_wait({}, monkeypatch)
        assert task_id in _text(lst), "列表必须出现 running 的 task_id"

    def test_cancel_stops_task(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SHELL_BG_CAP", "120")
        tok = f"cancel-{os.getpid()}"
        res = _run_shell(f"echo {tok}; sleep 30", 1, monkeypatch)
        task_id = res["metadata"]["background_task"]
        c = _run_wait({"task_id": task_id, "cancel": True}, monkeypatch)
        assert c["metadata"]["state"] == "cancelled"
        # 进程组真没了
        from core.multi_agent_v2.tools import background_shell as bg
        pid = bg.status(task_id)["pid"]
        time.sleep(0.3)
        try:
            os.kill(pid, 0)
            raise AssertionError("cancel 后进程还活着")
        except ProcessLookupError:
            pass

    def test_cap_kills_task(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SHELL_BG_CAP", "2")
        tok = f"cap-{os.getpid()}"
        res = _run_shell(f"echo {tok}; sleep 30", 1, monkeypatch)
        task_id = res["metadata"]["background_task"]
        w = _run_wait({"task_id": task_id, "timeout": 6}, monkeypatch)
        assert w["metadata"]["state"] == "killed_cap", _text(w)
        assert "后台预算" in _text(w)
        # killed_cap 文案不许用「预算到点/执行超时（」原句（防 is_timeout_result 文本兜底误判）
        from core.multi_agent_v2.tools.timeout_policy import is_timeout_result
        assert not is_timeout_result(w, tool="wait_shell"), \
            "wait_shell 结果被误标成工具层超时事实"

    def test_done_event_reaches_bus(self, monkeypatch):
        import core.multi_agent_v2.agents.subagent.events as ev
        bus = ev.AgentEventBus()
        monkeypatch.setattr(ev, "_bus", bus)
        monkeypatch.setenv("XIAOLEI_SHELL_BG_CAP", "120")
        tok = f"evt-{os.getpid()}"
        res = _run_shell(f"echo {tok}; sleep 2", 1, monkeypatch)
        task_id = res["metadata"]["background_task"]
        deadline = time.monotonic() + 8
        found = None
        while time.monotonic() < deadline:
            for e in bus.drain_recent(50):
                if e.kind == ev.EventKind.TOOL_END and \
                        e.data.get("background_task") == task_id and e.data.get("state") == "done":
                    found = e
                    break
            if found:
                break
            time.sleep(0.3)
        assert found is not None, "完成事件没上总线（auto_backgrounded 通知缺失）"
        assert found.data.get("auto_backgrounded") is True
        assert found.data.get("exit_code") == 0
        assert found.data.get("spill")


# ── ⑥ 结构守卫（接线点不许丢）─────────────────────────────────────────

class TestWiring:
    def test_wait_shell_registered_in_tool_defs(self):
        import core.multi_agent_v2.tools.tool_registry as tr
        names = [t.name for t in tr._SANDBOX_TOOL_DEFS]
        assert "wait_shell" in names
        t = next(t for t in tr._SANDBOX_TOOL_DEFS if t.name == "wait_shell")
        assert t.handler is tr._handle_wait_shell
        assert t.parameters["required"] == []  # 全可选: 列表/等待/取消 三种用法

    def test_wait_shell_in_self_bounded_and_timeouts(self):
        from core.multi_agent_v2.tools.timeout_policy import SELF_BOUNDED_TOOLS
        import core.multi_agent_v2.agents.tool_executor as te
        assert "wait_shell" in SELF_BOUNDED_TOOLS
        assert te.TOOL_TIMEOUTS["wait_shell"] == 20  # 快控量级（<=20 → 漏填落默认不烧轮次）

    def test_detach_wired_into_local_path(self):
        import inspect
        import core.multi_agent_v2.tools.tool_registry as tr
        src = inspect.getsource(tr._execute_shell_body)
        assert "bg_on_timeout_enabled" in src, "本地路径必须走 bg 开关"
        assert "auto_backgrounded" in src, "超时分支必须落 auto_backgrounded 事实位"

    def test_sandbox_path_not_backgrounded(self, monkeypatch):
        # 沙盒执行器有自己生命周期 —— P0 只改本地路径, 沙盒超时保持旧行为
        from core.tools.sandbox_executor import SandboxResult, ExecutionStatus
        import core.tools.sandbox_executor as se
        monkeypatch.setattr(se.SandboxExecutor, "execute_shell",
                            lambda self, command, limits=None, session_id="", background=False: SandboxResult(
                                status=ExecutionStatus.TIMEOUT, stdout="p", stderr="",
                                exit_code=-1, error_message="执行超时（1s）"))
        import core.multi_agent_v2.tools.tool_registry as tr
        res = asyncio.run(tr._handle_execute_shell(
            {"command": "sleep 5", "mode": "sandbox", "timeout": 1}))
        md = res["metadata"]
        assert md.get("mode") == "sandbox"
        assert "auto_backgrounded" not in md, "沙盒路径不许被 P0 波及"
