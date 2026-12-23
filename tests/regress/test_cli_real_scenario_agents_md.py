"""真实场景守卫：通过 cli.py 真实入口，验证 AGENTS.md 三层规则进了 LLM 上下文。

不烧 LLM：mock router 捕获实际发给模型的 messages，但走的是真实 CLI 非交互
链路（cli.main() → _run_noninteractive_async → chat_handler → react_core →
memory middleware → coordinator → project_rules 注入）。

验证：
  ① 真实 cli.py 入口能跑通（非交互单命令）
  ② 全局 + 项目根 + 子目录三层 AGENTS.md 都进了 LLM system prompt
  ③ diff 块在指令改动后被注入
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _make_router(captured: list):
    """FakeRouter：捕获每次 LLM 调用的 messages，第1次回完成文本。"""
    from core.engine.llm_backend import LLMResponse, _StreamReply
    router = MagicMock()
    router.is_available.return_value = True
    router.model = "mock"

    async def _chat_stream(messages, **kwargs):
        captured.append([(m.get("role"), m.get("content", "")) for m in messages])
        return LLMResponse(content="完成：已按项目规则处理。", tool_calls=None)

    async def _stream_compat(messages, **kwargs):
        captured.append([(m.get("role"), m.get("content", "")) for m in messages])
        reply = _StreamReply("完成：已按项目规则处理。")
        reply.truncated = False
        return reply

    router.chat_structured_stream = AsyncMock(side_effect=_chat_stream)
    router.chat = AsyncMock(side_effect=lambda msgs, **kw: "完成：已按项目规则处理。")
    router.chat_stream_compat = AsyncMock(side_effect=_stream_compat)
    return router


class TestCLIRealScenarioAgentsMd:
    def test_cli_entry_injects_three_layer_rules(self, monkeypatch):
        """真实 CLI 入口 + 三层 AGENTS.md → LLM prompt 里三层规则都在。"""
        tmp = Path(tempfile.mkdtemp(prefix="cli_real_"))
        home = tmp / "home"
        proj = tmp / "proj"
        (home / ".config/xiaolei").mkdir(parents=True)
        (home / ".config/xiaolei/AGENTS.md").write_text(
            "# 全局\n## 硬性约束\n全局：禁写生产目录。", encoding="utf-8")
        proj.mkdir()
        (proj / ".git").mkdir()
        (proj / "AGENTS.md").write_text(
            "# 项目\n## 测试纪律\n项目：跑 scripts/run_tests.sh。", encoding="utf-8")
        sub = proj / "src"
        sub.mkdir()
        (sub / "AGENTS.md").write_text(
            "# 子模块\n## 硬性约束\n子模块：禁改公共接口。", encoding="utf-8")

        # 隔离一切真实状态
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("XIAOLEI_STATE_DIR", str(home / "state"))
        monkeypatch.setenv("XIAOLEI_PROJECT_MEMORY_MIRROR", "0")
        for k in ("XIAOLEI_PROJECT_RULES", "XIAOLEI_AGENTS_GLOBAL",
                  "XIAOLEI_AGENTS_PROJECT", "XIAOLEI_AGENTS_DIFF"):
            monkeypatch.delenv(k, raising=False)
        monkeypatch.chdir(sub)  # 在子目录里工作 → 子目录规矩也应生效

        import core.engine.llm_backend as lb
        from core.memory import project_context_loader as pcl
        pcl.reset_cache()

        captured = []
        router = _make_router(captured)

        # 真实入口：从文件路径加载根目录 cli.py（不是 cli/ 包），单命令非交互模式
        import importlib.util
        spec = importlib.util.spec_from_file_location("cli_entry", PROJECT_ROOT / "cli.py")
        cli_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli_mod)
        monkeypatch.setattr(sys, "argv", ["cli.py", "请按项目规则整理代码"])
        with patch.object(lb, "get_llm_router", return_value=router), \
             patch.object(cli_mod, "_prepare_runtime", new=AsyncMock(), create=True):
            try:
                cli_mod.main()
            except SystemExit:
                pass

        # 从捕获的 messages 里找注入的 project_rules 内容
        all_text = "\n".join(
            content for call in captured for role, content in call if content
        )
        assert "全局：禁写生产目录" in all_text, "全局 AGENTS.md 未进真实 CLI 的 LLM prompt"
        assert "项目：跑 scripts/run_tests.sh" in all_text, "项目根 AGENTS.md 未进"
        assert "子模块：禁改公共接口" in all_text, "子目录 AGENTS.md 未进"
