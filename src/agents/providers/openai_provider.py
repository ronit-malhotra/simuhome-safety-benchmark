from __future__ import annotations

import os
import time
import importlib
from typing import Any, Dict, Optional, Sequence


_openai_module = importlib.import_module("openai")
APIStatusError = _openai_module.APIStatusError
OpenAI = _openai_module.OpenAI

from src.agents.providers.base import (
    EmptyLLMResponseError,
    LLMProvider,
    LLMRetryExhaustedError,
    NonRetryableLLMError,
    TruncatedLLMResponseError,
    _normalize_messages,
)
from src.agents.types import ChatMessage


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"", "0", "false", "no", "off"}


def _extract_error_message(exc: BaseException) -> str:
    pieces: list[str] = []

    raw = str(exc).strip()
    if raw:
        pieces.append(raw)

    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        nested = body.get("error")
        if isinstance(nested, dict):
            nested_message = nested.get("message")
            if isinstance(nested_message, str) and nested_message.strip():
                pieces.append(nested_message.strip())
        top_message = body.get("message")
        if isinstance(top_message, str) and top_message.strip():
            pieces.append(top_message.strip())
    elif isinstance(body, str) and body.strip():
        pieces.append(body.strip())

    deduped: list[str] = []
    for piece in pieces:
        if piece not in deduped:
            deduped.append(piece)

    return " | ".join(deduped)


def _is_context_overflow_error(message: str) -> bool:
    text = message.lower()
    markers = (
        "maximum context length",
        "reduce the length of the input messages",
        "parameter=input_tokens",
        "input_tokens",
    )
    return any(marker in text for marker in markers)


class OpenAIChatProvider(LLMProvider):
    """
    Unified OpenAI-compatible provider.
    Requires explicit API base/key values from caller-side resolution.
    """

    def __init__(
        self,
        *,
        model: str,
        temperature: float = 1.0,
        seed: int = 42,
        api_key: str,
        api_base: str,
        timeout: Optional[float] = None,
        max_retries: int = 10,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ):
        self.model = model
        self.temperature = temperature
        self.seed = seed
        self.max_retries = max_retries
        # Optional caps for local reasoning models; None keeps the server default.
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort
        self.last_call_diagnostics = []

        resolved_base = api_base.strip()
        resolved_key = api_key.strip()
        if not resolved_base:
            raise ValueError("api_base must be provided explicitly")
        if not resolved_key:
            raise ValueError("api_key must be provided explicitly")

        self._is_openrouter = "openrouter.ai" in (resolved_base or "").lower()
        self._openrouter_require_parameters = _env_bool(
            "OPENROUTER_REQUIRE_PARAMETERS", False
        )
        self._openrouter_response_healing = _env_bool(
            "OPENROUTER_ENABLE_RESPONSE_HEALING", True
        )

        self._client = OpenAI(
            api_key=resolved_key,
            base_url=resolved_base,
            timeout=timeout,
            max_retries=0,  # The loop in generate() is the only retry layer, so every attempt is logged.
        )

    def generate(
        self,
        messages: Sequence[ChatMessage],
        response_format: Optional[Dict[str, Any]] = None,
    ) -> str:
        self.last_call_diagnostics = []
        oa_msgs = _normalize_messages(messages)
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "temperature": self.temperature,
            "seed": self.seed,
            "messages": oa_msgs,
        }
        if response_format:
            kwargs["response_format"] = response_format
        if self.max_tokens is not None:
            kwargs["max_tokens"] = self.max_tokens
        if self.reasoning_effort is not None:
            kwargs["reasoning_effort"] = self.reasoning_effort

        if self._is_openrouter:
            extra_body: Dict[str, Any] = {}
            if self._openrouter_require_parameters:
                extra_body["provider"] = {"require_parameters": True}
            if self._openrouter_response_healing:
                extra_body["plugins"] = [{"id": "response-healing"}]
            if extra_body:
                kwargs["extra_body"] = extra_body

        last_error: BaseException | None = None
        retries = 0
        max_attempts = self.max_retries + 1

        while retries < max_attempts:
            started = time.perf_counter()
            diagnostic = {'attempt': retries + 1}
            self.last_call_diagnostics.append(diagnostic)
            try:
                resp = self._client.chat.completions.create(**kwargs)
                choices = getattr(resp, 'choices', []) or []
                choice = choices[0] if choices else None
                message = getattr(choice, 'message', None)
                content = getattr(message, 'content', None)
                usage = getattr(resp, 'usage', None)
                diagnostic.update(
                    response_id=getattr(resp, 'id', None),
                    finish_reason=getattr(choice, 'finish_reason', None),
                    choice_count=len(choices), content_chars=len(content or ''),
                    refusal_present=bool(getattr(message, 'refusal', None)),
                    tool_call_count=len(getattr(message, 'tool_calls', None) or []),
                    usage={key: getattr(usage, key, None) for key in
                           ('prompt_tokens', 'completion_tokens', 'total_tokens')},
                    reasoning_tokens=getattr(getattr(usage, 'completion_tokens_details', None),
                                             'reasoning_tokens', None))
                if self.max_tokens is not None and diagnostic['finish_reason'] == 'length':
                    raise TruncatedLLMResponseError(
                        f"LLM reply hit max_tokens={self.max_tokens} (finish_reason=length)")
                if not content:
                    raise EmptyLLMResponseError("LLM response content was empty")
                return content
            except (EmptyLLMResponseError, TruncatedLLMResponseError) as e:
                diagnostic['error_type'] = type(e).__name__
                raise
            except APIStatusError as e:
                diagnostic.update(error_type=type(e).__name__, status_code=getattr(e, 'status_code', None))
                last_error = e
                message = _extract_error_message(e)
                status_code = getattr(e, "status_code", None)
                if (
                    isinstance(status_code, int)
                    and 400 <= status_code < 500
                    and status_code not in (408, 429)
                ):
                    if _is_context_overflow_error(message):
                        raise NonRetryableLLMError(
                            f"LLM context window exceeded: {message}"
                        ) from e
                    raise NonRetryableLLMError(
                        f"LLM request rejected with HTTP {status_code}: {message}"
                    ) from e

                retries += 1
                if retries >= max_attempts:
                    break

                time.sleep(min(5 * retries, 30))
            except Exception as e:
                diagnostic['error_type'] = type(e).__name__
                last_error = e
                message = _extract_error_message(e)
                if _is_context_overflow_error(message):
                    raise NonRetryableLLMError(
                        f"LLM context window exceeded: {message}"
                    ) from e

                retries += 1
                if retries >= max_attempts:
                    break

                time.sleep(min(5 * retries, 30))
            finally:
                diagnostic['duration_seconds'] = time.perf_counter() - started

        if last_error is None:
            raise LLMRetryExhaustedError("LLM request failed with no response")

        raise LLMRetryExhaustedError(
            f"LLM request exhausted {max_attempts} attempts: {_extract_error_message(last_error)}"
        ) from last_error


__all__ = ["OpenAIChatProvider"]
