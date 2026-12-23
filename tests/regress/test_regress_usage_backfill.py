import pytest

from core.engine import llm_backend


class DummyUsage:
    def __init__(self, prompt_tokens=12, completion_tokens=3, total_tokens=15, model="test-model"):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = total_tokens
        self.model = model


class DummyChoiceMessage:
    def __init__(self, content="最终答案", tool_calls=None, reasoning_content=""):
        self.content = content
        self.tool_calls = tool_calls
        self.reasoning_content = reasoning_content


class DummyChoice:
    def __init__(self, message):
        self.message = message
        self.finish_reason = "stop"


class DummyResponse:
    def __init__(self, choices, usage=None):
        self.choices = choices
        self.usage = usage
        self.id = "test"
        self.created = 123
        self.model = "test-model"


class DummyProfile:
    name = "test"
    client_attr = "client"
    model_attr = "model"
    model_passthrough = True
    reasoning_fallback = False
    fixed_temperature = None

    def default_model_effective(self):
        return "test-model"

    def prepare_messages(self, m):
        return m

    def build_extra_body(self, session_id=None):
        return {}

    def build_api_kwargs_extras(self, model=None):
        return {}, {}

    def display(self):
        return "Test"

    def ensure_ready(self):
        return True

    def available(self):
        return True


@pytest.mark.asyncio
async def test_chat_impl_populates_usage(monkeypatch):
    backend = llm_backend.GLMBackend()

    class MockCompletions:
        async def create(self, **kwargs):
            return DummyResponse([DummyChoice(DummyChoiceMessage(content="done"))],
                                 usage=DummyUsage(prompt_tokens=12, completion_tokens=3, total_tokens=15))

    class MockChat:
        completions = MockCompletions()

    class MockClient:
        chat = MockChat()

    backend.client = MockClient()
    monkeypatch.setattr(llm_backend.pp, "route", lambda t: DummyProfile())
    resp = await backend._chat_impl([{"role": "user", "content": "hi"}], temperature=0)
    assert resp.usage is not None
    assert resp.usage.prompt_tokens == 12
