from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.ai import gateway, providers
from app.core.config import AIRoutingCandidate, settings
from app.models.ai_state import AICall
from app.services import generation_service
from app.services.agent_runtime import _retryable
from tests.test_ai_runtime_v2 import Value, make_runtime


@pytest.fixture
def vsellm(monkeypatch):
    providers._circuits.clear()
    monkeypatch.setattr(settings, "VSELLM_API_KEY", SecretStr("test-only"))
    monkeypatch.setattr(providers, "mark_unavailable", lambda provider: None)
    yield
    providers._circuits.clear()


@pytest.mark.parametrize(
    "original,code",
    [
        (TimeoutError("secret request contents"), "provider_timeout"),
        (ConnectionError("private endpoint"), "provider_connection_error"),
        (HTTPException(429, "private upstream body"), "provider_http_429"),
        (HTTPException(503, "private upstream body"), "provider_http_503"),
    ],
)
def test_transport_diagnostics_preserve_cause_without_replaying(
    vsellm, monkeypatch, original, code
):
    class Model:
        def __init__(self, **kwargs):
            pass

        def invoke(self, messages):
            raise original

    monkeypatch.setattr(gateway, "ChatOpenAI", Model)
    with pytest.raises(providers.AIUnavailable) as caught:
        gateway.invoke_messages("ingestion", [{"role": "user", "content": "test"}])
    assert gateway.safe_error(caught.value) == code
    assert caught.value.request_sent is True
    assert not _retryable(caught.value)
    assert "private" not in str(caught.value) and "secret" not in str(caught.value)


def test_unconfigured_is_not_reported_as_upstream_503():
    assert gateway.safe_error(providers.AIUnavailable()) == "ai_unavailable"


@pytest.mark.parametrize("mode", ["adaptive", "off"])
def test_missing_critic_model_recovers_at_same_provider(
    vsellm, monkeypatch, db_session, auth_user, mode
):
    monkeypatch.setattr(settings, "AI_ROUTING_MODE", mode)
    missing = "test/retired-critic"
    working = settings.AI_MODEL_CRITIC
    monkeypatch.setattr(settings, "AI_MODEL_FALLBACK", missing)
    if mode == "off":
        monkeypatch.setattr(settings, "AI_MODEL_CRITIC", missing)
        monkeypatch.setattr(settings, "AI_MODEL_FALLBACK", working)
    monkeypatch.setattr(
        settings,
        "AI_ROUTING_CANDIDATES",
        [
            AIRoutingCandidate(
                provider="vsellm",
                model=missing,
                roles=["critic_qa"],
                approved=True,
                independent_review=True,
                input_rub_per_million=1,
                output_rub_per_million=1,
                max_input_tokens=64000,
                max_output_tokens=16000,
                context_window=100000,
            )
        ],
    )
    monkeypatch.setattr(generation_service, "render_prompt", lambda *a, **kw: "test JSON")
    sent = []

    class Model:
        def __init__(self, **kwargs):
            self.model = kwargs["model"]

        def bind(self, **kwargs):
            return self

        def invoke(self, messages):
            sent.append(self.model)
            if self.model == missing:
                raise HTTPException(404, "private upstream body")
            return SimpleNamespace(
                content='{"value": 1}',
                response_metadata={"finish_reason": "stop"},
                additional_kwargs={},
                usage_metadata={"input_tokens": 30, "output_tokens": 8},
            )

    monkeypatch.setattr(gateway, "ChatOpenAI", Model)
    monkeypatch.setattr(
        providers, "mark_unavailable", lambda p: pytest.fail("model 404 must not disable provider")
    )
    runtime = make_runtime(db_session, auth_user, generation_service.generate_from_prompt)
    result = runtime.execute(
        agent="critic_qa",
        artifact="qa",
        sequence=0,
        template_name="unused.j2",
        response_model=Value,
        prompt_context={},
        max_tokens=100,
    )
    assert result.value == 1
    assert sent == [missing, working]
    assert settings.AI_MODEL_WRITER not in sent
    calls = db_session.query(AICall).order_by(AICall.id).all()
    assert [c.status for c in calls] == ["failed", "completed"]
    assert calls[0].error_code == "provider_http_404"
    assert calls[0].routing["outcome"] == "provider_error"
    assert calls[0].input_tokens + calls[0].output_tokens > 0


@pytest.mark.parametrize("role,expected", [("assessment", 300), ("critic_qa", 300), ("chat", 90)])
def test_background_generation_has_separate_bounded_timeout(vsellm, monkeypatch, role, expected):
    seen = []
    monkeypatch.setattr(settings, "AI_REQUEST_TIMEOUT_SECONDS", 90)

    class Model:
        def __init__(self, **kwargs):
            seen.append(kwargs["timeout"])

        def invoke(self, messages):
            return SimpleNamespace(
                content="ok",
                response_metadata={},
                additional_kwargs={},
                usage_metadata={"input_tokens": 1, "output_tokens": 1},
            )

    monkeypatch.setattr(gateway, "ChatOpenAI", Model)
    gateway.invoke_messages(role, [{"role": "user", "content": "test"}])
    assert seen == [expected]


def test_managed_provider_timeout_remains_authoritative(vsellm, monkeypatch):
    provider = providers.environment_registry()["vsellm"]
    provider.timeout_seconds = 42
    provider._managed = True
    monkeypatch.setattr(providers, "registry", lambda: {"vsellm": provider})
    monkeypatch.setattr(providers, "configured", lambda p: True)
    monkeypatch.setattr(providers, "credential", lambda p: "test-only")
    monkeypatch.setattr(providers, "client_options", lambda p: {})

    class Model:
        def __init__(self, **kwargs):
            assert kwargs["timeout"] == 42

        def invoke(self, messages):
            return SimpleNamespace(
                content="ok",
                response_metadata={},
                additional_kwargs={},
                usage_metadata={"input_tokens": 1, "output_tokens": 1},
            )

    monkeypatch.setattr(gateway, "ChatOpenAI", Model)
    gateway.invoke_messages("assessment", [{"role": "user", "content": "test"}])


def test_sdk_timeout_is_classified_without_its_request_url():
    import httpx
    from openai import APITimeoutError

    error = APITimeoutError(request=httpx.Request("POST", "https://private.example/v1"))
    assert gateway.safe_error(error) == "provider_timeout"
