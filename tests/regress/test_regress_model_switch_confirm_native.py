"""回归守卫 (2026-10-07 CLI 卡死): /model 切换确认必须走 PT 原生 y/n 输入。

根因: model_picker.async_model_switch 在 pt 常驻输入会话之后弹 rich
Prompt.ask 确认 — 此时终端 stdin 仍被 prompt_toolkit 残留状态污染, rich 的
choices 校验循环吃不到合法输入, 反复打印 "Please select one of the
available options" 卡死; 用户后续输入 "y" 与下一请求 "你好" 粘在同一行。
修复: cli/model_picker.py:async_model_switch 改调 cli/pt_app.pt_confirm
(prompt_toolkit PromptSession + Validator, 非 TTY 降级 Rich)。

契约:
  A. 确认返回非 True (False / None) → async_model_switch 走取消路径,
     不触达 router.switch_model, 不写 config。
  B. 确认输入不再经过 rich.prompt.Prompt.ask (卡死源)。
  C. pt_confirm.y/n 校验器: 合法词放行, 非法词拒收, 空输入按 default。
"""
import asyncio
from unittest.mock import patch


def _mk_models(monkeypatch, model_picker):
    monkeypatch.setattr(
        model_picker, "_load_models",
        lambda: (["deepseek-chat", "agnes-3.0-flash"], "glm-4", "zhipu"),
    )


class TestConfirmCancelPath:
    def test_confirm_false_cancels_without_richprompt(self, monkeypatch):
        """A+B: pt_confirm 给 False → 取消, RichPrompt.ask 从未被调用, 路由未触达。"""
        import cli.model_picker as model_picker

        async def _reject(msg):
            return False

        monkeypatch.setattr(model_picker, "pt_confirm", _reject, raising=False)
        _mk_models(monkeypatch, model_picker)
        with patch("rich.prompt.Prompt.ask",
                   side_effect=AssertionError("RichPrompt.ask 不该被调用 (卡死源)")):
            with patch("core.engine.llm_backend.get_llm_router",
                       side_effect=AssertionError("取消后不该触达 router")):
                # pt_confirm 是函数内 import — 直接 patch 模块属性注入
                with patch("cli.pt_app.pt_confirm", _reject):
                    ok = asyncio.run(model_picker.async_model_switch("deepseek-chat"))
        assert ok is False, "确认拒绝必须取消 (返回 False)"

    def test_confirm_none_cancels(self, monkeypatch):
        """A: pt_confirm 返回 None (EOF/Ctrl-C) 同样取消。"""
        import cli.model_picker as model_picker

        async def _cancel(msg):
            return None

        _mk_models(monkeypatch, model_picker)
        with patch("rich.prompt.Prompt.ask",
                   side_effect=AssertionError("RichPrompt.ask 不该被调用")):
            with patch("cli.pt_app.pt_confirm", _cancel):
                ok = asyncio.run(model_picker.async_model_switch("deepseek-chat"))
        assert ok is False


class TestYnValidator:
    def test_accepts_legal_words(self):
        from prompt_toolkit.document import Document
        from cli.pt_app import _yn_validator

        v = _yn_validator()
        for word in ("y", "Y", "yes", "n", "no", "是", "否"):
            v.validate(Document(word, cursor_position=len(word)))

    def test_rejects_illegal_word(self):
        from prompt_toolkit.document import Document
        from prompt_toolkit.validation import ValidationError
        from cli.pt_app import _yn_validator

        v = _yn_validator()
        try:
            v.validate(Document("maybe", cursor_position=5))
        except ValidationError:
            pass
        else:
            raise AssertionError("非法输入必须被拒收")

    def test_empty_follows_default(self):
        from prompt_toolkit.document import Document
        from prompt_toolkit.validation import ValidationError
        from cli.pt_app import _yn_validator

        # default=None → 空输入拒收
        try:
            _yn_validator(None).validate(Document("", cursor_position=0))
        except ValidationError:
            pass
        else:
            raise AssertionError("default=None 时空输入应拒收")
        # default 有值 → 空输入放行 (按 default)
        _yn_validator(True).validate(Document("", cursor_position=0))
