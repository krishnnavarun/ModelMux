"""Local OpenAI-compatible provider adapter (llama.cpp, Ollama, vLLM).

Talks to any self-hosted server exposing `/v1/chat/completions` without
requiring cloud API keys. Endpoint comes from `LOCAL_LLM_URL` (defaults to
Ollama/OpenAI-compatible `http://localhost:11434/v1/chat/completions`), with
an optional `LOCAL_LLM_API_KEY` if the local server expects a bearer token.
"""

import os
import time

import httpx

from app.providers.base import (
    Provider,
    ProviderBadRequest,
    ProviderRateLimited,
    ProviderResult,
    ProviderServerError,
    ProviderTimeout,
)

DEFAULT_LOCAL_URL = "http://localhost:11434/v1/chat/completions"


class LocalProvider(Provider):
    """Adapter for local or self-hosted OpenAI-compatible inference servers."""

    name = "local"

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def complete(
        self, prompt: str, model: str, max_tokens: int
    ) -> ProviderResult:
        url = (os.environ.get("LOCAL_LLM_URL") or DEFAULT_LOCAL_URL).strip()
        headers = {"Content-Type": "application/json"}
        api_key = os.environ.get("LOCAL_LLM_API_KEY", "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        started = time.perf_counter()
        try:
            response = await self.client.post(
                url,
                headers=headers,
                json={
                    "model": model,
                    "max_tokens": max_tokens,
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
        except httpx.TimeoutException as exc:
            raise ProviderTimeout(f"local provider timed out: {exc}") from exc
        except httpx.RequestError as exc:
            raise ProviderServerError(
                f"could not reach local provider ({url}): {exc}"
            ) from exc

        raw_latency_ms = int((time.perf_counter() - started) * 1000)

        if response.status_code != 200:
            raise self._translate_error(response)

        try:
            body = response.json()
            usage = body.get("usage") or {}
            choice = body["choices"][0]
            text = (choice["message"]["content"] or "").strip()
            if not text:
                raise ProviderServerError(
                    "local provider returned empty content "
                    f"(finish_reason={choice.get('finish_reason')})"
                )

            return ProviderResult(
                text=text,
                model=body.get("model", model),
                tokens_in=usage.get("prompt_tokens", 0),
                tokens_out=usage.get("completion_tokens", 0),
                raw_latency_ms=raw_latency_ms,
            )
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ProviderServerError(
                f"unexpected local provider response shape: {exc}"
            ) from exc

    @staticmethod
    def _translate_error(response: httpx.Response) -> Exception:
        status = response.status_code
        try:
            detail = response.json().get("error", {}).get("message", "")
        except ValueError:
            detail = ""
        detail = (detail or response.text)[:200]

        if status == 429:
            retry_after = response.headers.get("retry-after")
            return ProviderRateLimited(
                f"local provider rate limited: {detail}",
                retry_after_seconds=float(retry_after) if retry_after else None,
            )
        if status >= 500:
            return ProviderServerError(f"local provider {status}: {detail}")
        return ProviderBadRequest(f"local provider {status}: {detail}")
