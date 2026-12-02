import json

import httpx
import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from app.ai import gateway, providers
from app.core.config import settings
from app.models.ai_state import AICall
from app.services import generation_service
from app.services.agent_runtime import _retryable
from tests.test_ai_runtime_v2 import Value, make_runtime


@pytest.mark.parametrize("ending", ["stop", "missing", "disconnect"])
def test_real_sdk_collects_stream_and_never_accepts_partial_reply(
    monkeypatch, db_session, auth_user, ending
):
    monkeypatch.setattr(settings, "VSELLM_API_KEY", SecretStr("test-only"))
    monkeypatch.setattr(generation_service, "render_prompt", lambda *a, **kw: "Return JSON")
    monkeypatch.setattr(providers, "mark_unavailable", lambda provider: None)
    requests = []

    class Events(httpx.SyncByteStream):
        def __iter__(self):
            for part in ['{"value":', " 7}"]:
                yield self.event(
                    [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": part},
                            "finish_reason": None,
                        }
                    ]
                )
            if ending == "disconnect":
                raise httpx.ReadError("private upstream diagnostics")
            if ending == "stop":
                yield self.event([{"index": 0, "delta": {}, "finish_reason": "stop"}])
            yield self.event(
                [], usage={"prompt_tokens": 30, "completion_tokens": 8, "total_tokens": 38}
            )
            yield b"data: [DONE]\n\n"

        @staticmethod
        def event(choices, **extra):
            data = {
                "id": "chatcmpl-test",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": settings.AI_MODEL_REASONING,
                "choices": choices,
                **extra,
            }
            return ("data: " + json.dumps(data) + "\n\n").encode()

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body.get("stream") is True
        assert body.get("stream_options") == {"include_usage": True}
        assert body.get("response_format") == {"type": "json_object"}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Events())

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(providers, "client_options", lambda provider: {"http_client": client})
        runtime = make_runtime(db_session, auth_user, generation_service.generate_from_prompt)
        args = dict(
            agent="assessment",
            artifact="assessment",
            sequence=0,
            template_name="unused.j2",
            response_model=Value,
            prompt_context={},
            max_tokens=100,
        )
        if ending == "stop":
            assert runtime.execute(**args).value == 7
            call = db_session.query(AICall).one()
            assert (call.status, call.input_tokens, call.output_tokens) == ("completed", 30, 8)
        else:
            with pytest.raises(HTTPException) as caught:
                runtime.execute(**args)
            assert caught.value.request_sent is True
            assert not _retryable(caught.value)
            assert gateway.safe_error(caught.value) == (
                "ai_incomplete_stream" if ending == "missing" else "provider_connection_error"
            )
            assert "private" not in str(caught.value)
            call = db_session.query(AICall).one()
            assert call.status == "failed"
            assert call.input_tokens + call.output_tokens > 0
        assert len(requests) == 1
