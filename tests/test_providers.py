"""Provider adapter unit tests (SPEC section 9).

The important ones are the status-code translations. That mapping is what
decides whether Stage 5 is allowed to retry, so getting it wrong means either
hammering a provider with requests that cannot succeed, or giving up on one
that would have.
"""

import httpx
import pytest

from app.providers import REGISTRY
from app.providers.base import (
    ProviderBadRequest,
    ProviderRateLimited,
    ProviderServerError,
    ProviderTimeout,
)
from app.providers.groq import GroqProvider
from app.providers.local import LocalProvider
from app.providers.mock import MockProvider


def _response(status: int, body: dict | None = None, headers: dict | None = None):
    return httpx.Response(
        status_code=status,
        json=body if body is not None else {},
        headers=headers or {},
        request=httpx.Request("POST", "https://example.invalid"),
    )


@pytest.mark.parametrize(
    "status,expected",
    [
        (400, ProviderBadRequest),
        (401, ProviderBadRequest),   # dead key -- never worth retrying
        (404, ProviderBadRequest),   # unknown model -- never worth retrying
        (429, ProviderRateLimited),
        (500, ProviderServerError),
        (503, ProviderServerError),
    ],
)
def test_status_maps_to_correct_error_type(status, expected):
    error = GroqProvider._translate_error(_response(status))
    assert isinstance(error, expected)


def test_rate_limit_captures_retry_after():
    error = GroqProvider._translate_error(
        _response(429, headers={"retry-after": "2.5"})
    )
    assert error.retry_after_seconds == 2.5


def test_rate_limit_without_header_is_none():
    assert GroqProvider._translate_error(_response(429)).retry_after_seconds is None


def test_provider_message_is_truncated():
    """SPEC section 10: never hand a raw provider body to the caller."""
    body = {"error": {"message": "z" * 5000}}
    error = GroqProvider._translate_error(_response(500, body))
    assert len(str(error)) < 300


# --- mock provider ---------------------------------------------------------

@pytest.mark.anyio
async def test_mock_counts_calls():
    provider = MockProvider()
    await provider.complete("hi", "m", 100)
    await provider.complete("hi", "m", 100)
    assert provider.calls == 2


def test_mock_rejects_unknown_failure_mode():
    import asyncio
    provider = MockProvider(fail_with="nonsense")
    with pytest.raises(ValueError, match="unknown failure mode"):
        asyncio.run(provider.complete("hi", "m", 100))


def test_mock_raises_requested_failure():
    import asyncio
    provider = MockProvider(fail_with="rate_limited")
    with pytest.raises(ProviderRateLimited):
        asyncio.run(provider.complete("hi", "m", 100))


# --- local OpenAI-compatible provider --------------------------------------

def test_local_provider_is_registered():
    assert REGISTRY["local"] is LocalProvider


@pytest.mark.parametrize(
    "status,expected",
    [
        (400, ProviderBadRequest),
        (404, ProviderBadRequest),
        (429, ProviderRateLimited),
        (500, ProviderServerError),
    ],
)
def test_local_status_maps_to_correct_error_type(status, expected):
    assert isinstance(LocalProvider._translate_error(_response(status)), expected)


@pytest.mark.anyio
async def test_local_provider_complete_parses_openai_shape(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_URL", "http://local.invalid/v1/chat/completions")
    monkeypatch.setenv("LOCAL_LLM_API_KEY", "local-token")
    seen_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "model": "qwen2.5-1.5b",
                "choices": [{"message": {"content": "  Local answer.  "}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = LocalProvider(client)
        result = await provider.complete("hi", "qwen2.5-1.5b", 128)

    assert result.text == "Local answer."
    assert result.model == "qwen2.5-1.5b"
    assert result.tokens_in == 12
    assert result.tokens_out == 3
    assert seen_headers.get("authorization") == "Bearer local-token"


@pytest.mark.anyio
async def test_local_provider_maps_network_and_empty_content(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_URL", "http://local.invalid/v1/chat/completions")

    def empty_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(empty_handler)) as client:
        with pytest.raises(ProviderServerError, match="empty content"):
            await LocalProvider(client).complete("hi", "m", 16)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)) as client:
        with pytest.raises(ProviderTimeout):
            await LocalProvider(client).complete("hi", "m", 16)
