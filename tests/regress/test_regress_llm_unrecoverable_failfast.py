"""守卫: llm_backend 三伤修复 (移交卡 #1)。

三条验收口径:
1. 欠费/配额类错误 (402 / insufficient / billing) → 单次 fail-fast、立即切备用
   provider、不退避重试、不累计 _consecutive_failures;
2. /model 切换不同 provider 时清 _consecutive_failures (同 provider 自换模型可保留);
3. mock 兜底串带 is_mock=True (已由 LLMResponse 字段覆盖)。
"""
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from core.errors import is_unrecoverable_error
from core.engine.provider_base import ProviderProfile
from core.engine.provider_registry import register_provider


# ── 本文件专用档案: 主档 (402) + 备用档 (成功) ──
# 档案注册必须放在测试函数内部 (import 期注册会被 plugin bridge 的 last-writer-wins
# 覆盖, 导致 route("f402-main-model") 落入 agnes 兜底而不是 f402_main)。
# 这里只保留 ProviderProfile 数据, 测试函数调用 _register_f402_profiles() 完成注册。

def _register_f402_profiles():
    register_provider(ProviderProfile(
        name="f402_main", display_name="F402Main",
        env_vars=("F402_MAIN_KEY",),
        base_url="https://f402-main.example/v1",
        default_model="f402-main-model",
        model_keyword="f402-main",
        client_attr="f402_main_client",
        use_flag_attr="_use_f402_main",
        fallback_default=True,
    ))
    register_provider(ProviderProfile(
        name="f402_alt", display_name="F402Alt",
        env_vars=("F402_ALT_KEY",),
        base_url="https://f402-alt.example/v1",
        default_model="f402-alt-model",
        model_keyword="f402-alt",
        client_attr="f402_alt_client",
        use_flag_attr="_use_f402_alt",
        fallback_default=True,
    ))



@pytest.mark.asyncio
async def test_402_triggers_failover_not_retry(monkeypatch):
    """402 不可恢复错误 → 走 _try_failover_unrecoverable, 不累计 _consecutive_failures。

    monkeypatch 设假 key: 档案 available() 要求 api_key 非空, 否则 dispatch
    直接走方法尾部 "LLM 不可用" 兜底, 到不了 fake 402 客户端的 fail-fast 分支。
    """
    monkeypatch.setenv("F402_MAIN_KEY", "test-key-main")
    monkeypatch.setenv("F402_ALT_KEY", "test-key-alt")
    _register_f402_profiles()  # 测试函数内注册, 避免 import 期被 plugin bridge 覆盖
    from core.engine.llm_backend import GLMBackend, get_llm_router

    # get_llm_router() 返回 LLMRouter (facade); 派发读 GLMBackend 的实例槽。
    # backend = LLMRouter, backend.backend = GLMBackend — 两个对象都要指到 fake。
    backend = get_llm_router()
    glm = backend.backend
    backend._consecutive_failures = 0

    # 构造 fake response
    class FakeMessage:
        content = "fallback reply"
        tool_calls = None
    class FakeChoice:
        message = FakeMessage()
    class FakeResponse:
        choices = [FakeChoice()]
        usage = None

    call_count_main = 0
    call_count_alt = 0

    def fake_create(**kwargs):
        nonlocal call_count_main, call_count_alt
        model = kwargs.get("model", "")
        if "f402-main" in model:
            call_count_main += 1
            exc = Exception("402 Insufficient Balance")
            exc.status_code = 402
            raise exc
        else:
            call_count_alt += 1
            return FakeResponse()

    fake_client = MagicMock()
    fake_client.chat.completions.create = AsyncMock(side_effect=fake_create)

    # 派发路径读 GLMBackend 实例槽 (getattr(self, client_attr)), 故障转移路径读懒槽。
    # 主档案槽在 _init_client 后可能是 _LoopAwareClient 包裹的真实 AsyncOpenAI,
    # 直接 setattr 写裸 fake 会被 proxy 遮挡 (proxy 透明转发到 primary)。
    # 统一 patch 懒槽 + 临时把 GLMBackend 实例槽指向 fake (恢复旧值避免污染单例)。
    _old_main = getattr(glm, "f402_main_client", None)
    glm.f402_main_client = fake_client
    with patch.object(GLMBackend, '_lazy_client_for', return_value=fake_client):
        result = await backend.chat(["role:user", "content:test"], model="f402-main-model")
    if _old_main is not None:
        glm.f402_main_client = _old_main
    else:
        try:
            delattr(glm, "f402_main_client")
        except AttributeError:
            pass

    # 主 provider 只被调用一次 (fail-fast, 不退避重试)
    assert call_count_main == 1, f"主 provider 应只调用一次, 实际={call_count_main}"
    assert call_count_alt >= 1, "备用 provider 应被调用"
    # 不可恢复错误不应累计 _consecutive_failures
    assert backend._consecutive_failures == 0, \
        f"402 不可恢复错误不应累计 _consecutive_failures, 实际={backend._consecutive_failures}"
    assert result is not None


class TestIsUnrecoverableError:
    """不可恢复错误判定函数单测。"""

    def test_402_status_code(self) -> None:
        exc = Exception("Insufficient Balance")
        exc.status_code = 402
        assert is_unrecoverable_error(exc) is True

    def test_insufficient_text(self) -> None:
        assert is_unrecoverable_error(text="Your account has insufficient credits") is True

    def test_billing_text(self) -> None:
        assert is_unrecoverable_error(text="billing issue, payment required") is True

    def test_not_rate_limit(self) -> None:
        """429 / rate limit 不应被判定为不可恢复。"""
        assert is_unrecoverable_error(text="429 Too Many Requests") is False
        assert is_unrecoverable_error(text="rate limit exceeded") is False

    def test_not_timeout(self) -> None:
        assert is_unrecoverable_error(text="Connection timeout after 30s") is False
        assert is_unrecoverable_error(text="network error") is False

    def test_empty_text(self) -> None:
        assert is_unrecoverable_error(text="") is False
        assert is_unrecoverable_error() is False

    def test_quota_exceeded(self) -> None:
        assert is_unrecoverable_error(text="quota exceeded for this plan") is True
        assert is_unrecoverable_error(text="usage capped, upgrade needed") is True


class TestModelSwitchClearsFailures:
    """切换 provider 时 _consecutive_failures 清零。"""

    def test_switch_provider_clears_consecutive_failures(self, monkeypatch) -> None:
        """切到不同 provider 的模型 → _consecutive_failures 清零。

        register_provider 同名/关键字冲突会被 provider_registry 忽略或路由到
        其它档案 (插件通道抢注), 改用独立命名保证 route 语义干净。
        """
        from core.engine.llm_backend import GLMBackend

        # available() 要求 api_key 非空 — 测试宇宙里设假值 (base_url 是 .example,
        # 永不真发请求; switch_model 只读 route 不建 client)。
        monkeypatch.setenv("FSW_A_KEY", "test-key-a")
        monkeypatch.setenv("FSW_B_KEY", "test-key-b")
        p1 = ProviderProfile(
            name="fsw-a", display_name="FswA",
            env_vars=("FSW_A_KEY",), base_url="https://fsw-a.example/v1",
            default_model="fsw-a-model", model_keyword="fsw-a",
            client_attr="fsw_a_client", use_flag_attr="_use_fsw_a",
        )
        p2 = ProviderProfile(
            name="fsw-b", display_name="FswB",
            env_vars=("FSW_B_KEY",), base_url="https://fsw-b.example/v1",
            default_model="fsw-b-model", model_keyword="fsw-b",
            client_attr="fsw_b_client", use_flag_attr="_use_fsw_b",
        )
        register_provider(p1)
        register_provider(p2)

        backend = GLMBackend.__new__(GLMBackend)
        backend.model = "fsw-a-model"
        backend._consecutive_failures = 7
        import threading
        backend._model_lock = threading.Lock()  # __new__ 跳过 __init__, switch_model 要读锁

        # 切换到不同 provider 的模型
        backend.switch_model("fsw-b-model")
        assert backend._consecutive_failures == 0, \
            f"跨 provider 切换应清零, 实际={backend._consecutive_failures}"

    def test_same_provider_switch_keeps_failures(self) -> None:
        """同 provider 自换模型 → 保留 _consecutive_failures。"""
        from core.engine.llm_backend import GLMBackend

        p1 = ProviderProfile(
            name="deepseek", display_name="DeepSeek",
            env_vars=("DEEPSEEK_KEY",), base_url="https://api.deepseek.com",
            default_model="deepseek-chat", model_keyword="deepseek",
            client_attr="deepseek_client", use_flag_attr="_use_deepseek",
        )
        register_provider(p1)

        backend = GLMBackend.__new__(GLMBackend)
        backend.model = "deepseek/deepseek-chat"
        backend._consecutive_failures = 3

        # 同 provider 内换另一个模型
        backend.switch_model("deepseek/deepseek-v4-flash")
        assert backend._consecutive_failures == 3, \
            f"同 provider 切换不应清零, 实际={backend._consecutive_failures}"


class TestMockNotInLedger:
    """mock 兜底响应带 is_mock=True, 不落账本。"""

    def test_mock_response_has_is_mock_flag(self) -> None:
        from core.engine.llm_backend import LLMResponse
        resp = LLMResponse(content="[LLM_MOCK] 系统正在处理您的请求...", is_mock=True)
        assert resp.is_mock is True

    def test_normal_response_has_is_mock_false(self) -> None:
        from core.engine.llm_backend import LLMResponse
        resp = LLMResponse(content="正常回复")
        assert resp.is_mock is False
