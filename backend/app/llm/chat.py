"""Chat-completion client for OpenAI-compatible APIs.

Kept small and vendor-neutral on purpose: callers get text plus token usage and
a `ChatError` that says whether retrying makes sense. Any OpenAI-compatible
endpoint (OpenAI, Azure OpenAI proxies, local servers like vLLM or Ollama's
OpenAI mode) works through NEXUS_OPENAI_BASE_URL.
"""

import time
from dataclasses import dataclass

import httpx

from app.core import observability as obs


class ChatError(Exception):
    def __init__(self, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class ChatResult:
    text: str
    model: str
    input_tokens: int | None
    output_tokens: int | None


class OpenAIChat:
    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str,
        timeout: float,
        max_output_tokens: int,
        transport: httpx.AsyncBaseTransport | None = None,
        purpose: str = "answer",
    ) -> None:
        self.model = model
        self.purpose = purpose  # metric label: "answer" (AI Chat) or "plan" (agents)
        self.max_output_tokens = max_output_tokens
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
            transport=transport,
        )

    async def complete(self, messages: list[dict[str, str]], json_mode: bool = False) -> ChatResult:
        """Call the provider, recording latency, tokens and estimated cost (metrics + span)."""
        start = time.perf_counter()
        with obs.tracer.start_as_current_span(
            "llm.chat",
            attributes={"gen_ai.request.model": self.model, "nexus.purpose": self.purpose},
        ) as span:
            try:
                result = await self._complete(messages, json_mode)
            except ChatError as exc:
                obs.record_llm(
                    model=self.model,
                    purpose=self.purpose,
                    outcome="retryable_error" if exc.retryable else "error",
                    seconds=time.perf_counter() - start,
                )
                obs.mark_error(span, str(exc))
                raise
            cost = obs.record_llm(
                model=result.model,
                purpose=self.purpose,
                outcome="success",
                seconds=time.perf_counter() - start,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )
            span.set_attribute("gen_ai.response.model", result.model)
            span.set_attribute("gen_ai.usage.input_tokens", result.input_tokens or 0)
            span.set_attribute("gen_ai.usage.output_tokens", result.output_tokens or 0)
            span.set_attribute("nexus.cost_usd", round(cost, 8))
            return result

    async def _complete(self, messages: list[dict[str, str]], json_mode: bool) -> ChatResult:
        payload: dict[str, object] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0,  # factual answers: as repeatable as the provider allows
            "max_tokens": self.max_output_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        try:
            response = await self._client.post("/chat/completions", json=payload)
        except httpx.TimeoutException as exc:
            raise ChatError("The AI provider timed out", retryable=True) from exc
        except httpx.TransportError as exc:
            raise ChatError("Could not reach the AI provider", retryable=True) from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise ChatError(f"AI provider returned {response.status_code}", retryable=True)
        if response.status_code >= 400:
            raise ChatError(
                f"AI provider rejected the request ({response.status_code})", retryable=False
            )
        try:
            body = response.json()
            text = body["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ChatError("AI provider returned an unexpected response", retryable=False) from exc
        usage = body.get("usage") or {}
        return ChatResult(
            text=text.strip(),
            model=body.get("model") or self.model,
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
