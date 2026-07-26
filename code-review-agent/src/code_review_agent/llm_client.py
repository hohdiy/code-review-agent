from __future__ import annotations

import json
import re
import time
from typing import Optional

from langsmith import traceable
from openai import (
    AuthenticationError,
    OpenAI,
    PermissionDeniedError,
    RateLimitError,
    APIStatusError,
    APIConnectionError,
    APITimeoutError,
)

from .config import AppConfig, ModelProfile

# HTTP status codes that indicate a permanent failure — no point retrying.
_FATAL_STATUS_CODES = {401, 403}

# Matches the opening of a JSON array value for "comments" or "reflections".
_ARRAY_START_RE = re.compile(
    r'"(?:comments|reflections)"\s*:\s*\[', re.DOTALL
)


def _recover_truncated_json(raw: str) -> list[dict]:
    """Extract already-complete JSON objects from a truncated LLM response.

    When the model hits its output-token limit mid-stream, the JSON is cut off.
    This function finds the "comments" (or "reflections") array and returns
    every object inside it that can be fully parsed, ignoring any trailing
    incomplete fragment.
    """
    m = _ARRAY_START_RE.search(raw)
    if not m:
        return []

    array_body = raw[m.end():]  # everything after the opening '['
    recovered: list[dict] = []
    i = 0
    while i < len(array_body):
        # skip whitespace and commas between objects
        while i < len(array_body) and array_body[i] in ' \t\n\r,':
            i += 1
        if i >= len(array_body) or array_body[i] != '{':
            break
        # find the matching closing brace using a simple depth counter
        depth = 0
        in_string = False
        escape = False
        j = i
        while j < len(array_body):
            ch = array_body[j]
            if escape:
                escape = False
            elif ch == '\\' and in_string:
                escape = True
            elif ch == '"':
                in_string = not in_string
            elif not in_string:
                if ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if depth != 0:
            break  # incomplete object — stop here
        fragment = array_body[i:j + 1]
        try:
            obj = json.loads(fragment)
            if isinstance(obj, dict):
                recovered.append(obj)
        except json.JSONDecodeError:
            pass
        i = j + 1

    return recovered


class LLMFatalError(RuntimeError):
    """Raised for errors that cannot be recovered by retrying (401, 403)."""


class LLMClient:
    def __init__(self, config: AppConfig):
        self._config = config
        self._clients: dict[str, OpenAI] = {}

    def _get_client(self, model: str) -> OpenAI:
        if model not in self._clients:
            profile: ModelProfile = self._config.get_model_profile(model)
            kwargs: dict = {
                "api_key": profile.api_key or "placeholder",
                "base_url": profile.base_url,
            }
            if profile.provider == "other" and profile.headers:
                kwargs["default_headers"] = dict(profile.headers)
            self._clients[model] = OpenAI(**kwargs)
        return self._clients[model]

    def _chat_json(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
    ) -> tuple[dict, int, int, int, int, str]:
        """Call LLM with JSON-mode response, with retry + exponential backoff.

        Fatal errors (401, 403) raise LLMFatalError immediately without retrying.
        Transient errors (429, 5xx, network) are retried up to llm_max_retries times.

        Returns (parsed_json, tokens_prompt_uncached, tokens_prompt_cached, tokens_completion, latency_ms, raw_content).
        """
        max_retries: int = self._config.review.llm_max_retries
        last_exc: BaseException | None = None

        for attempt in range(max_retries + 1):
            try:
                return self._do_chat_json(model, system_prompt, user_prompt, temperature)
            except LLMFatalError:
                raise
            except (RateLimitError, APIStatusError, APIConnectionError, APITimeoutError) as exc:
                # Classify: fatal if the HTTP status is in _FATAL_STATUS_CODES.
                if isinstance(exc, APIStatusError) and exc.status_code in _FATAL_STATUS_CODES:
                    raise LLMFatalError(f"LLM fatal error (HTTP {exc.status_code}): {exc}") from exc
                last_exc = exc
                if attempt < max_retries:
                    time.sleep(2 ** attempt)
            except (AuthenticationError, PermissionDeniedError) as exc:
                raise LLMFatalError(f"LLM fatal error: {exc}") from exc

        raise LLMFatalError(f"LLM network error (retries exhausted): {last_exc}") from last_exc

    def _do_chat_json(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
    ) -> tuple[dict, int, int, int, int, str]:
        client = self._get_client(model)
        profile: ModelProfile = self._config.get_model_profile(model)

        kwargs: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
        }
        effective_temp = temperature if temperature is not None else profile.temperature
        if effective_temp is not None:
            kwargs["temperature"] = effective_temp
        if profile.max_tokens is not None:
            kwargs["max_tokens"] = profile.max_tokens
        if profile.reasoning_effort is not None:
            kwargs["extra_body"] = {"reasoning_effort": profile.reasoning_effort}

        start = time.monotonic()
        response = client.chat.completions.create(**kwargs)
        latency_ms = int((time.monotonic() - start) * 1000)

        usage = response.usage
        tokens_prompt = usage.prompt_tokens if usage else 0
        tokens_completion = usage.completion_tokens if usage else 0
        tokens_cached = 0
        if usage and hasattr(usage, "prompt_tokens_details") and usage.prompt_tokens_details:
            tokens_cached = getattr(usage.prompt_tokens_details, "cached_tokens", 0) or 0
        tokens_uncached = tokens_prompt - tokens_cached

        raw_content = response.choices[0].message.content or "{}"
        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError:
            recovered = _recover_truncated_json(raw_content)
            if recovered:
                parsed = {"comments": recovered, "_truncated": True}
            else:
                parsed = {"comments": [], "_parse_error": raw_content[:200]}

        # Some models ignore the object schema and emit a bare JSON array.
        # Wrap it under both keys so every downstream .get(...) consumer is safe.
        if isinstance(parsed, list):
            parsed = {"comments": parsed, "reflections": parsed}
        elif not isinstance(parsed, dict):
            parsed = {"comments": [], "reflections": [], "_parse_error": str(parsed)[:200]}

        return parsed, tokens_uncached, tokens_cached, tokens_completion, latency_ms, raw_content

    @traceable(name="llm_review_call", run_type="llm")
    def review(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
        temperature: Optional[float] = None,
    ) -> tuple[dict, int, int, int, int, str]:
        """Call LLM for code review.

        Returns (parsed_json, tokens_prompt_uncached, tokens_prompt_cached, tokens_completion, latency_ms, raw_content).
        """
        return self._chat_json(model, system_prompt, user_prompt, temperature=temperature)

    @traceable(name="llm_reflect_call", run_type="llm")
    def reflect(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[dict, int, int, int, int, str]:
        """Call LLM to reflect on / re-score previously generated review comments.

        Returns (parsed_json, tokens_prompt_uncached, tokens_prompt_cached, tokens_completion, latency_ms, raw_content).
        """
        return self._chat_json(model, system_prompt, user_prompt)

    @traceable(name="llm_dedup_group_call", run_type="llm")
    def dedup_group(
        self,
        model: str,
        system_prompt: str,
        user_prompt: str,
    ) -> tuple[dict, int, int, int, int, str]:
        """Call LLM to group PR-wide comments by underlying issue for dedup.

        Returns (parsed_json, tokens_prompt_uncached, tokens_prompt_cached, tokens_completion, latency_ms, raw_content).
        """
        return self._chat_json(model, system_prompt, user_prompt)
