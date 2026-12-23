"""回归守卫 (2026-12-01 用户拍板: /switch 压缩「不是用大模型压缩的」→ 升级为 LLM 级)

根因 (用户现场反馈): 12-01 升级的 OpenCode 式 checkpoint 分节还是**确定性拼接**
(_checkpoint_summary 硬编码四节), 不是 OpenCode compaction.ts 里 LLM 生成结构化
摘要的同款语义。用户要的是: checkpoint 摘要本身由大模型浓缩 (LLM 主), 确定性模板
只当兜底 (LLM 失败/无 router/超时/红线泄漏时回落), 对齐 spawn._llm_handoff_v2 的
「LLM 主 + 机械兜底」先例。

本文件锁 (cli/handlers/session_handler.py):
  L1 LLM 级接通: auto (默认) 下 checkpoint 走 _llm_checkpoint_summary;
     seam 返回合法 LLM 摘要时, 回灌 chat_history 用的就是它 (不再恒为确定性模板)。
  L2 兜底语义: LLM 级返回 None (无 router/超时/缺分节 NUDGE 后仍缺) → 确定性
     _checkpoint_summary 兜底, 回灌结果与 LLM 引入前同构 (四节 + 最近 2 条人话)。
  L3 回滚门: XIAOLEI_SWITCH_COMPRESS_LLM=off (或 llm_mode="off") → 不发起 LLM 调用,
     纯确定性 (与 12-01 之前行为一致); env 默认 auto。
  L4 防劫持红线 (goal_store 包含匹配钥匙): LLM 输出若逐字回带被丢弃历史的
     ≥50 字段落 (_llm_output_leaks_old_text 命中) → 判失败回落确定性;
     空输出同样判泄漏; ≤40 字任务标签正常引用不误杀 (窗宽 50 > 标签长 40)。
  L5 NUDGE (OpenCode 同款): LLM 首次输出缺 "###" 分节 → 带补指令重试一次;
     重试仍缺 → None (回落确定性)。
  L6 红线端到端: 无论 LLM 级出什么, 压缩后 chat_history 里绝不出现旧任务全文。
  L7 明示文案: _compression_note 点名「LLM 浓缩分节摘要, 失败自动回落确定性版」。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import cli.handlers.session_handler as sh


# ── 公共 fixture ─────────────────────────────────────────────────────────────────

def _long_hist(n_user: int = 3, user_prefix: str = "u") -> list:
    """构造双闸必命中的长历史 (总量 ≥400 字 且 条数 >3): 前文 3 条 + 尾部 2 条。"""
    hist = []
    for i in range(n_user):
        hist.append({"role": "user", "content": f"{user_prefix}{i}-" + "x" * 150})
        hist.append({"role": "assistant", "content": f"a{i}-" + "y" * 150})
    # 尾部 2 条 (会被原样保留)
    hist.append({"role": "user", "content": "TAIL-USER-" + "z" * 100})
    hist.append({"role": "assistant", "content": "TAIL-ASSIST-" + "w" * 100})
    return hist


class _FakeRouter:
    """假 LLM router: chat 按调用序吐预设文本 (async, 对齐 LLMRouter.chat 签名)。"""

    def __init__(self, replies, *, available: bool = True, sleep: float = 0.0):
        self.replies = list(replies)
        self.calls = 0
        self._available = available
        self._sleep = sleep

    def is_available(self) -> bool:
        return self._available

    async def chat(self, messages, *, temperature=0, max_tokens=700):
        self.calls += 1
        if self._sleep:
            await asyncio.sleep(self._sleep)
        idx = min(self.calls - 1, len(self.replies) - 1)
        return self.replies[idx]


def _patch_router(monkeypatch, router):
    from core.engine import llm_backend
    monkeypatch.setattr(llm_backend, "get_llm_router", lambda: router)


# ── L1 LLM 级接通 ───────────────────────────────────────────────────────────────

class TestLlmTierUsed:

    def test_llm_checkpoint_wins_over_deterministic(self, monkeypatch):
        """auto (env 默认) 下 seam 返回合法 LLM 摘要 → 回灌用它, 不再是确定性模板。"""
        monkeypatch.delenv("XIAOLEI_SWITCH_COMPRESS_LLM", raising=False)
        llm_text = (
            "## 之前的会话 checkpoint（已压缩）\n### 目标\n- 上次任务: 写 hello_dag "
            "(已完成)\n### 工作进度\n- 任务已完成, hello_dag_monitor.py 已落盘。\n"
            "### 下一步\n- (无)\n### 重要上下文\n- 交付物在桌面; 旧账 search_history 可查。"
        )
        monkeypatch.setattr(sh, "_llm_checkpoint_summary", lambda d, s, t, **kw: llm_text)
        out = sh._compress_switched_session_history(_long_hist(), status="complete", task="写 hello_dag")
        assert out[0]["content"] == llm_text, "LLM 级成功时应原样进回灌"
        assert out[0]["role"] == "assistant"
        # 尾部 2 条仍原样保留
        joined = "".join(m["content"] for m in out)
        assert "TAIL-USER-" in joined and "TAIL-ASSIST-" in joined

    def test_llm_tier_receives_dropped_msgs_only(self, monkeypatch):
        """LLM 只吃被丢弃的历史 (尾部 2 条不进摘要 prompt — 它们原样注入)。"""
        seen = {}

        def _spy(dropped, state, label, **kw):
            seen["dropped"] = dropped
            return "### 目标\n- LLM 摘要"

        monkeypatch.setattr(sh, "_llm_checkpoint_summary", _spy)
        hist = _long_hist()
        sh._compress_switched_session_history(hist, status="active", task="t")
        dropped = seen["dropped"]
        assert [m["content"] for m in dropped] == [m["content"] for m in hist[:-2]], \
            "喂 LLM 的必须是除尾部 2 条外的被丢弃人话"
        assert all(m["content"].startswith("TAIL") is False for m in dropped)


# ── L2 兜底语义 ─────────────────────────────────────────────────────────────────

class TestDeterministicFallback:

    def test_llm_none_falls_back_to_deterministic(self, monkeypatch):
        monkeypatch.setattr(sh, "_llm_checkpoint_summary", lambda *a, **kw: None)
        out = sh._compress_switched_session_history(_long_hist(), status="active", task="t")
        c = out[0]["content"]
        # 确定性模板四节仍在 (LLM 引入前同构)
        for sec in ("## 之前的会话 checkpoint", "### 目标", "### 工作进度", "### 下一步", "### 重要上下文"):
            assert sec in c, f"确定性兜底缺分节: {sec}"
        assert "search_history" in c

    def test_short_history_still_passthrough(self, monkeypatch):
        """短历史不走 checkpoint 也不走 LLM (双闸门槛先于一切)。"""
        called = {}

        def _spy(*a, **kw):
            called["yes"] = True
            return "### 目标"

        monkeypatch.setattr(sh, "_llm_checkpoint_summary", _spy)
        short = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
        out = sh._compress_switched_session_history(short, status="active")
        assert out == [dict(m) for m in short]
        assert "yes" not in called


# ── L3 回滚门 ───────────────────────────────────────────────────────────────────

class TestEnvGate:

    def test_llm_mode_off_never_calls_llm(self, monkeypatch):
        called = {}

        def _spy(*a, **kw):
            called["yes"] = True
            return "### 目标"

        monkeypatch.setattr(sh, "_llm_checkpoint_summary", _spy)
        out = sh._compress_switched_session_history(
            _long_hist(), status="active", task="t", llm_mode="off")
        assert "yes" not in called, "off 模式必须不发起 LLM 调用"
        assert "### 目标" in out[0]["content"] and "search_history" in out[0]["content"]

    def test_env_off_rolls_back(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_SWITCH_COMPRESS_LLM", "off")
        called = {}

        def _spy(*a, **kw):
            called["yes"] = True
            return "### 目标"

        monkeypatch.setattr(sh, "_llm_checkpoint_summary", _spy)
        out = sh._compress_switched_session_history(_long_hist(), status="active", task="t")
        assert "yes" not in called, "XIAOLEI_SWITCH_COMPRESS_LLM=off 必须纯确定性 (回滚旧行为)"
        assert "search_history" in out[0]["content"]

    @pytest.mark.parametrize("val", ["", "auto", "1", "on", "true", "yes", "llm", "AUTO"])
    def test_env_auto_variants_call_llm(self, monkeypatch, val):
        if val == "":
            monkeypatch.delenv("XIAOLEI_SWITCH_COMPRESS_LLM", raising=False)
        else:
            monkeypatch.setenv("XIAOLEI_SWITCH_COMPRESS_LLM", val)
        called = {}

        def _spy(*a, **kw):
            called["yes"] = True
            return "### 目标"

        monkeypatch.setattr(sh, "_llm_checkpoint_summary", _spy)
        sh._compress_switched_session_history(_long_hist(), status="active", task="t")
        assert "yes" in called, f"env={val!r} 应走 auto (LLM 级)"

    def test_mode_parser(self, monkeypatch):
        for off in ("off", "0", "no", "false", "DETERMINISTIC"):
            monkeypatch.setenv("XIAOLEI_SWITCH_COMPRESS_LLM", off)
            assert sh._switch_compress_llm_mode() == "off", off
        monkeypatch.delenv("XIAOLEI_SWITCH_COMPRESS_LLM", raising=False)
        assert sh._switch_compress_llm_mode() == "auto"


# ── L4 防劫持红线 ──────────────────────────────────────────────────────────────

class TestLeakRedLine:

    def test_50char_verbatim_chunk_flagged(self):
        dropped = [{"role": "user", "content": "OLDTASK " + "k" * 80}]
        leaky = "### 目标\n- 摘要: " + "OLDTASK " + "k" * 80  # 整段逐字回带
        assert sh._llm_output_leaks_old_text(leaky, dropped) is True

    def test_40char_label_quote_not_flagged(self):
        """40 字任务标签 < 50 字窗宽 — 正常引用标签不误杀 (红线设计边界)。"""
        label = "L" * 40
        dropped = [{"role": "user", "content": label}]
        ok = f"### 目标\n- 上次任务: {label} (已完成)"
        assert sh._llm_output_leaks_old_text(ok, dropped) is False

    def test_empty_output_counts_as_leak(self):
        """空/纯空白输出按泄漏处理 (走确定性兜底)。"""
        assert sh._llm_output_leaks_old_text("   ", [
            {"role": "user", "content": "a" * 60}]) is True
        assert sh._llm_output_leaks_old_text("", []) is True

    def test_short_source_msgs_skipped(self):
        """<50 字的源消息构不成窗口 — 不误杀。"""
        dropped = [{"role": "user", "content": "短任务"}]
        assert sh._llm_output_leaks_old_text("### 目标\n- 短任务 (已完成)", dropped) is False


class TestSeamRejectsLeakingOutput:

    def test_seam_rejects_verbatim_leak(self, monkeypatch):
        """端到端: 真 seam (假 router) 吐逐字回带的 checkpoint → None (回落确定性)。"""
        old_task = "请帮我写一个桌面 DAG 监控页面 " + "q" * 80
        router = _FakeRouter([
            "### 目标\n- 摘要 " + old_task,  # 逐字回带被丢弃历史
        ])
        _patch_router(monkeypatch, router)
        hist = [{"role": "user", "content": old_task}] + _long_hist()
        out = sh._llm_checkpoint_summary(hist[:-2], "未完成", "写页面")
        assert out is None, "LLM 回带旧会话逐字段落必须判失败 (防 goal_store 劫持)"

    def test_seam_returns_clean_llm_text(self, monkeypatch):
        router = _FakeRouter([
            "## 之前的会话 checkpoint（已压缩）\n### 目标\n- 上次任务: 写页面 (未完成)\n"
            "### 工作进度\n- 写了一半, 卡在样式\n### 下一步\n- 继续/接着上次\n"
            "### 重要上下文\n- (无)",
        ])
        _patch_router(monkeypatch, router)
        hist = [{"role": "user", "content": "请帮我写一个桌面页面 " + "q" * 80}] + _long_hist()
        out = sh._llm_checkpoint_summary(hist[:-2], "未完成", "写页面")
        assert out and "### 工作进度" in out

    def test_seam_unavailable_router_returns_none(self, monkeypatch):
        _patch_router(monkeypatch, _FakeRouter([""], available=False))
        assert sh._llm_checkpoint_summary([{"role": "user", "content": "a" * 80}],
                                          "未完成", "t") is None

    def test_seam_timeout_falls_back(self, monkeypatch):
        """LLM 超 20s (这里显式 timeout=0.2) → 超时异常被吞 → None (确定性兜底)。"""
        router = _FakeRouter(["### 目标\n- 慢摘要"], sleep=10.0)
        _patch_router(monkeypatch, router)
        out = sh._llm_checkpoint_summary(
            [{"role": "user", "content": "b" * 80}], "未完成", "t", timeout=0.2)
        assert out is None


# ── L5 NUDGE ────────────────────────────────────────────────────────────────────

class TestNudgeRetry:

    def test_missing_sections_nudged_once(self, monkeypatch):
        """首次缺 "###" → 带补指令重试; 重试命中 → 用重试结果。"""
        router = _FakeRouter(["没有分节的散文摘要", "### 目标\n- 有分节了"])
        _patch_router(monkeypatch, router)
        out = sh._llm_checkpoint_summary([{"role": "user", "content": "c" * 80}],
                                         "未完成", "t")
        assert out == "### 目标\n- 有分节了"
        assert router.calls == 2

    def test_nudge_still_missing_falls_back(self, monkeypatch):
        router = _FakeRouter(["散文", "还是散文"])
        _patch_router(monkeypatch, router)
        assert sh._llm_checkpoint_summary([{"role": "user", "content": "c" * 80}],
                                          "未完成", "t") is None
        assert router.calls == 2, "NUDGE 只重试一次, 不许循环"

    def test_nudge_instruction_in_second_call(self, monkeypatch):
        """NUDGE 指令必须真的发给 LLM (不是静默重试)。"""
        captured = []

        class _Cap(_FakeRouter):
            async def chat(self, messages, *, temperature=0, max_tokens=700):
                captured.append(messages[0]["content"])
                return await super().chat(messages, temperature=temperature,
                                           max_tokens=max_tokens)

        cap = _Cap(["散文", "### 目标\n- ok"])
        _patch_router(monkeypatch, cap)
        sh._llm_checkpoint_summary([{"role": "user", "content": "c" * 80}], "未完成", "t")
        assert len(captured) == 2
        assert "分节" in captured[1] and "###" in captured[1], "第二次调用要带 NUDGE 指令"


# ── L6 红线端到端 ──────────────────────────────────────────────────────────────

class TestHijackRedLineEndToEnd:

    def test_old_task_fulltext_never_in_chat_history(self, monkeypatch):
        """无论 LLM 级出什么, 旧任务全文 (≥50 字段落) 绝不出现在回灌的 chat_history 里。"""
        monkeypatch.delenv("XIAOLEI_SWITCH_COMPRESS_LLM", raising=False)
        old_task = "在桌面上写一个GitHub的热搜报告吧。使用github-mcp这个工具" + "v" * 120
        hist = [{"role": "user", "content": old_task}] + _long_hist()
        # LLM 级吐一个「合法但提到任务标签」的 checkpoint
        monkeypatch.setattr(
            sh, "_llm_checkpoint_summary",
            lambda d, s, t, **kw: "### 目标\n- 上次任务: 写热搜报告 (未完成)\n### 下一步\n- 继续")
        out = sh._compress_switched_session_history(hist, status="active", task=old_task[:40])
        joined = "".join(m["content"] for m in out)
        assert old_task not in joined, "旧任务全文必须不在 chat_history (goal_store 钥匙已拔)"
        assert "v" * 120 not in joined

    def test_completed_state_llm_tier_gets_state(self, monkeypatch):
        seen = {}

        def _spy(dropped, state, label, **kw):
            seen["state"] = state
            seen["label"] = label
            return "### 目标"

        monkeypatch.setattr(sh, "_llm_checkpoint_summary", _spy)
        sh._compress_switched_session_history(_long_hist(), status="completed", task="做网页")
        assert seen["state"] == "已完成"
        assert seen["label"] == "做网页"


# ── L7 明示文案 ────────────────────────────────────────────────────────────────

class TestNoteWording:

    def test_note_mentions_llm_tier(self):
        note = sh._compression_note(_long_hist(), status="active")
        assert note is not None
        assert "LLM 浓缩" in note, "提示应点名 LLM 级 (新口径): %r" % note
        assert "回落" in note, "提示应说明失败自动回落确定性版: %r" % note
        assert "checkpoint" in note and "search_history" in note

    def test_short_history_still_no_note(self):
        assert sh._compression_note([{"role": "user", "content": "hi"}], status="active") is None
