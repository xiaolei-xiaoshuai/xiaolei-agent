"""bonsai 本地模型懒加载守卫 — 初始化路径禁止触发模型加载等待

根因 (2026-10-07 用户报告"看着卡死"): bonsai 档案的 create_client 内联同步调用
_ensure_bonsai_server(...) (阻塞轮询本地 llama-server fork 最长 420s), 而
LLMRouter._build_clients 在进程初始化时对每个 available 档案都调 create_client
→ 每次启动最多卡死 420s, 即使会话实际路由到 deepseek 也不解锁。

修复位置:
  - core/engine/provider_base.py: ProviderProfile.ensure_ready() 新基类钩子 (默认恒真 no-op)
  - core/engine/providers/bonsai/__init__.py: create_client 移除 _ensure_bonsai_server 调用
  - core/engine/providers/bonsai/__init__.py: BonsaiLlamaServerProfile.ensure_ready() 新增
    (探活快路径 → auto-start 关则 False → 否则打印"本地模型加载中"并阻塞等就绪)
  - core/engine/llm_backend.py: 调用点 (仅真正选中该档案时才调 ensure_ready)

本守卫锁死契约: "初始化路径禁止触发模型加载等待" — 构造客户端 (create_client)
永远零阻塞; 加载等待只允许出现在 ensure_ready 的显式调用点, 且必须带用户可见的
"本地模型加载中" 反馈 (原投诉是无声卡死)。

测试宇宙 hermetic: 所有触达 _ensure_bonsai_server / bonsai_server_alive 的路径
全部 monkeypatch (记录型 or 抛错型 spy), 无真实 spawn / 探测 / 网络 / ~/.xiaolei 写入。
"""
import core.engine.providers.bonsai as b
from core.engine.provider_base import ProviderProfile


# ── 1. create_client: 初始化路径零阻塞 (核心守卫) ──────────────────

def test_create_client_never_waits_for_model_load(monkeypatch):
    """构造客户端绝不能触发模型加载等待 (根因: create_client 内联阻塞 420s)。"""
    called = []
    monkeypatch.setattr(b, "_ensure_bonsai_server",
                        lambda base: called.append(base) or True)
    client = b.profile.create_client(base_url="http://127.0.0.1:8080/v1")
    assert client is not None      # 占位 key 仍让 AsyncOpenAI 构造通过
    assert called == []            # 核心断言: create_client 不得触碰阻塞 spawn/等待


# ── 2. ensure_ready: 死服务 + auto-start 开 → 委托等待 + 可见反馈 ──

def test_ensure_ready_delegates_when_server_dead(monkeypatch, capsys):
    """探活失败且 auto-start 开 → 打印"本地模型加载中"并委托 _ensure_bonsai_server。"""
    monkeypatch.setattr(b, "bonsai_server_alive", lambda *a, **k: False)
    monkeypatch.setattr(b, "_auto_start_enabled", lambda: True)
    calls = []
    monkeypatch.setattr(b, "_ensure_bonsai_server",
                        lambda base: calls.append(base) or True)
    assert b.profile.ensure_ready() is True
    assert calls == [b.profile.base_url_effective()]
    captured = capsys.readouterr()
    assert "本地模型加载中" in captured.out   # 用户可见加载反馈 (原投诉是无声卡死)


# ── 3. ensure_ready: 服务已活 → 快路径, 绝不进等待 ─────────────────

def test_ensure_ready_fast_path_when_alive(monkeypatch):
    """服务探活已 True → ensure_ready 立即返回 True, 绝不进入阻塞等待。"""
    monkeypatch.setattr(b, "bonsai_server_alive", lambda *a, **k: True)

    def _boom(base):
        raise AssertionError("must not wait when server alive")
    monkeypatch.setattr(b, "_ensure_bonsai_server", _boom)
    assert b.profile.ensure_ready() is True


# ── 4. ensure_ready: auto-start 关 → no-op False, 不 spawn 不等待 ──

def test_ensure_ready_noop_when_autostart_off(monkeypatch):
    """auto-start 关闭且服务没起 → ensure_ready 返回 False, 不拉起也不等待。"""
    monkeypatch.setattr(b, "bonsai_server_alive", lambda *a, **k: False)
    monkeypatch.setattr(b, "_auto_start_enabled", lambda: False)

    def _boom(base):
        raise AssertionError("must not spawn when auto-start off")
    monkeypatch.setattr(b, "_ensure_bonsai_server", _boom)
    assert b.profile.ensure_ready() is False


# ── 5. 基类钩子: 默认 no-op 恒真 ───────────────────────────────────

def test_base_profile_ensure_ready_is_noop():
    """基类 ensure_ready 默认恒真 no-op — 直接实例化 (ProviderProfile 仅 name 必填,
    比 object.__new__ 绕过 __init__ 更干净), 零网络零注册表依赖。"""
    base = ProviderProfile(name="base-noop-probe")
    assert base.ensure_ready() is True
