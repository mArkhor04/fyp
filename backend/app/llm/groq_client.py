"""Groq API client (official `groq` SDK).

Configuration comes only from Settings / environment variables:
    GROQ_API_KEY, GROQ_MODEL, GROQ_SCORING_MODEL, GROQ_CONTENT_MODEL,
    GROQ_TIMEOUT, GROQ_MAX_RETRIES, GROQ_TEMPERATURE, GROQ_MAX_TOKENS,
    GROQ_MIN_INTERVAL_SECONDS, GROQ_BASE_URL

Error handling
--------------
* The SDK itself retries connection errors, 408/409/429 and 5xx with
  exponential backoff and honours `retry-after` (GROQ_MAX_RETRIES times).
* What is still failing afterwards is mapped onto app.llm.errors so callers
  can tell a transient outage from a bad key or a bad answer.
* JSON answers use Groq's JSON mode (`response_format={"type":"json_object"}`).
  If the model still returns something unparsable, one repair attempt is made
  with the parse error fed back, then LLMInvalidResponse is raised.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Optional

import httpx

from ..config import Settings
from .errors import (
    LLMAuthError,
    LLMError,
    LLMInvalidResponse,
    LLMNotConfigured,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
)

log = logging.getLogger(__name__)

_JSON_RE = re.compile(r"\{.*\}", re.S)


def parse_json_object(content: str | None) -> dict:
    """Parse a JSON object, tolerating code fences or text around it. Raises ValueError."""
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.S).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = _JSON_RE.search(text)
        if not m:
            raise ValueError("no JSON object in model output")
        data = json.loads(m.group(0))  # may raise JSONDecodeError (a ValueError)
    if not isinstance(data, dict):
        raise ValueError("model output is JSON but not an object")
    return data


class GroqLLM:
    """Thin wrapper around `groq.Groq` with typed errors and JSON helpers."""

    def __init__(self, settings: Settings, http_client: httpx.Client | None = None, sdk_client: Any = None):
        self.s = settings
        self._http_client = http_client
        self._client = sdk_client
        self._lock = threading.Lock()
        self._last_call = 0.0

    # -- configuration --------------------------------------------------
    def configured(self) -> bool:
        return bool(self.s.groq_api_key and self.s.groq_model)

    def model_for(self, purpose: str) -> str:
        override = {"scoring": self.s.groq_scoring_model, "content": self.s.groq_content_model}.get(purpose, "")
        return (override or self.s.groq_model).strip()

    def client(self):
        if self._client is None:
            if not self.s.groq_api_key:
                raise LLMNotConfigured("GROQ_API_KEY is not set")
            from groq import Groq  # imported lazily so the rest of the app works without it

            kw: dict[str, Any] = {"api_key": self.s.groq_api_key, "timeout": self.s.groq_timeout,
                                  "max_retries": self.s.groq_max_retries}
            if self.s.groq_base_url:
                kw["base_url"] = self.s.groq_base_url
            if self._http_client is not None:
                kw["http_client"] = self._http_client
            self._client = Groq(**kw)
        return self._client

    # -- calls ----------------------------------------------------------
    def _throttle(self) -> None:
        gap = self.s.groq_min_interval_seconds
        if gap <= 0:
            return
        with self._lock:
            wait = self._last_call + gap - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

    def chat(self, messages: list[dict], *, purpose: str = "general", json_mode: bool = False,
             max_tokens: Optional[int] = None, temperature: Optional[float] = None) -> str:
        """Send a chat completion and return the assistant text. Raises LLMError subclasses."""
        import groq

        if not self.configured():
            raise LLMNotConfigured("GROQ_API_KEY / GROQ_MODEL not set")
        model = self.model_for(purpose)
        kw: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.s.groq_temperature if temperature is None else temperature,
            "max_completion_tokens": max_tokens or self.s.groq_max_tokens,
        }
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        self._throttle()
        started = time.monotonic()
        try:
            resp = self.client().chat.completions.create(**kw)
        except groq.RateLimitError as exc:
            ra = _retry_after(exc)
            log.warning("groq rate limited (model=%s, retry_after=%s)", model, ra)
            raise LLMRateLimited(f"Groq rate limit: {_msg(exc)}", ra) from exc
        except groq.APITimeoutError as exc:
            log.warning("groq timeout after %.1fs (model=%s)", time.monotonic() - started, model)
            raise LLMTimeout(f"Groq request timed out after {self.s.groq_timeout}s") from exc
        except groq.APIConnectionError as exc:
            log.warning("groq connection error: %s", exc)
            raise LLMUnavailable(f"Groq connection error: {exc}") from exc
        except (groq.AuthenticationError, groq.PermissionDeniedError) as exc:
            log.error("groq rejected the API key: %s", _msg(exc))
            raise LLMAuthError(f"Groq authentication failed: {_msg(exc)}") from exc
        except groq.NotFoundError as exc:
            log.error("groq model %r not found / decommissioned: %s", model, _msg(exc))
            raise LLMNotConfigured(f"Groq model '{model}' not available: {_msg(exc)}") from exc
        except groq.BadRequestError as exc:
            # e.g. json_validate_failed: the model produced invalid JSON in JSON mode
            log.warning("groq bad request (model=%s): %s", model, _msg(exc))
            raise LLMInvalidResponse(f"Groq rejected the request/answer: {_msg(exc)}") from exc
        except groq.InternalServerError as exc:
            raise LLMUnavailable(f"Groq server error: {_msg(exc)}") from exc
        except groq.APIStatusError as exc:
            raise LLMError(f"Groq API error HTTP {exc.status_code}: {_msg(exc)}") from exc
        try:
            content = resp.choices[0].message.content
        except (AttributeError, IndexError) as exc:
            raise LLMInvalidResponse("Groq response has no choices") from exc
        if not content:
            finish = getattr(resp.choices[0], "finish_reason", None)
            raise LLMInvalidResponse(f"Groq returned an empty answer (finish_reason={finish})")
        log.debug("groq %s ok in %.2fs", model, time.monotonic() - started)
        return content

    def chat_json(self, system: str, user: str, *, purpose: str = "general",
                  max_tokens: Optional[int] = None) -> dict:
        """JSON-mode completion with one repair attempt. Returns a dict or raises LLMError."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        try:
            content = self.chat(messages, purpose=purpose, json_mode=True, max_tokens=max_tokens)
            return parse_json_object(content)
        except LLMInvalidResponse as exc:
            first_error, content = str(exc), ""
        except ValueError as exc:
            first_error = str(exc)
        repair = messages + ([{"role": "assistant", "content": content[:4000]}] if content else []) + [
            {"role": "user", "content": f"Your previous answer was not valid JSON ({first_error}). "
                                        "Reply again with ONLY the JSON object, nothing else."}]
        try:
            return parse_json_object(self.chat(repair, purpose=purpose, json_mode=True, max_tokens=max_tokens))
        except ValueError as exc:
            raise LLMInvalidResponse(f"model did not return valid JSON twice: {exc}") from exc


def _msg(exc: Exception) -> str:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        return str(err.get("message") or err)[:300]
    return str(exc)[:300]


def _retry_after(exc: Exception) -> float | None:
    resp = getattr(exc, "response", None)
    try:
        return float(resp.headers.get("retry-after")) if resp is not None else None
    except (TypeError, ValueError):
        return None


__all__ = ["GroqLLM", "parse_json_object", "LLMError"]
