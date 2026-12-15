"""Answer generation: one small streaming interface, three implementations.

* ``FakeLLM`` (default) -- offline and deterministic. It lists the sources it
  was given; it does not understand the question. Lets the whole path
  (streaming, citations, persistence) run without a key.
* ``AnthropicLLM`` -- Claude through the official async SDK.
* ``OllamaLLM`` -- an open model on the operator's own machine, through Ollama's HTTP API.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass
from typing import Any, Protocol, cast

import anthropic
import httpx
from anthropic.types.beta import BetaMessageParam

from app.core.config import Settings
from app.core.logging import get_logger
from app.modules.chunking.tokens import estimate_tokens
from app.modules.rag.prompts import ChatTurn

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class LLMRequest:
    system: str
    messages: Sequence[ChatTurn]
    max_tokens: int


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class StreamEnd:
    """Last event of a stream that ran to its end."""

    stop_reason: str
    model: str
    input_tokens: int
    output_tokens: int


LLMEvent = TextDelta | StreamEnd


class LLMError(Exception):
    """Generation failed. ``code`` is safe to show to clients; the provider's
    message is not (it can echo the request)."""

    code = "llm_error"


class LLMUnavailable(LLMError):  # noqa: N818 - reads better without a suffix
    """Temporary: rate limit, overload, network, timeout."""

    code = "llm_unavailable"


class LLMProvider(Protocol):
    model: str

    def stream(self, request: LLMRequest) -> AsyncGenerator[LLMEvent]: ...

    async def close(self) -> None: ...


def estimate_request_tokens(request: LLMRequest) -> int:
    return estimate_tokens(request.system) + sum(
        estimate_tokens(m.content) for m in request.messages
    )


class FakeLLM:
    model = "fake/extractive-v1"

    async def stream(self, request: LLMRequest) -> AsyncGenerator[LLMEvent]:
        sources = re.findall(
            r'^<source id="(C\d+)" path="([^"]*)"', request.messages[-1].content, re.MULTILINE
        )
        answer = "No language model is configured, so this only lists the code that was found:\n"
        answer += "".join(f"\n- `{path}` [{label}]" for label, path in sources[:5])
        for piece in re.findall(r"\S+\s*|\s+", answer):
            yield TextDelta(piece)
        yield StreamEnd(
            "end_turn", self.model, estimate_request_tokens(request), estimate_tokens(answer)
        )

    async def close(self) -> None:
        pass


class AnthropicLLM:
    def __init__(
        self,
        client: anthropic.AsyncAnthropic,
        *,
        model: str,
        effort: str,
        refusal_fallback: bool = True,
    ) -> None:
        self._client = client
        self.model = model
        self._options: dict[str, Any] = {"output_config": {"effort": effort}}
        # Safety classifiers sometimes decline harmless questions about
        # security code. The API then re-runs the request on the model
        # Anthropic recommends. Haiku has no server-side fallback.
        if refusal_fallback and "haiku" not in model:
            self._options["fallbacks"] = "default"
            self._options["betas"] = ["server-side-fallback-2026-07-01"]

    async def stream(self, request: LLMRequest) -> AsyncGenerator[LLMEvent]:
        messages = cast(
            list[BetaMessageParam],
            [{"role": m.role, "content": m.content} for m in request.messages],
        )
        try:
            async with self._client.beta.messages.stream(
                model=self.model,
                max_tokens=request.max_tokens,
                system=request.system,
                messages=messages,
                **self._options,
            ) as stream:
                async for text in stream.text_stream:
                    yield TextDelta(text)
                final = await stream.get_final_message()
        # Most specific first. SDK retries (2) are already exhausted here.
        except (anthropic.APIConnectionError, anthropic.RateLimitError) as exc:
            log.warning("llm_unavailable", error=type(exc).__name__)
            raise LLMUnavailable from exc
        except anthropic.APIStatusError as exc:
            # A mid-stream error event arrives with HTTP status 200.
            temporary = exc.status_code >= 500 or exc.status_code == 200
            log.warning(
                "llm_request_failed",
                error=type(exc).__name__,
                status=exc.status_code,
                provider_request_id=exc.request_id,
            )
            raise (LLMUnavailable if temporary else LLMError) from exc
        input_tokens, output_tokens = _billed_tokens(final.usage)
        yield StreamEnd(final.stop_reason or "end_turn", final.model, input_tokens, output_tokens)

    async def close(self) -> None:
        await self._client.close()


def _billed_tokens(usage: Any) -> tuple[int, int]:
    """Sum over attempts: after a refusal fallback, top-level usage only covers
    the attempt that produced the returned message."""
    attempts = getattr(usage, "iterations", None) or [usage]
    total_in = total_out = 0
    for a in attempts:
        total_in += (
            (a.input_tokens or 0)
            + (getattr(a, "cache_creation_input_tokens", None) or 0)
            + (getattr(a, "cache_read_input_tokens", None) or 0)
        )
        total_out += a.output_tokens or 0
    return total_in, total_out


class OllamaLLM:
    """The ``/api/chat`` endpoint of an Ollama server: one JSON object per line."""

    def __init__(self, client: httpx.AsyncClient, *, model: str, context_tokens: int) -> None:
        self._client = client
        self._name = model
        self.model = f"ollama/{model}"
        self._context_tokens = context_tokens

    async def stream(self, request: LLMRequest) -> AsyncGenerator[LLMEvent]:
        body = {
            "model": self._name,
            "messages": [
                {"role": "system", "content": request.system},
                *({"role": m.role, "content": m.content} for m in request.messages),
            ],
            "stream": True,
            # By default Ollama drops what does not fit, without saying so: the answer would
            # then rest on sources the model never saw. These two make it stop instead.
            "truncate": False,
            "shift": False,
            "options": {"num_ctx": self._context_tokens, "num_predict": request.max_tokens},
        }
        try:
            async with self._client.stream("POST", "/api/chat", json=body) as response:
                if response.status_code != 200:
                    raise self._rejected(response.status_code)
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    event = json.loads(line)
                    if "error" in event:  # after the status line was sent
                        log.warning("llm_request_failed", provider="ollama", status=200)
                        raise LLMUnavailable
                    # "thinking" of reasoning models arrives in its own field and is not shown.
                    if text := event.get("message", {}).get("content"):
                        yield TextDelta(text)
                    if event.get("done"):
                        cut_off = event.get("done_reason") == "length"
                        yield StreamEnd(
                            "max_tokens" if cut_off else "end_turn",
                            self.model,
                            event.get("prompt_eval_count") or 0,
                            event.get("eval_count") or 0,
                        )
                        return
        except httpx.TransportError as exc:
            log.warning("llm_unavailable", provider="ollama", error=type(exc).__name__)
            raise LLMUnavailable from exc
        except ValueError as exc:  # not JSON: something else answers at this address
            log.warning("llm_request_failed", provider="ollama", error=type(exc).__name__)
            raise LLMError from exc
        log.warning("llm_unavailable", provider="ollama", error="stream ended early")
        raise LLMUnavailable

    def _rejected(self, status: int) -> LLMError:
        hint = f"run: ollama pull {self._name}" if status == 404 else None
        log.warning("llm_request_failed", provider="ollama", status=status, hint=hint)
        return LLMUnavailable() if status >= 500 or status == 429 else LLMError()

    async def close(self) -> None:
        await self._client.aclose()


def create_ollama_client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=settings.ollama_url,
        # No read timeout: nothing arrives while the model is loaded and reads the prompt,
        # which takes minutes on a CPU. ``answer_deadline_s`` bounds the whole answer.
        timeout=httpx.Timeout(None, connect=5.0),
        # A proxy from the environment is meant for the internet, not for this address.
        trust_env=False,
    )


def create_anthropic_client(settings: Settings) -> anthropic.AsyncAnthropic:
    key = settings.anthropic_api_key
    client = anthropic.AsyncAnthropic(
        # None: the SDK looks up its own credentials (`ant auth login` profile
        # or ANTHROPIC_API_KEY).
        api_key=key.get_secret_value() if key else None,
        timeout=settings.llm_timeout_s,
    )
    if not (client.api_key or client.auth_token or client.credentials):
        # Fail at startup, not on the first question.
        raise RuntimeError(
            "REPOLENS_LLM_PROVIDER=anthropic needs credentials: run `ant auth login` "
            "or set REPOLENS_ANTHROPIC_API_KEY"
        )
    return client


def create_llm(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "fake":
        return FakeLLM()
    if settings.llm_provider == "ollama":
        return OllamaLLM(
            create_ollama_client(settings),
            model=settings.ollama_model,
            context_tokens=settings.ollama_context_tokens,
        )
    return AnthropicLLM(
        create_anthropic_client(settings),
        model=settings.llm_model,
        effort=settings.llm_effort,
        refusal_fallback=settings.llm_refusal_fallback,
    )
