"""回归守卫: /btw 进度类插话走结构化进度档案直答 (2026-12-17 用户现场).

现场: 用户贴图, 侧栏 Q「执行得怎么样了？」→ A「主任务还在跑, 目前进行到
第 9 轮, 正在读取 /tmp/op_v3.txt ...」——只报当前一轮, 没看会话之前的历史,
像敷衍。根因: 旧直答只看最近 8 条账本(每条截断 300 字), 无工具翻历史, 提示词
还要求「1-3 句别展开」。

定案 (本守卫锁定):
  1. 进度类由确定性关键词前置识别 → progress, 零 LLM 分流开销, 不受
     XIAOLEI_BTW_EXEC 开关影响 (只读回顾, 与执不执行无关)。
  2. **直答上下文 = 完整执行流水** (2026-12-17 用户澄清: 不是开通道, 而是让 BtW
     完完全全知道跑了哪些东西、调哪些工具、有什么结果): 从账本 role="tool" 条目
     拼出逐次调用的工具名 / tool_args 参数 / content 结果原文, 非摘要。
  3. 普通直答 _answer_btw 与进度直答 _answer_progress_btw **共用**同一完整流水,
     区别只在提示词; 都是单轮无工具 router.chat, max_tokens 有界。
  4. 侧栏 _btw_fetch_answer 三分支: progress → _answer_progress_btw, 不派独立
     会话/子代理, 也不走普通直答。
"""
import asyncio
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(_REPO))

from cli.handlers import btw_handler as bh  # noqa: E402
from cli.pt_app import PTInputSession  # noqa: E402


class _FakeCli:
    session_id = "main_sid"
    user_id = "uid_1"

    def __init__(self):
        from cli.command_parser import CommandParser
        self.command_parser = CommandParser()


class _FakeRouter:
    def __init__(self, text):
        self.text = text
        self.calls = 0
        self.last_messages = None
        self.last_kwargs = None

    def is_available(self):
        return True

    async def chat(self, messages, **kw):
        self.calls += 1
        self.last_messages = messages
        self.last_kwargs = kw
        return self.text


def _patch_router(monkeypatch, router):
    import core.engine.llm_backend as lb
    monkeypatch.setattr(lb, "get_llm_router", lambda: router, raising=False)
    return router


class TestProgressDetection:
    def test_progress_hints_hit(self):
        """常见进度问法必须命中 progress (含「进度/进展」单词兜底)."""
        for q in (
            "执行得怎么样了?", "进度如何?", "现在什么进度", "进展怎么样",
            "做到哪了", "进行到哪一步", "还在跑吗", "跑完了吗", "完成了吗",
            "当前状态", "搞定了吗", "执行到哪了",
        ):
            assert bh._detect_progress_question(q), f"{q!r} 应判为进度类"

    def test_non_progress_hints_miss(self):
        """非进度问法不得误命中 (尤其「怎么样」类天气问句)."""
        for q in (
            "查找 GitHub 热搜", "明天天气怎么样?", "x?", "短问题", "帮我写个脚本",
            "解释一下这段代码", "查找热搜",
        ):
            assert not bh._detect_progress_question(q), f"{q!r} 不应判为进度类"

    def test_triage_progress_even_when_exec_off(self, monkeypatch):
        """进度前置识别不受 XIAOLEI_BTW_EXEC 开关影响, 且不调分流 LLM."""
        router = _FakeRouter('{"mode": "execute", "task": "不该被用到"}')
        _patch_router(monkeypatch, router)
        monkeypatch.setenv("XIAOLEI_BTW_EXEC", "0")
        verdict = asyncio.run(bh._triage_btw(_FakeCli(), "执行得怎么样了?"))
        assert verdict == {"mode": "progress"}
        assert router.calls == 0, "进度类零 LLM 分流开销"


class TestExecutionTranscript:
    def _isolate(self, monkeypatch, run_dir, entries=None):
        import core.memory.run_state as rs
        import core.memory.conversation_ledger as ledger
        monkeypatch.setattr(rs, "run_dir", lambda sid: run_dir)
        monkeypatch.setattr(ledger, "recent", lambda *a, **kw: list(entries or []))

    def test_reads_run_artifacts(self, monkeypatch, tmp_path):
        """完整流水含原任务/进度快照/完成标记 (来自 runs/<sid>/ 磁盘痕迹)."""
        rdir = tmp_path / "run"
        rdir.mkdir()
        (rdir / "task.md").write_text("原任务: 搜索百度热搜并写报告", encoding="utf-8")
        (rdir / "notes.md").write_text(
            "# 进度快照\n- 轮次: 9/16\n- 工具: 成功 7 / 失败 0\n- 已写文件: a.md",
            encoding="utf-8",
        )
        (rdir / "done").write_text("", encoding="utf-8")
        self._isolate(monkeypatch, rdir)

        ctx = bh._execution_transcript(_FakeCli())
        assert "【原任务】" in ctx and "搜索百度热搜" in ctx
        assert "【进度快照】" in ctx and "轮次: 9/16" in ctx
        assert "【完成标记】" in ctx

    def test_full_tool_calls_with_params_and_results(self, monkeypatch, tmp_path):
        """核心: 逐次调用含工具名 + 参数 + 结果原文 (非摘要, 用户要看的东西全在)."""
        rdir = tmp_path / "run"
        rdir.mkdir()
        entries = [
            {"role": "tool", "tool": "execute_shell", "tool_success": True,
             "tool_args": "command=ls -la /tmp",
             "content": "[command=ls -la /tmp → ✅ {'result': ... total 16 drwxr-xr-x ...}]"},
            {"role": "tool", "tool": "read_file", "tool_success": False,
             "tool_args": "path=/tmp/missing.txt",
             "content": "文件不存在: No such file or directory"},
        ]
        self._isolate(monkeypatch, rdir, entries)

        ctx = bh._execution_transcript(_FakeCli())
        assert "【本次会话完整工具流水" in ctx and "共 2 次调用" in ctx
        assert "execute_shell" in ctx and "command=ls -la /tmp" in ctx
        assert "成功" in ctx and "total 16" in ctx, "结果原文应带出, 不是摘要"
        assert "read_file" in ctx and "失败" in ctx and "文件不存在" in ctx
        assert "结构化" not in ctx, "不再是 structured_state 摘要块"

    def test_no_calls_falls_back_to_dialog(self, monkeypatch, tmp_path):
        """无工具流水时退到对话条目, 至少让模型知道会话在聊什么."""
        rdir = tmp_path / "run"
        rdir.mkdir()
        self._isolate(monkeypatch, rdir, [{"role": "user", "content": "你好啊"}])
        ctx = bh._execution_transcript(_FakeCli())
        assert "【最近对话记录】" in ctx and "你好啊" in ctx

    def test_no_runs_dir_graceful(self, monkeypatch, tmp_path):
        """无 runs 目录也不抛, 返回兜底串 (旁路插话不许拖垮侧栏)."""
        self._isolate(monkeypatch, tmp_path / "nonexistent")
        ctx = bh._execution_transcript(_FakeCli())
        assert "暂无执行流水" in ctx


class TestProgressAnswer:
    def test_progress_single_shot_with_full_transcript(self, monkeypatch, tmp_path):
        """progress 直答: 单轮 router.chat, max_tokens 有界, 上下文带完整流水."""
        rdir = tmp_path / "run"
        rdir.mkdir()
        (rdir / "task.md").write_text("原任务: 写一份报告", encoding="utf-8")
        (rdir / "notes.md").write_text("# 进度快照\n- 轮次: 3/10\n- 已写文件: a.md", encoding="utf-8")
        from core.memory import conversation_ledger as ledger
        monkeypatch.setattr(ledger, "recent", lambda *a, **kw: [
            {"role": "tool", "tool": "write_file", "tool_success": True,
             "tool_args": "path=a.md", "content": "写入成功 a.md 全文..."},
        ])
        import core.memory.run_state as rs
        monkeypatch.setattr(rs, "run_dir", lambda sid: rdir)

        router = _FakeRouter("任务要写报告，已完成3轮，写入 a.md 成功，接下来收尾。")
        _patch_router(monkeypatch, router)
        out = asyncio.run(bh._answer_progress_btw(_FakeCli(), "执行得怎么样了?"))
        assert router.calls == 1, "必须单轮"
        assert "写报告" in out
        assert router.last_kwargs.get("max_tokens") == 600
        user_msg = router.last_messages[-1]["content"]
        assert "本次会话执行流水" in user_msg
        assert "write_file" in user_msg and "path=a.md" in user_msg and "写入成功" in user_msg

    def test_plain_answer_also_uses_full_transcript(self, monkeypatch, tmp_path):
        """核心改动: 普通直答 _answer_btw 也必须拿到完整工具流水 (非摘要)."""
        import core.memory.run_state as rs
        from core.memory import conversation_ledger as ledger
        rdir = tmp_path / "run"
        rdir.mkdir()
        monkeypatch.setattr(rs, "run_dir", lambda sid: rdir)
        monkeypatch.setattr(ledger, "recent", lambda *a, **kw: [
            {"role": "tool", "tool": "execute_shell", "tool_success": True,
             "tool_args": "command=pwd", "content": "[command=pwd → ✅ /Volumes/agent]"},
        ])
        router = _FakeRouter("刚跑了 execute_shell pwd，结果 /Volumes/agent。")
        _patch_router(monkeypatch, router)
        out = asyncio.run(bh._answer_btw(_FakeCli(), "刚才跑了什么?"))
        assert "pwd" in out
        user_msg = router.last_messages[-1]["content"]
        assert "本次会话执行流水" in user_msg
        assert "execute_shell" in user_msg and "command=pwd" in user_msg and "/Volumes/agent" in user_msg

    def test_prompt_reviews_whole_journey(self):
        """提示词必须要求回顾整个历程, 不许只报最近一轮, 且明说无工具."""
        p = bh._BTW_PROGRESS_SYSTEM
        assert "整个历程" in p and "不要只复述" in p
        assert "你没有任何工具" in p


class TestSidebarProgressBranch:
    def _sess(self):
        return PTInputSession(_FakeCli(), persistent=True)

    def test_fetch_answer_progress_branch(self, monkeypatch):
        """progress 分支: 只走 _answer_progress_btw, 不派独立会话/普通直答."""
        calls = []

        async def _triage(cli, q):
            calls.append("triage")
            return {"mode": "progress"}

        async def _prog(cli, q):
            calls.append("progress")
            return "进度回顾结论"

        async def _answer(cli, q):
            calls.append("answer")
            return "不应走普通直答"

        async def _exec(cli, q, t):
            calls.append("exec")
            return "不应执行"

        monkeypatch.setattr(bh, "_triage_btw", _triage)
        monkeypatch.setattr(bh, "_answer_progress_btw", _prog)
        monkeypatch.setattr(bh, "_answer_btw", _answer)
        monkeypatch.setattr(bh, "_execute_btw", _exec)
        s = self._sess()
        s.toggle_btw_sidebar("执行得怎么样了?")
        asyncio.run(s._btw_fetch_answer("执行得怎么样了?"))
        assert calls == ["triage", "progress"], "progress 分支不得走普通直答或执行"
        assert s._btw_a == "进度回顾结论"
