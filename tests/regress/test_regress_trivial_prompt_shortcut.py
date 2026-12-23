"""P0 trivial 短路回归守卫（2026-11-25）。

修一个 bug 必须同时在 tests/regress/ 提交 1 个最小回归测试。
本守卫覆盖 _is_trivial_prompt 三条件判据 + run_react 入口注入点。
"""
import os
import pytest

from core.multi_agent_v2.agents.react_core import _is_trivial_prompt


class TestTrivialPromptJudgment:
    """_is_trivial_prompt 三条件判据（短 + 无工具意图 + 无文件引用）。"""

    def test_short_chinese_greeting(self):
        # 条件①中文 ≤30 字 ②无意图 ③无路径 → 短路
        assert _is_trivial_prompt("你好")
        assert _is_trivial_prompt("你好，请只回复 OK")
        assert _is_trivial_prompt("在吗")
        assert _is_trivial_prompt("OK")

    def test_short_english_greeting(self):
        # 条件①ASCII ≤80 字符 ②无意图 ③无路径 → 短路
        assert _is_trivial_prompt("hello")
        assert _is_trivial_prompt("hi, just say OK please")
        assert _is_trivial_prompt("are you there?")

    def test_no_shortcut_when_tool_intent(self):
        # 条件②命中（运行/读取/创建/read/write/run…）→ 不短路
        assert not _is_trivial_prompt("运行 python main.py")
        assert not _is_trivial_prompt("读取 config.md 内容")
        assert not _is_trivial_prompt("创建一个 hello.py 文件")
        assert not _is_trivial_prompt("run the tests")
        assert not _is_trivial_prompt("read the file and tell me")
        assert not _is_trivial_prompt("write a report")

    def test_no_shortcut_when_file_path(self):
        # 条件③命中（~/ .py /Users/ /tmp/…）→ 不短路
        assert not _is_trivial_prompt("看看 ~/Desktop/test.py 是什么")
        assert not _is_trivial_prompt("hi /tmp/foo.py")
        assert not _is_trivial_prompt("check /Users/admin/x.md")
        assert not _is_trivial_prompt("open C:\\project\\main.js")

    def test_no_shortcut_when_long(self):
        # 条件①超长度 → 不短路
        assert not _is_trivial_prompt("你好" * 20)  # 80 字 > 30
        assert not _is_trivial_prompt("hello " * 20)  # 120 字符 > 80

    def test_empty_or_none(self):
        assert not _is_trivial_prompt("")
        assert not _is_trivial_prompt(None)

    def test_env_disable(self, monkeypatch):
        # XIAOLEI_TRIVIAL_SHORTCUT=0 回滚旧行为
        monkeypatch.setenv("XIAOLEI_TRIVIAL_SHORTCUT", "0")
        assert not _is_trivial_prompt("你好")

    def test_env_off_variants(self, monkeypatch):
        for v in ("off", "false", "0"):
            monkeypatch.setenv("XIAOLEI_TRIVIAL_SHORTCUT", v)
            assert not _is_trivial_prompt("你好")


class TestRunReactInjection:
    """run_react 入口注入点源码结构守卫。"""

    def test_shortcut_block_exists_in_run_react(self):
        import inspect
        from core.multi_agent_v2.agents import react_core
        src = inspect.getsource(react_core.run_react)
        # 短路块必须在 chain.on_start 之前
        assert "_is_trivial_prompt" in src
        assert "ctx._trivial_shortcut" in src
        assert "ctx.max_iterations = 1" in src
        assert "ctx.max_steps_per_round = 1" in src
        # 子代理不短路；2026-11-29 外层循环驱动（trivial_exempt）也不短路
        # （批处理短任务文案不是闲聊，见 test_regress_loop_goal_trivial_exempt）
        assert "not is_subagent and not trivial_exempt and _is_trivial_prompt" in src
        # trivial_exempt 参数存在且默认 False（chat 路径行为不变）
        assert "trivial_exempt: bool = False" in src
        # 短路块在 on_start 之前
        idx_shortcut = src.index("_is_trivial_prompt")
        idx_onstart = src.index("await chain.on_start")
        assert idx_shortcut < idx_onstart

    def test_trivial_shortcut_flag_set(self):
        import inspect
        from core.multi_agent_v2.agents import react_core
        src = inspect.getsource(react_core.run_react)
        assert "ctx._trivial_shortcut = True" in src


class TestTrivialIntentVocabulary2026_11_29:
    """2026-11-29 意图词扩列：浏览器操作类短任务不再被当闲聊（现场 0d47ab51）。"""

    def test_browser_task_not_trivial(self):
        # 现场事故原文（26 字，旧词表 帮我/打开/注册/浏览 全漏）
        assert not _is_trivial_prompt("使用ego浏览器来帮我打开魔塔社区注册免费的APIKey")
        assert not _is_trivial_prompt("帮我打开魔塔社区注册免费的APIKey")

    def test_new_action_verbs_not_trivial(self):
        for s in ("打开浏览器", "注册账户", "登录网站", "点击下载", "帮我看看这个"):
            assert not _is_trivial_prompt(s), s

    def test_plain_greeting_still_trivial(self):
        # 扩列不能过头：纯闲聊仍要短路（chat 场景「你好」不许烧工具循环）
        assert _is_trivial_prompt("你好")
        assert _is_trivial_prompt("在吗")
