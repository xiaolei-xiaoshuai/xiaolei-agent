# tests/regress/test_regress_llm_stream_watchdog.py
"""T4/T7 回归守卫 — 流式 30s 无数据看门狗 + 灰度开关 + LLM 延迟可观测

事故 2026-09-20 (百度热搜): Agnes 非流式 (force_non_stream) + 180s 总超时
→ 连接卡死只能干等满 180s, 无提前检测; 单轮最长 95.8s, 任务最坏 45 分钟。
修复:
  - T4: _accumulate_stream 每 chunk 看门狗 (XIAOLEI_STREAM_STALL_TIMEOUT, 默认 30s),
    卡死立即 abort; AGNES_FORCE_NON_STREAM=0 灰度切回 Agnes 流式 (默认行为不变)。
  - T7: 每次 LLM 调用落 data/llm_latency.jsonl + summarize_latency p50/p95/超时率,
    验收判据从猜变成看数据。
"""
import asyncio
import json
import time
from types import SimpleNamespace

import core.engine.llm_backend as lb


def _chunk(text, finish=None, reasoning=None):
    return SimpleNamespace(choices=[SimpleNamespace(
        delta=SimpleNamespace(content=text, tool_calls=None, reasoning_content=reasoning),
        finish_reason=finish)])


async def _stream(chunks, hang=False):
    for c in chunks:
        yield c
    if hang:
        await asyncio.sleep(60)  # 远超看门狗, 验证提前 abort


class TestStreamWatchdog:
    def test_stalled_stream_aborts_fast(self, monkeypatch):
        monkeypatch.setenv("XIAOLEI_STREAM_STALL_TIMEOUT", "0.2")
        st = _stream([_chunk("a")], hang=True)

        async def run():
            t0 = time.monotonic()
            try:
                await lb.GLMBackend._accumulate_stream(object(), st)
                return None, 0
            except TimeoutError as e:
                return e, time.monotonic() - t0
        err, elapsed = asyncio.run(run())
        assert err is not None and "流式卡死" in str(err)
        assert elapsed < 5, f"看门狗未在 5s 内 abort (实际 {elapsed:.1f}s)"

    def test_normal_stream_accumulates(self):
        st = _stream([_chunk("a"), _chunk("b", finish="stop")])
        content, tool_calls, finish, stream_usage = asyncio.run(
            lb.GLMBackend._accumulate_stream(object(), st))
        assert content == "ab" and finish == "stop" and not tool_calls
        assert stream_usage is None  # mock chunk 不带 usage

    def test_reasoning_fallback(self):
        st = _stream([_chunk(None, reasoning="思考中")])
        content, _, _, stream_usage = asyncio.run(
            lb.GLMBackend._accumulate_stream(object(), st, reasoning_fallback=True))
        assert content == "思考中"
        assert stream_usage is None


class TestGrayscaleSwitch:
    def test_force_non_stream_env_overridable(self):
        src = open(lb.__file__, encoding="utf-8").read()
        assert 'os.environ.get("AGNES_FORCE_NON_STREAM", "1")' in src, "T4 灰度开关丢失"
        assert 'default "1"' in src or '"1"' in src, "默认值必须保持非流式 (零行为变化)"


class TestLatencyObservability:
    def test_log_writes_jsonl(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "lat.jsonl"))
        lb.log_llm_call("ok", "agnes-3.0-flash", 1.234, prompt_chars=100)
        lb.log_llm_call("timeout", "agnes-3.0-flash", 180.0)
        lines = (tmp_path / "lat.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        d0 = json.loads(lines[0])
        assert d0["outcome"] == "ok" and d0["latency_s"] == 1.2 and d0["prompt_chars"] == 100
        assert json.loads(lines[1])["outcome"] == "timeout"

    def test_summarize_p95_and_timeout_rate(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "lat.jsonl"))
        for i in range(20):
            lb.log_llm_call("ok", "m", float(i))
        lb.log_llm_call("timeout", "m", 100.0)
        s = lb.summarize_latency()
        assert s["count"] == 21
        assert s["p50_s"] is not None and s["p95_s"] is not None
        assert abs(s["timeout_rate"] - 1 / 21) < 1e-9

    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XIAOLEI_LLM_LATENCY_LOG", str(tmp_path / "nope.jsonl"))
        s = lb.summarize_latency()
        assert s["count"] == 0 and s["p95_s"] is None

    def test_wired_into_llm_paths(self):
        src = open(lb.__file__, encoding="utf-8").read()
        assert 'log_llm_call("ok"' in src
        assert 'log_llm_call("timeout"' in src
        assert 'log_llm_call("exception"' in src
        assert 'log_llm_call("mock"' in src
