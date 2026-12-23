"""回归守卫: /btw 执行型 — 分流 + 独立 agent 会话 + 侧栏回流 (2026-11-18 用户三拍).

用户现场: btw 侧栏问「查找 GitHub 上的热搜」, 直答通道 (单轮无工具 LLM) 只能回
「没有该数据」, 但旧提示词惯性让它许下「我可以继续执行」的假承诺 (前一个守卫
test_regress_btw_no_tool_promise 已堵口 + 路由)。本次把路由兑现: 分流 LLM
(_triage_btw) 判 direct/execute, execute 起一个**独立 agent 会话** (run_react
直调, 非子代理通道) 真去取数, 结论回流侧栏 (set_btw_answer)。

定案 (本守卫锁定):
  1. 分流: 单轮 JSON 协议; 解析失败/LLM 不可用 → direct (fail-safe, 不误起执行会话);
     执行通道**默认开** (2026-11-18 用户拍板「全部都开通」: 未设 XIAOLEI_BTW_EXEC →
     分流照调; =0 回滚关闭, 关闭后纯直答连分流 LLM 都不调)。
  2. 执行: run_react(user_id=主 user_id, is_subagent=False, max_wall_seconds=软预算
     有界) — **永远不是子代理** (2026-11-18 用户拍板: 单独一个对话, 不是子
     agent, 不占主会话任何流程 — 不走 spawn.task / 没有角色降级 / 没有子代理
     专属副作用面); **会话身份独立** (新建 `btw_<8hex>` 会话, 不复用主会话
     sid — 复用会把执行会话的历史/记忆缠进主会话, 真机现场 short_term 99字
     → 1094字); **归属** = parent_id/ledger 挂主会话 sid (/switch + 账本可查);
     任务书注入主会话最近上下文窗口 (随时可看主会话在干什么)。
  3. 任务书: 研究式提问 → 结论内联 (≤150 字), 不建交付物文件、不写桌面。
  4. 侧栏: 「⏳ 执行中」占位; 旧结果/旧执行态不得盖新问题 (stale guard)。
  5. worker 线程入口 (命令 handler) 走 fire_btw_answer 丢事件循环 — 执行型要跑
     几分钟, 同步 _run_coro 60s 有界等待焊死 handler, 必须 fire-and-forget。
"""
import asyncio
import json
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(_REPO))

from cli.handlers import btw_handler  # noqa: E402
from cli.pt_app import PTInputSession  # noqa: E402
from prompt_toolkit.formatted_text import fragment_list_to_text  # noqa: E402


class _FakeCli:
    session_id = "main_sid"
    user_id = "uid_1"

    def __init__(self):
        from cli.command_parser import CommandParser
        self.command_parser = CommandParser()


class _FakeRouter:
    """router.chat 桩: 按预设文本返回, 记调用次数."""
    def __init__(self, text):
        self.text = text
        self.calls = 0
        self.last_messages = None

    def is_available(self):
        return True

    async def chat(self, messages, **kw):
        self.calls += 1
        self.last_messages = messages
        return self.text


def _patch_router(monkeypatch, router):
    import core.engine.llm_backend as lb
    monkeypatch.setattr(lb, "get_llm_router", lambda: router, raising=False)
    return router


class TestTriage:
    def test_parse_triage_execute_with_task(self, monkeypatch):
        """execute 判定必须带 task (任务书来源), 夹在散文里的 JSON 也要能抽."""
        verdict = btw_handler._parse_triage('判定: {"mode": "execute", "task": "抓取 GitHub 热榜"} 完毕')
        assert verdict == {"mode": "execute", "task": "抓取 GitHub 热榜"}

    def test_parse_triage_direct_fallbacks(self, monkeypatch):
        """坏 JSON / 缺 task / mode 非 execute / 空串 → 一律 direct (fail-safe)."""
        for bad in ("", "需要新数据!", '{"mode": "execute"}', '{"mode": "execute", "task": ""}',
                    '{"mode": "direct"}', "not json at all"):
            assert btw_handler._parse_triage(bad) == {"mode": "direct"}, f"{bad!r} 应回落 direct"

    def test_triage_execute_verdict_roundtrip(self, monkeypatch):
        """LLM 回合法 execute JSON → 分流结果带 task, 上下文只取账本 recent (显式开启下)."""
        monkeypatch.setenv("XIAOLEI_BTW_EXEC", "1")
        router = _patch_router(monkeypatch, _FakeRouter('{"mode": "execute", "task": "查天气"}'))
        cli = _FakeCli()
        verdict = asyncio.run(btw_handler._triage_btw(cli, "明天天气?"))
        assert verdict == {"mode": "execute", "task": "查天气"}
        assert router.calls == 1

    def test_triage_llm_unavailable_direct(self, monkeypatch):
        """LLM router 不可用 → direct (直答通道自己也会返回空, 不误派子代理)."""
        monkeypatch.setenv("XIAOLEI_BTW_EXEC", "1")
        _patch_router(monkeypatch, None)
        assert asyncio.run(btw_handler._triage_btw(_FakeCli(), "x?")) == {"mode": "direct"}

    def test_triage_bad_json_direct(self, monkeypatch):
        """LLM 回非 JSON → direct (fail-safe, 保持快)."""
        monkeypatch.setenv("XIAOLEI_BTW_EXEC", "1")
        _patch_router(monkeypatch, _FakeRouter("这需要新数据, 我来执行吧"))
        assert asyncio.run(btw_handler._triage_btw(_FakeCli(), "查找热搜")) == {"mode": "direct"}

    def test_triage_env_rollback_no_llm(self, monkeypatch):
        """XIAOLEI_BTW_EXEC=0 关闭执行通道: 连 LLM 都不调 (纯 direct)."""
        router = _FakeRouter('{"mode": "execute", "task": "x"}')
        _patch_router(monkeypatch, router)
        monkeypatch.setenv("XIAOLEI_BTW_EXEC", "0")
        verdict = asyncio.run(btw_handler._triage_btw(_FakeCli(), "查找热搜"))
        assert verdict == {"mode": "direct"} and router.calls == 0

    def test_triage_default_on_unsets(self, monkeypatch):
        """默认开 (2026-11-18 用户拍板「全部都开通」): 未设 XIAOLEI_BTW_EXEC → 分流 LLM 照调."""
        router = _patch_router(monkeypatch, _FakeRouter('{"mode": "direct"}'))
        monkeypatch.delenv("XIAOLEI_BTW_EXEC", raising=False)
        verdict = asyncio.run(btw_handler._triage_btw(_FakeCli(), "查找热搜"))
        assert verdict == {"mode": "direct"} and router.calls == 1, "开启时必须调分流 LLM"

    def test_exec_flag_default_on_only_zero_off(self, monkeypatch):
        """默认开口径 (「全部都开通」): 只有字面量 "0" 关闭执行通道,
        未设 / 1 / true / yes / 2 / 01 全开."""
        for v in ("1", "true", "yes", "2", "01"):
            monkeypatch.setenv("XIAOLEI_BTW_EXEC", v)
            assert btw_handler._btw_exec_enabled(), f"{v!r} 应使执行通道开启"
        monkeypatch.delenv("XIAOLEI_BTW_EXEC", raising=False)
        assert btw_handler._btw_exec_enabled(), "未设置必须默认开"
        monkeypatch.setenv("XIAOLEI_BTW_EXEC", "0")
        assert not btw_handler._btw_exec_enabled(), "仅 =0 回滚关闭"


class TestExecute:
    def test_execute_calls_run_react_not_spawn(self, monkeypatch):
        """_execute_btw 必须走 run_react 直调 (独立 agent 会话, 非子代理):
        user_id 主 user_id / is_subagent=False (永远不是子代理 — 没有角色降级) /
        max_wall_seconds 软预算有界; 且**不得**触碰 spawn.task。"""
        import core.multi_agent_v2.agents.react_core as rc
        calls = {}

        async def _fake_run_react(**kwargs):
            calls.update(kwargs)
            return {"success": True, "output": "final_answer: 结论ABC", "exit_reason": "completed"}

        monkeypatch.setattr(rc, "run_react", _fake_run_react)

        def _no_spawn(**kw):
            raise AssertionError("独立 agent 会话路径不得走 spawn.task (子代理通道)")

        import core.multi_agent_v2.agents.subagent.spawn as spawn_mod
        monkeypatch.setattr(spawn_mod, "task", _no_spawn)
        out = asyncio.run(btw_handler._execute_btw(_FakeCli(), "查找 GitHub 热搜", "抓取 GitHub 热榜"))
        assert calls["user_id"] == "uid_1"
        assert calls.get("is_subagent", False) is False, "永远不是子代理"
        assert 60 <= calls["max_wall_seconds"] <= 900, "内层软预算必须有界"
        assert "主会话当前上下文" in str(calls["task_description"]), "任务书注入主会话上下文窗口"
        assert isinstance(out, str) and out, "抽到的结论回流侧栏必须是文本"

    def test_execute_session_id_isolated_btws_prefix(self, monkeypatch):
        """**会话身份独立** (2026-11-18 现场定案: 「它就是单独一个对话」):
        执行会话必须新建 `btw_<8hex>` 会话, **不得**复用主会话 sid — 复用会把
        执行会话的 ReAct 历史/short_term 记忆缠进主会话, 主会话下一轮直接带
        执行会话的尾巴续跑 (真机现场: short_term 99字 → 1094字, 补充信息串场)。
        归属 (parent_id/ledger 挂主会话) 由 run_react 侧承担, 身份与归属分开。"""
        import core.multi_agent_v2.agents.react_core as rc
        calls = {}

        async def _fake_run_react(**kwargs):
            calls.update(kwargs)
            return {"success": True, "output": "final_answer: ok", "exit_reason": "completed"}

        monkeypatch.setattr(rc, "run_react", _fake_run_react)
        asyncio.run(btw_handler._execute_btw(_FakeCli(), "q", "t"))
        sid = calls["session_id"]
        assert sid.startswith("btw_") and len(sid) == 12, f"会话身份必须独立: {sid}"
        assert sid != "main_sid", "不得复用主会话 sid (会缠住主会话历史)"
        assert "btw_" in sid and sid != "main_sid"

    def test_execute_task_description_inline_no_deliverable(self):
        """任务书: 结论写进收尾答复, 不建交付物、不写桌面 (btw 是插话不是任务)."""
        d = btw_handler._compose_btw_exec_task("查找 GitHub 热搜", "抓取 GitHub 热榜首页")
        assert "不要创建交付物文件" in d and "不要写桌面" in d
        assert "查找 GitHub 热搜" in d and "抓取 GitHub 热榜首页" in d
        # task_desc 空 → 回落到原问题
        d2 = btw_handler._compose_btw_exec_task("查找 GitHub 热搜", "")
        assert "查找 GitHub 热搜" in d2

    def test_execute_no_desktop_write_btws_exec_source(self, monkeypatch, tmp_path):
        """**不跟主会话抢桌面** (2026-11-18 现场定案: 独立 agent 会话收尾时
        _save_final_answer_to_desktop 必须跳过 — 旧实现走「主代理」分支,
        主会话与 btw 会话各写一次 ~/Desktop/v2_result.txt 互相覆盖,
        主会话收的尾被 btw 盖掉)。

        两层断言:
          ① 接线: _execute_btw 必须把 run_react 包在 exec_source("btw_exec") 里
             (ContextVar, asyncio 任务树继承 — 收尾路径读到 "btw_exec");
          ② 效果: btw_exec 作用域内 _save_final_answer_to_desktop 返回 "" 且
             不碰桌面文件 (对照: 主会话/子代理/workflow 三档各自的行为不变)。
        """
        import core.multi_agent_v2.agents.react_core as rc
        import core.multi_agent_v2.orchestration.exec_context as ec
        from core.multi_agent_v2.agents.middleware import RunContext

        # ① 接线: _execute_btw 源码必须含 exec_source("btw_exec")
        import inspect
        src = inspect.getsource(btw_handler._execute_btw)
        assert 'exec_source("btw_exec")' in src, (
            "_execute_btw 必须把 run_react 包在 exec_source('btw_exec') 里 "
            "(收尾查 is_btw_session() 跳过桌面落盘)")

        # ② 效果: btw_exec 作用域内收尾跳过桌面; 退出作用域恢复主会话行为
        ctx = RunContext(task_description="写点东西")
        ctx.final_answer = "这是一段足够长的最终答复，用来触发桌面落盘（>=50 字）。" * 3
        with ec.exec_source("btw_exec"):
            assert ec.is_btw_session(), "btw_exec 作用域内 is_btw_session() 必须为真"
            path = rc._save_final_answer_to_desktop(ctx, desktop_dir=str(tmp_path))
        assert path == "", "btw 执行会话不该写桌面结果文件"
        assert not (tmp_path / "v2_result.txt").exists()
        assert not ec.is_btw_session(), "退出作用域后必须复位（不许泄漏到主会话）"
        # 对照: 主会话（无标记）默认 = 日志模式不写文件（2026-12-13 语义换防）；
        # 回滚开关 XIAOLEI_DESKTOP_RESULT=1 下照旧写桌面
        ctx2 = RunContext(task_description="写点东西")
        ctx2.final_answer = ctx.final_answer
        monkeypatch.delenv("XIAOLEI_DESKTOP_RESULT", raising=False)
        path2 = rc._save_final_answer_to_desktop(ctx2, desktop_dir=str(tmp_path))
        assert path2 == "", "主会话默认收尾改打执行日志，不再写桌面文件"
        monkeypatch.setenv("XIAOLEI_DESKTOP_RESULT", "1")
        path3 = rc._save_final_answer_to_desktop(ctx2, desktop_dir=str(tmp_path))
        assert path3 and (tmp_path / "v2_result.txt").exists(), "回滚开关下主会话照旧写桌面"

    def test_main_context_window_uses_ledger_recent(self, monkeypatch):
        """主会话上下文窗口 = 账本 recent (只读): 执行会话随时可看主会话在干什么."""
        import core.memory.conversation_ledger as ledger
        captured = {}

        def _fake_recent(uid, limit=8, session_id=""):
            captured.update({"uid": uid, "limit": limit, "sid": session_id})
            return [{"role": "user", "content": "主任务: 写个报告"},
                    {"role": "assistant", "content": "开始写..."}]

        monkeypatch.setattr(ledger, "recent", _fake_recent)
        w = btw_handler._btw_main_context_window(_FakeCli())
        assert "[user] 主任务: 写个报告" in w and "[assistant] 开始写..." in w
        assert captured["sid"] == "main_sid" and captured["uid"] == "uid_1"
        assert captured["limit"] == 8, "窗口默认最近 8 条"


class TestExtract:
    def test_result_success_final_answer(self):
        """成功 → 收尾答复 final_answer 抽出来 (任务书已要求 ≤150 字内联结论)."""
        r = {"success": True, "output": "过程...\nfinal_answer: 热搜第一: 某项目", "exit_reason": "completed"}
        assert "某项目" in btw_handler._btw_exec_result(r, "q")

    def test_result_success_output_fallback(self):
        """final_answer 抽不到 → output 兜底, 仍非空."""
        r = {"success": True, "output": "直接结论XYZ", "exit_reason": "completed"}
        assert "直接结论XYZ" in btw_handler._btw_exec_result(r, "q")

    def test_result_failure_not_success_rendering(self):
        """失败 → 状态 + 已有进展 (final_answer 残留), 不许渲染成「成功」."""
        r = {"success": False, "error": "连续无产出", "exit_reason": "verification_failed",
             "output": "final_answer: 已读 2 个文件, 未完成抓取"}
        out = btw_handler._btw_exec_result(r, "q")
        assert "未成功" in out and "已读 2 个文件" in out

    def test_execute_timeout_message_not_success(self, monkeypatch):
        """外层墙 (_inner+90) 到点 → 文案说明超时 + 给出口 (主输入框 / /switch),
        不冒充成功。模拟: run_react 协程抛 TimeoutError (等价 wait_for 到点, 秒级返回)."""
        import core.multi_agent_v2.agents.react_core as rc

        async def _boom(**kw):
            raise asyncio.TimeoutError()

        monkeypatch.setattr(rc, "run_react", _boom)
        out = asyncio.run(btw_handler._execute_btw(_FakeCli(), "q", "t"))
        assert "执行超时" in out and "主输入框" in out, "超时文案必须给出口, 不许沉默"


class TestSidebarStates:
    def _sess(self):
        return PTInputSession(_FakeCli(), persistent=True)

    def _content(self, sess, w=36, h=12):
        lines = sess.btw_sidebar_lines(w, h)
        return [fragment_list_to_text([r[1]]) for r in lines[1:-1]]

    def test_exec_placeholder_renders(self):
        """执行中 + 无答案 → 「⏳ 执行中: <任务首行>…」占位 (不再是干等的「等待回答」)."""
        s = self._sess()
        s.toggle_btw_sidebar("查找 GitHub 热搜")
        s.set_btw_exec("查找 GitHub 热搜", "抓取 GitHub 热榜首页")
        texts = self._content(s)
        assert any("⏳ 执行中" in t for t in texts)
        assert not any("(等待回答" in t for t in texts)

    def test_waiting_placeholder_when_no_exec(self):
        """非执行型 (直接分流到 direct): 仍保持旧「(等待回答…)」占位."""
        s = self._sess()
        s.toggle_btw_sidebar("短问题?")
        texts = self._content(s)
        assert any("(等待回答" in t for t in texts)

    def test_stale_answer_rejected(self):
        """旧问题结果回流时不得盖新问题: 问了 q2 之后, q1 的答案直接丢弃."""
        s = self._sess()
        s.toggle_btw_sidebar("问题一?")
        s.set_btw_answer("问题一?", "旧答案")
        assert s._btw_a == "旧答案"
        s.toggle_btw_sidebar("问题二?")
        assert s._btw_a == ""  # toggle 清旧答案
        s.set_btw_answer("问题一?", "stale")
        assert s._btw_q == "问题二?" and s._btw_a == "", "q1 的迟到答案必须被丢"

    def test_stale_exec_state_rejected(self):
        """同 stale guard: 旧问题的执行态也不许刷进新问题侧栏."""
        s = self._sess()
        s.toggle_btw_sidebar("问题一?")
        s.set_btw_exec("问题一?", "任务A")
        s.toggle_btw_sidebar("问题二?")
        s.set_btw_exec("问题一?", "任务B")
        assert s._btw_exec == "", "q1 的执行态在 q2 后必须失效"
        s.set_btw_exec("问题二?", "任务C")
        assert s._btw_exec == "任务C"

    def test_answer_landing_clears_exec(self):
        """答案回流 → 清执行态, 侧栏从「执行中」切到结论."""
        s = self._sess()
        s.toggle_btw_sidebar("q?")
        s.set_btw_exec("q?", "任务")
        s.set_btw_answer("q?", "已查到: 结论")
        assert s._btw_exec == "" and s._btw_a == "已查到: 结论"


class TestFireChannel:
    def _sess(self):
        return PTInputSession(_FakeCli(), persistent=True)

    def test_fire_without_loop_falls_back_false(self):
        """无活事件循环 (老内联模式 / app 未起) → False, 调用方回落同步直答."""
        s = self._sess()
        s._loop = None
        assert s.fire_btw_answer("q") is False

    def test_fire_schedules_flow_on_loop_thread(self):
        """worker 线程调 fire → 流水丢 TUI 事件循环 (call_soon_threadsafe), 调用方不阻塞."""
        s = self._sess()
        fired = []

        async def _fake_fetch(question):
            fired.append(question)

        s._btw_fetch_answer = _fake_fetch  # 实例属性遮蔽方法
        loop = asyncio.new_event_loop()
        s._loop = loop
        try:
            assert s.fire_btw_answer("q") is True, "有活 loop 必须走 fire 通道"
            assert fired == [], "call_soon_threadsafe 还没被 loop 消费"
            loop.run_until_complete(asyncio.sleep(0.01))
            assert fired == ["q"], "流水必须在 loop 线程被调度"
        finally:
            loop.close()

    def test_fetch_answer_flow_execute_branch(self, monkeypatch):
        """分流判 execute → 先置执行态再 _execute_btw, 结论 set_btw_answer 回流."""
        import cli.handlers.btw_handler as bh
        calls = []

        async def _triage(cli, q):
            calls.append(("triage", q))
            return {"mode": "execute", "task": "抓热榜"}

        async def _exec(cli, q, t):
            calls.append(("exec", q, t))
            return "已查到: X"

        async def _answer(cli, q):
            calls.append(("answer", q))
            return "不应走直答"

        monkeypatch.setattr(bh, "_triage_btw", _triage)
        monkeypatch.setattr(bh, "_execute_btw", _exec)
        monkeypatch.setattr(bh, "_answer_btw", _answer)
        s = self._sess()
        s.toggle_btw_sidebar("查找热搜")
        asyncio.run(s._btw_fetch_answer("查找热搜"))
        assert calls == [("triage", "查找热搜"), ("exec", "查找热搜", "抓热榜")], "execute 分支不得走直答"
        assert s._btw_a == "已查到: X" and s._btw_exec == ""

    def test_fetch_answer_flow_direct_branch(self, monkeypatch):
        """分流判 direct → 只走 _answer_btw, 不派子代理."""
        import cli.handlers.btw_handler as bh
        calls = []

        async def _triage(cli, q):
            calls.append("triage")
            return {"mode": "direct"}

        async def _answer(cli, q):
            calls.append("answer")
            return "直答结论"

        async def _exec(cli, q, t):
            calls.append("exec")
            return "不应执行"

        monkeypatch.setattr(bh, "_triage_btw", _triage)
        monkeypatch.setattr(bh, "_answer_btw", _answer)
        monkeypatch.setattr(bh, "_execute_btw", _exec)
        s = self._sess()
        s.toggle_btw_sidebar("短问题")
        asyncio.run(s._btw_fetch_answer("短问题"))
        assert calls == ["triage", "answer"], "direct 分支不得派子代理"
        assert s._btw_a == "直答结论"

    def test_fetch_answer_triage_crash_degrades_direct(self, monkeypatch):
        """分流 LLM 炸了 → 回落直答, 整条流水不许把侧栏打挂."""
        import cli.handlers.btw_handler as bh
        calls = []

        async def _boom(cli, q):
            raise RuntimeError("triage 炸了")

        async def _answer(cli, q):
            calls.append("answer")
            return "兜底直答"

        monkeypatch.setattr(bh, "_triage_btw", _boom)
        monkeypatch.setattr(bh, "_answer_btw", _answer)
        s = self._sess()
        s.toggle_btw_sidebar("q?")
        asyncio.run(s._btw_fetch_answer("q?"))
        assert calls == ["answer"] and s._btw_a == "兜底直答"


class TestCommandHandlerWiring:
    def test_tui_sidebar_fires_when_loop_alive(self, monkeypatch):
        """命令 handler (worker 线程) 入口: 有活事件循环 → fire_btw_answer, 不同步等."""
        import cli.tui_bridge as tb
        seen = {}

        class _FakeSess:
            def toggle_btw_sidebar(self, q):
                seen["toggled"] = q
                return True

            def set_btw_answer(self, q, a):
                seen["answered"] = (q, a)

            def fire_btw_answer(self, q):
                seen["fired"] = q
                return True

        monkeypatch.setattr(tb, "active_session", lambda: _FakeSess())

        def _no_sync_wait(*a, **kw):
            raise AssertionError("有 fire 通道时不得再同步 _run_coro 等待 (会把 handler 焊死)")

        monkeypatch.setattr(btw_handler, "_run_coro", _no_sync_wait)
        btw_handler._tui_btw_sidebar(_FakeCli(), "查找热搜")
        assert seen.get("fired") == "查找热搜", "必须走 fire 通道"
        assert seen.get("toggled") == "查找热搜"
        assert "answered" not in seen, "fire 通道下答案异步回流, 不在 handler 里同步 set"

    def test_tui_sidebar_falls_back_sync_direct_when_no_fire(self, monkeypatch):
        """老会话对象 (无 fire_btw_answer) → 回落同步直答, 行为不回退."""
        import cli.tui_bridge as tb
        seen = {}

        class _OldSess:
            def toggle_btw_sidebar(self, q):
                return True

            def set_btw_answer(self, q, a):
                seen["answered"] = (q, a)

        monkeypatch.setattr(tb, "active_session", lambda: _OldSess())
        monkeypatch.setattr(btw_handler, "_run_coro",
                            lambda fn, cli, q: "同步直答结果")
        btw_handler._tui_btw_sidebar(_FakeCli(), "q?")
        assert seen.get("answered") == ("q?", "同步直答结果"), "无 fire 通道必须同步直答兜底"
