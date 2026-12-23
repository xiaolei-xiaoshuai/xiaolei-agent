"""bonsai 本地 llama-server fork 档案回归测试 (镜像 local 档案测试契约)

背景 (2026-10-06): Ternary-Bonsai-2-27B-PQ2_0.gguf 是三元量化 MoE, 只有
~/Bonsai-demo 的 fork 二进制能正确加载 (LM Studio/原版 llama.cpp 都不行)。
fork 以 OpenAI 兼容端点跑在 127.0.0.1:8080/v1, 档案在
core/engine/providers/bonsai/__init__.py。

测试契约 (同 test_regress_provider_add_skeleton.py 的 local 段):
  1. 探测函数解析两种 /models 响应格式:
     - llama.cpp fork 原生: {"models":[{"name":...,"model":...}]}
     - OpenAI 兼容:        {"data":[{"id":...}]}
     (2026-10-06 修复: 旧探测只认 data 键 → fork 活着也判 False → 档案永不注册)
  2. 探测失败 (端点没起/无模型) → False; TTL 缓存防反复探。
  3. 档案字段: model_keyword="bonsai" + model_passthrough=False
     (防 2026-10-01 local 回归同型污染: 抢走 "/" slug 路由)。
  4. build_extra_body: BONSAI_THINKING_BUDGET 数字 → 注入 thinking_budget_tokens;
     非数字/空 → 不注入。
  5. 测试宇宙 hermetic: conftest 设 BONSAI_SERVER_DISABLED=1 →
     全局注册表无 bonsai (哪怕 8080 fork 活着)。
  6. 路由: 显式注册后 "ternary-bonsai-27b" / 含 "bonsai" 模型名命中;
     slash slug (deepseek/...) 不被抢 (passthrough=False) → 落 None。
"""
import json
import urllib.request

import pytest

import core.engine.provider_registry as pr
import core.engine.providers.bonsai as b


# ── fixture: 注册表隔离 (本文件测试会显式 register, 结束还原) ──

@pytest.fixture
def _isolated_registry():
    reg = pr._registry
    snap = (dict(reg._profiles), list(reg._order), dict(reg._aliases))
    yield reg
    reg._profiles, reg._order, reg._aliases = snap


# ── 1. 探测函数: 两种 /models 响应格式 ─────────────────────────────

class _Resp:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return json.dumps(self._body).encode()


def test_probe_parses_fork_native_models_format(monkeypatch):
    """fork 原生 {"models":[...]} 格式 (2026-10-06 修复点)。"""
    monkeypatch.setattr(b, "_probe_cache", {"ts": 0.0, "ok": False, "url": ""})
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=2.0: _Resp(
                            {"models": [{"name": "Ternary-Bonsai-2-27B-PQ2_0.gguf"}]}))
    assert b.bonsai_server_alive("http://fake:8080/v1", use_cache=False) is True


def test_probe_parses_openai_data_format(monkeypatch):
    """OpenAI 兼容 {"data":[...]} 格式 (兼容标准 llama-server)。"""
    monkeypatch.setattr(b, "_probe_cache", {"ts": 0.0, "ok": False, "url": ""})
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=2.0: _Resp(
                            {"data": [{"id": "ternary-bonsai-27b"}]}))
    assert b.bonsai_server_alive("http://fake2:8080/v1", use_cache=False) is True


def test_probe_unreachable_returns_false(monkeypatch):
    """端点没起 (CI/多数环境) → False, 档案不注册 (零全局影响)。"""
    def _boom(req, timeout=2.0):
        raise ConnectionRefusedError("no fork here")
    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    monkeypatch.setattr(b, "_probe_cache", {"ts": 0.0, "ok": False, "url": ""})
    assert b.bonsai_server_alive("http://dead:9999/v1", use_cache=False) is False
    # 失败也缓存 (同 url 30s 内不重探)
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=2.0: _Resp({"models": []}))
    assert b.bonsai_server_alive("http://dead:9999/v1", use_cache=True) is False


def test_probe_empty_models_returns_false(monkeypatch):
    """端点活着但没加载模型 → False。"""
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=2.0: _Resp({"models": []}))
    monkeypatch.setattr(b, "_probe_cache", {"ts": 0.0, "ok": False, "url": ""})
    assert b.bonsai_server_alive("http://empty:8080/v1", use_cache=False) is False


def test_probe_ttl_cache(monkeypatch):
    """TTL 缓存: 同 url 30s 内复用, 不重探 (同 local 契约)。"""
    import time
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=2.0: _Resp({"models": [{"name": "x"}]}))
    monkeypatch.setattr(b, "_probe_cache", {"ts": 0.0, "ok": False, "url": ""})
    assert b.bonsai_server_alive("http://ttl:8080/v1", use_cache=False) is True
    b._probe_cache.update(ts=time.monotonic(), ok=True, url="http://ttl:8080/v1")
    probe_count = {"n": 0}
    orig = urllib.request.urlopen

    def _counting(req, timeout=2.0):
        probe_count["n"] += 1
        return _Resp({"models": [{"name": "x"}]})
    monkeypatch.setattr(urllib.request, "urlopen", _counting)
    assert b.bonsai_server_alive("http://ttl:8080/v1", use_cache=True) is True
    assert probe_count["n"] == 0


def test_available_uses_ttl(monkeypatch):
    """Profile.available() 命中缓存不发网络 (同 local_available_uses_ttl)。"""
    import time
    monkeypatch.setattr(b, "_probe_cache",
                        {"ts": time.monotonic(), "ok": True,
                         "url": b.profile.base_url_effective()})
    assert b.profile.available() is True


# ── 2. 档案字段: 路由防污染不变量 ──────────────────────────────────

def test_profile_fields_no_passthrough_pollution():
    """model_passthrough=False + keyword "bonsai": 绝不承接 "/" slug
    (2026-10-01 local 回归同型污染防护 — 防抢 openrouter/deepseek slug)。"""
    p = b.profile
    assert p.name == "bonsai"
    assert p.model_keyword == "bonsai"
    assert p.model_passthrough is False
    assert p.fallback_default is False       # 仅关键字可达, 不做默认兜底
    assert p.force_non_stream is True        # 思考型模型非流式更稳
    assert p.reasoning_fallback is True      # content 空 → reasoning_content 兜底
    assert p.default_model == "ternary-bonsai-27b"
    assert "/" not in p.default_model        # 短名不触发 slug 规则
    assert p.supports_vision is True         # mmproj 已挂载


# ── 3. build_extra_body: 思考预算注入契约 ──────────────────────────

def test_extra_body_budget_injection(monkeypatch):
    monkeypatch.setenv("BONSAI_THINKING_BUDGET", "512")
    assert b.profile.build_extra_body() == {"thinking_budget_tokens": 512}

def test_extra_body_non_numeric_not_injected(monkeypatch):
    monkeypatch.setenv("BONSAI_THINKING_BUDGET", "abc")
    assert b.profile.build_extra_body() == {}

def test_extra_body_empty_not_injected(monkeypatch):
    monkeypatch.delenv("BONSAI_THINKING_BUDGET", raising=False)
    assert b.profile.build_extra_body() == {}


# ── 4. hermetic 隔离: 测试宇宙永不自动注册 ─────────────────────────

def test_hermetic_disabled_blocks_registration(_isolated_registry):
    """conftest 设 BONSAI_SERVER_DISABLED=1 → 即使 8080 fork 活着也不注册
    (测试宇宙不变量 — 本进程 os.environ 里该标志确实存在)。"""
    import os
    assert os.environ.get("BONSAI_SERVER_DISABLED") == "1"
    # 本文件未显式 register → 全局注册表无 bonsai
    assert pr.get_profile("bonsai") is None


# ── 5. 路由语义 (显式注册后) ───────────────────────────────────────

def test_route_bonsai_keyword_hits(_isolated_registry, monkeypatch):
    monkeypatch.setattr(b.profile, "available", lambda: True)
    pr.register_provider(b.profile)
    assert pr.route("ternary-bonsai-27b").name == "bonsai"
    assert pr.route("my-bonsai-custom").name == "bonsai"   # keyword 子串命中
    assert pr.route("Ternary-Bonsai-2-27B-PQ2_0.gguf").name == "bonsai"  # GGUF 路径片段

def test_route_bonsai_does_not_steal_slugs(_isolated_registry, monkeypatch):
    """passthrough=False → slash slug 不被抢 (规则 0 只给 passthrough 档案)。
    注册表里只有 bonsai 一个可用档案时, slug 模型名 → 全链落 None。"""
    monkeypatch.setattr(b.profile, "available", lambda: True)
    pr.register_provider(b.profile)
    assert pr.route("deepseek/deepseek-v4-flash") is None
    assert pr.route("openrouter/gpt-x") is None

def test_route_bonsai_unavailable_skipped(_isolated_registry, monkeypatch):
    """档案不可用 (端点没起) → 路由链跳过它, 不命中。"""
    monkeypatch.setattr(b.profile, "available", lambda: False)
    pr.register_provider(b.profile)
    assert pr.route("ternary-bonsai-27b") is None

def test_create_client_placeholder_key(monkeypatch):
    """fork 不校验 key; 占位 key 让 AsyncOpenAI 构造通过 (同 local "ollama" 模式)。"""
    client = b.profile.create_client(base_url="http://127.0.0.1:8080/v1")
    assert client is not None


# ── 7. prepare_messages: 末尾连续 assistant 合并 (fork 400 防护) ────
# fork 的 OpenAI 校验: 消息列表末尾不得有 ≥2 条连续 assistant
# (400 "Cannot have 2 or more assistant messages at the end of the list",
#  2026-10-06 cli.py 实链 400 复现 → 本档案 prepare_messages 合并尾部)。

def test_prepare_messages_merges_trailing_assistants():
    """末尾 2 条连续 assistant (空 content + 真实回复) → 合并成 1 条, 内容不丢。"""
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": ""},
        {"role": "assistant", "content": "hello"},
    ]
    out = b.profile.prepare_messages(msgs)
    assert [m["role"] for m in out] == ["system", "user", "assistant"]
    assert out[-1]["content"] == "hello"          # 空 content 的被丢, 真内容保留
    # 入参不被 mutate (返回拷贝)
    assert len(msgs) == 4


def test_prepare_messages_merges_three_trailing_assistants():
    """末尾 3 条连续 assistant → 逐对合并到只剩 1 条; content 换行拼接。"""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a1"},
        {"role": "assistant", "content": "a2"},
        {"role": "assistant", "content": "a3"},
    ]
    out = b.profile.prepare_messages(msgs)
    assert [m["role"] for m in out] == ["user", "assistant"]
    assert out[-1]["content"] == "a1\n\na2\n\na3"


def test_prepare_messages_keeps_midlist_assistant_tool_interleave():
    """中部的 assistant+tool+assistant 是工具往返正常交织 — 不合并, 顺序保留。"""
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "assistant", "content": "thinking", "tool_calls": [
            {"id": "1", "type": "function",
             "function": {"name": "ls", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "1", "content": "ok"},
        {"role": "assistant", "content": "done"},
    ]
    out = b.profile.prepare_messages(msgs)
    assert [m["role"] for m in out] == ["system", "assistant", "tool", "assistant"]
    assert out[1]["tool_calls"][0]["function"]["name"] == "ls"


def test_prepare_messages_preserves_merged_tool_calls():
    """尾部合并时 tool_calls 追加保留 (不静默丢工具调用)。"""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "1", "type": "function",
                         "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "assistant", "content": "ans"},
    ]
    out = b.profile.prepare_messages(msgs)
    assert len(out) == 2
    assert out[-1]["content"] == "ans"
    assert out[-1]["tool_calls"][0]["id"] == "1"


def test_prepare_messages_hoists_system_to_front():
    """system 被 ReAct 顶到非首位 → 归一化回最前 (fork Jinja 500 防护)。"""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "system", "content": "SYS"},
        {"role": "assistant", "content": "a"},
    ]
    out = b.profile.prepare_messages(msgs)
    assert out[0]["role"] == "system"
    assert out[0]["content"] == "SYS"
    assert [m["role"] for m in out[1:]] == ["user", "assistant"]
    # 入参不被 mutate
    assert msgs[0]["role"] == "user"


def test_prepare_messages_merges_multiple_systems():
    """多条 system (历史注入) → 合并成一条居首, content 换行拼接。"""
    msgs = [
        {"role": "system", "content": "S1"},
        {"role": "user", "content": "q"},
        {"role": "system", "content": "S2"},
    ]
    out = b.profile.prepare_messages(msgs)
    assert [m["role"] for m in out] == ["system", "user"]
    assert out[0]["content"] == "S1\n\nS2"


def test_prepare_messages_no_system_passthrough():
    """无 system → 原样 (只合并尾部 assistant, 顺序保留)。"""
    msgs = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a1"},
        {"role": "assistant", "content": "a2"},
    ]
    out = b.profile.prepare_messages(msgs)
    assert [m["role"] for m in out] == ["user", "assistant"]
    assert out[-1]["content"] == "a1\n\na2"


