"""回归守卫 — 提供商"添加即能用" (千问场景, Step 4+5)

覆盖:
  1. generate_provider_plugin 生成骨架 (plugin.yaml + __init__.py), 含 register_llm_provider 调用
  2. 同名插件已存在 → 拒绝覆盖
  3. 生成后可被 discover 扫到 + 注册进 provider_registry (bridge 路径)
  4. local provider 探测门放宽: 非 qwen 模型也注册 + TTL 缓存
"""
import sys
import textwrap
from pathlib import Path

import pytest


# ── 1. 骨架生成 ─────────────────────────────────────────────────────────────

def test_generate_provider_plugin_writes_files(tmp_path):
    from cli.provider_add import generate_provider_plugin
    out = generate_provider_plugin(
        "qwen",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        env_vars="DASHSCOPE_API_KEY",
        display_name="千问",
        model_keyword="qwen",
        default_model="qwen-plus",
        target_dir=tmp_path,
    )
    assert out["name"] == "qwen"
    pdir = Path(out["path"])
    assert (pdir / "__init__.py").exists()
    assert (pdir / "plugin.yaml").exists()
    init_src = (pdir / "__init__.py").read_text(encoding="utf-8")
    # 关键: register_llm_provider 调用 + 字段值
    assert "ctx.register_llm_provider(" in init_src
    assert "name='qwen'" in init_src or 'name="qwen"' in init_src
    assert "DASHSCOPE_API_KEY" in init_src
    assert "qwen-plus" in init_src
    # plugin.yaml 可被 discover 读
    yaml_src = (pdir / "plugin.yaml").read_text(encoding="utf-8")
    assert "name: qwen" in yaml_src


def test_generate_provider_plugin_refuses_overwrite(tmp_path):
    from cli.provider_add import generate_provider_plugin
    generate_provider_plugin("dup", target_dir=tmp_path)
    second = generate_provider_plugin("dup", target_dir=tmp_path)
    assert "已存在" in second["message"]
    # 第二次不覆盖: __init__.py 内容保持第一次的
    init_src = (tmp_path / "dup" / "__init__.py").read_text(encoding="utf-8")
    assert "dup" in init_src


# ── 2. 生成后可被 discover + 注册 ─────────────────────────────────────────

def test_generated_plugin_discoverable(tmp_path):
    from cli.provider_add import generate_provider_plugin
    generate_provider_plugin("qwen_test", env_vars="QWEN_TEST_KEY", target_dir=tmp_path)
    # 用 PluginManager.discover 指向 tmp_path (monkeypatch 用户目录)
    import core.plugin_registry as pr
    old = pr._USER_PLUGINS_DIR
    try:
        pr._USER_PLUGINS_DIR = str(tmp_path)
        pm = pr.get_plugin_manager()
        pm._manifests = {}
        manifests = pm.discover(force=True)
        assert "qwen_test" in manifests
        m = manifests["qwen_test"]
        assert m.source == "user"
        assert m.name == "qwen_test"
    finally:
        pr._USER_PLUGINS_DIR = old


# ── 3. local 探测门放宽 + TTL 缓存 ─────────────────────────────────────────

def test_local_alive_probe_not_qwen_required(monkeypatch):
    """非 qwen 模型 (llama) 端点可达 → 探测 True (旧逻辑只认 qwen → False)。"""
    import json as _json
    import core.engine.providers.local as loc

    class _Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return _json.dumps({"data": [{"id": "llama3:8b"}, {"id": "mistral:7b"}]}).encode()

    monkeypatch.setattr(
        loc, "_probe_cache", {"ts": 0.0, "ok": False, "url": ""},
    )
    import urllib.request
    monkeypatch.setattr(
        urllib.request, "urlopen",
        lambda req, timeout=2.0: _Resp(),
    )
    assert loc.local_base_url_alive("http://fake:1234/v1", use_cache=False) is True
    # 缓存命中 (同 url 30s 内不重探)
    probe_count = {"n": 0}
    orig_urlopen = urllib.request.urlopen

    def _counting(req, timeout=2.0):
        probe_count["n"] += 1
        return _Resp()
    monkeypatch.setattr(urllib.request, "urlopen", _counting)
    loc._probe_cache.update(ts=__import__("time").monotonic(), ok=True, url="http://cached:1/v1")
    assert loc.local_base_url_alive("http://cached:1/v1", use_cache=True) is True
    assert probe_count["n"] == 0  # 命中缓存, 不再探


def test_local_available_uses_ttl(monkeypatch):
    """LocalOllamaProfile.available() 走 TTL 缓存 (不再每次探 2s)。"""
    import core.engine.providers.local as loc
    monkeypatch.setattr(loc, "_probe_cache", {"ts": 0.0, "ok": True, "url": loc.profile.base_url_effective()})
    import time as _t
    loc._probe_cache["ts"] = _t.monotonic()
    assert loc.profile.available() is True  # 命中缓存, 不发网络请求


def test_local_keyword_relaxed():
    """model_keyword 已从 qwen 放宽为 local (本地非 qwen 模型可路由)。"""
    import core.engine.providers.local as loc
    assert loc.profile.model_keyword == "local"
    assert loc.profile.model_passthrough is True
