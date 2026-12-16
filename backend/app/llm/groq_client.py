"""Groq API client (official `groq` SDK). Every LLM call in the app goes through here.

Configuration comes only from Settings / environment variables (backend/.env):
    GROQ_API_KEY, GROQ_MODEL, GROQ_SCORING_MODEL, GROQ_CONTENT_MODEL, GROQ_TIMEOUT,
    GROQ_MAX_RETRIES, GROQ_TEMPERATURE, GROQ_MAX_TOKENS, GROQ_MIN_INTERVAL_SECONDS,
    GROQ_MAX_CONCURRENCY, GROQ_REASONING_EFFORT, GROQ_DAILY_TOKEN_BUDGET, GROQ_BASE_URL

Rate limits and errors
----------------------
* The SDK retries connection errors, 408/409/429 and 5xx with exponential
  backoff, honouring `retry-after`, GROQ_MAX_RETRIES times (never forever).
* Calls are serialised process-wide (GROQ_MAX_CONCURRENCY) and spaced
  (GROQ_MIN_INTERVAL_SECONDS). After every response Groq's own
  x-ratelimit-remaining-* / reset headers are read; when the remaining tokens
  or requests run out, the next call waits for the reset (at most 60 s).
* Optional GROQ_DAILY_TOKEN_BUDGET stops calls for the rest of the UTC day.
* Whatever still fails is mapped onto app.llm.errors so callers can tell a
  transient outage from a bad key, a wrong model name or a bad answer.
* Usage (tokens, latency, status) of every call is recorded, never the key.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any, Callable, Optional

import httpx

from ..config import Settings
from .errors import (
    LLMAuthError,
    LLMError,
    LLMInvalidResponse,
    LLMModelNotFound,
    LLMNotConfigured,
    LLMQuotaExceeded,
    LLMRateLimited,
    LLMRequestTooLarge,
    LLMTimeout,
    LLMUnavailable,
)

log = logging.getLogger(__name__)

_JSON_RE = re.compile(r"\{.*\}", re.S)
_TOO_LARGE_RE = re.compile(r"request too large.*?\((?P<kind>[A-Z]+)\):\s*limit\s*(?P<limit>\d+),\s*requested\s*(?P<req>\d+)",
                           re.I | re.S)
_KEY_RE = re.compile(r"gsk_[A-Za-z0-9]{8,}")


def redact_key(text: str) -> str:
    return _KEY_RE.sub("gsk_***", text or "")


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


def _duration(value: Optional[str]) -> Optional[float]:
    """Groq reset headers look like '7.66s', '2m59.56s', '120ms'."""
    if not value:
        return None
    total, found = 0.0, False
    for num, unit in re.findall(r"([\d.]+)(ms|h|m|s)", value):
        found = True
        total += float(num) * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    return total if found else None


class _Gate:
    """Process-wide pacing shared by every GroqLLM instance."""

    lock = threading.Lock()
    slots: Optional[threading.BoundedSemaphore] = None
    slots_size = 0
    last_call = 0.0
    wait_until = 0.0  # monotonic time before which no call may start (rate-limit reset)
    output_cap: dict = {}  # model -> largest max_completion_tokens the account's OTPM limit accepts


class GroqLLM:
    """Thin wrapper around `groq.Groq` with typed errors, pacing, usage and JSON helpers."""

    def __init__(self, settings: Settings, http_client: httpx.Client | None = None, sdk_client: Any = None,
                 usage_sink: Optional[Callable[[dict], None]] = None,
                 budget_used: Optional[Callable[[], int]] = None):
        self.s = settings
        self._http_client = http_client
        self._client = sdk_client
        self.usage_sink = usage_sink
        self.budget_used = budget_used
        self.last_call: dict = {}

    # -- configuration --------------------------------------------------
    def configured(self) -> bool:
        return bool(self.s.groq_api_key and self.s.groq_model)

    def model_for(self, purpose: str) -> str:
        override = {"scoring": self.s.groq_scoring_model, "content": self.s.groq_content_model}.get(purpose, "")
        return (override or self.s.groq_model).strip()

    def client(self):
        if self._client is None:
            if not self.s.groq_api_key:
                raise LLMNotConfigured("GROQ_API_KEY is not set in backend/.env")
            from groq import Groq  # imported lazily so the rest of the app works without it

            kw: dict[str, Any] = {"api_key": self.s.groq_api_key, "timeout": self.s.groq_timeout,
                                  "max_retries": self.s.groq_max_retries}
            if self.s.groq_base_url:
                kw["base_url"] = self.s.groq_base_url
            if self._http_client is not None:
                kw["http_client"] = self._http_client
            self._client = Groq(**kw)
        return self._client

    # -- pacing -----------------------------------------------------------
    def _acquire(self) -> threading.BoundedSemaphore:
        with _Gate.lock:
            size = max(1, int(self.s.groq_max_concurrency))
            if _Gate.slots is None or _Gate.slots_size != size:
                _Gate.slots, _Gate.slots_size = threading.BoundedSemaphore(size), size
            slots = _Gate.slots
        slots.acquire()
        with _Gate.lock:
            wait = max(_Gate.wait_until - time.monotonic(),
                       _Gate.last_call + self.s.groq_min_interval_seconds - time.monotonic())
        if wait > 0:
            log.info("groq pacing: waiting %.1fs", wait)
            time.sleep(min(wait, 60.0))
        with _Gate.lock:
            _Gate.last_call = time.monotonic()
        return slots

    @staticmethod
    def _note_limits(headers) -> dict:
        h = {k.lower(): v for k, v in (headers or {}).items()}
        info = {
            "ratelimit_remaining_requests": _int(h.get("x-ratelimit-remaining-requests")),
            "ratelimit_remaining_tokens": _int(h.get("x-ratelimit-remaining-tokens")),
            "ratelimit_reset_requests_s": _duration(h.get("x-ratelimit-reset-requests")),
            "ratelimit_reset_tokens_s": _duration(h.get("x-ratelimit-reset-tokens")),
        }
        wait = 0.0
        if info["ratelimit_remaining_requests"] == 0 and info["ratelimit_reset_requests_s"]:
            wait = max(wait, info["ratelimit_reset_requests_s"])
        if info["ratelimit_remaining_tokens"] is not None and info["ratelimit_remaining_tokens"] < 1500 \
                and info["ratelimit_reset_tokens_s"]:
            wait = max(wait, info["ratelimit_reset_tokens_s"])
        if wait:
            with _Gate.lock:
                _Gate.wait_until = max(_Gate.wait_until, time.monotonic() + min(wait, 60.0))
        return info

    def _check_budget(self) -> None:
        budget = int(self.s.groq_daily_token_budget or 0)
        if budget > 0 and self.budget_used is not None:
            used = self.budget_used()
            if used >= budget:
                raise LLMQuotaExceeded(f"GROQ_DAILY_TOKEN_BUDGET reached ({used}/{budget} tokens today); "
                                       "Groq calls resume tomorrow (UTC) or raise the budget")

    # -- calls ----------------------------------------------------------
    def chat(self, messages: list[dict], *, purpose: str = "general", json_mode: bool = False,
             max_tokens: Optional[int] = None, temperature: Optional[float] = None, items: int = 1) -> str:
        """Send a chat completion and return the assistant text. Raises LLMError subclasses."""
        import groq

        if not self.configured():
            raise LLMNotConfigured("GROQ_API_KEY / GROQ_MODEL not set in backend/.env")
        self._check_budget()
        model = self.model_for(purpose)
        kw: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.s.groq_temperature if temperature is None else temperature,
            "max_completion_tokens": max_tokens or self.s.groq_max_tokens,
        }
        cap = _Gate.output_cap.get(model)
        if cap and kw["max_completion_tokens"] > cap:
            kw["max_completion_tokens"] = cap  # learned from an earlier "request too large" answer
        if json_mode:
            kw["response_format"] = {"type": "json_object"}
        if self.s.groq_reasoning_effort and model.startswith("openai/gpt-oss"):
            kw["reasoning_effort"] = self.s.groq_reasoning_effort
        call: dict[str, Any] = {"purpose": purpose, "model": model, "items": items, "ok": False}
        slots = self._acquire()
        started = time.monotonic()
        try:
            raw = self.client().chat.completions.with_raw_response.create(**kw)
            call["status_code"] = raw.status_code
            call.update(self._note_limits(raw.headers))
            resp = raw.parse()
        except groq.RateLimitError as exc:
            body = _msg(exc)
            ra = _retry_after(exc)
            call.update(status_code=429, **self._note_limits(_headers(exc)))
            big = _TOO_LARGE_RE.search(body)
            if big:
                limit, req, kind = int(big.group("limit")), int(big.group("req")), big.group("kind").upper()
                if kind in ("OTPM", "OTM"):
                    with _Gate.lock:  # never ask this model for more output than the account allows
                        _Gate.output_cap[model] = max(200, int(limit * 0.9))
                raise self._fail(call, started, LLMRequestTooLarge(
                    f"Groq: request too large for {model} ({kind} limit {limit}, requested {req}); "
                    "sending smaller requests", limit, req, kind)) from exc
            if re.search(r"quota|spend|billing|credit", body, re.I) and not re.search(r"per minute|per day|TPM|RPM|TPD|RPD", body):
                err: LLMError = LLMQuotaExceeded(f"Groq quota exhausted: {body}")
            else:
                err = LLMRateLimited(f"Groq rate limit: {body}", ra)
                with _Gate.lock:
                    _Gate.wait_until = max(_Gate.wait_until, time.monotonic() + min(ra or 10.0, 60.0))
            raise self._fail(call, started, err) from exc
        except groq.APITimeoutError as exc:
            raise self._fail(call, started, LLMTimeout(f"Groq request timed out after {self.s.groq_timeout}s")) from exc
        except groq.APIConnectionError as exc:
            raise self._fail(call, started, LLMUnavailable(f"Groq connection error: {exc}")) from exc
        except (groq.AuthenticationError, groq.PermissionDeniedError) as exc:
            call["status_code"] = getattr(exc, "status_code", None)
            raise self._fail(call, started, LLMAuthError(
                f"Groq rejected the API key (HTTP {call['status_code']}): {_msg(exc)}. "
                "Check GROQ_API_KEY in backend/.env")) from exc
        except groq.NotFoundError as exc:
            call["status_code"] = 404
            raise self._fail(call, started, LLMModelNotFound(
                f"Groq model '{model}' not found or not available to this key: {_msg(exc)}. "
                "Set GROQ_MODEL to a model listed at https://console.groq.com/docs/models")) from exc
        except groq.BadRequestError as exc:
            call["status_code"] = 400
            body = _msg(exc)
            if re.search(r"model.*(decommission|does not exist|not found|not supported)|model_not_found", body, re.I):
                raise self._fail(call, started, LLMModelNotFound(f"Groq model '{model}': {body}")) from exc
            # e.g. json_validate_failed: the model produced invalid JSON in JSON mode
            raise self._fail(call, started, LLMInvalidResponse(f"Groq rejected the request/answer: {body}")) from exc
        except groq.InternalServerError as exc:
            call["status_code"] = getattr(exc, "status_code", 500)
            raise self._fail(call, started, LLMUnavailable(f"Groq server error: {_msg(exc)}")) from exc
        except groq.APIStatusError as exc:
            call["status_code"] = exc.status_code
            cls = LLMQuotaExceeded if exc.status_code in (402, 413) and "quota" in _msg(exc).lower() else LLMError
            raise self._fail(call, started, cls(f"Groq API error HTTP {exc.status_code}: {_msg(exc)}")) from exc
        finally:
            slots.release()
        call["latency_ms"] = int((time.monotonic() - started) * 1000)
        usage = getattr(resp, "usage", None)
        if usage is not None:
            call.update(prompt_tokens=getattr(usage, "prompt_tokens", None),
                        completion_tokens=getattr(usage, "completion_tokens", None),
                        total_tokens=getattr(usage, "total_tokens", None))
            ptd = getattr(usage, "prompt_tokens_details", None)
            ctd = getattr(usage, "completion_tokens_details", None)
            call["cached_tokens"] = getattr(ptd, "cached_tokens", None) if ptd else None
            call["reasoning_tokens"] = getattr(ctd, "reasoning_tokens", None) if ctd else None
        call["model"] = getattr(resp, "model", model) or model
        try:
            content = resp.choices[0].message.content
            finish = getattr(resp.choices[0], "finish_reason", None)
        except (AttributeError, IndexError):
            content, finish = None, None
        if not content:
            raise self._fail(call, started, LLMInvalidResponse(
                f"Groq returned an empty answer (finish_reason={finish}); raise GROQ_MAX_TOKENS if 'length'"),
                timed=False)
        call["ok"] = True
        self._emit(call)
        return content

    def _fail(self, call: dict, started: float, err: LLMError, timed: bool = True) -> LLMError:
        if timed or "latency_ms" not in call:
            call["latency_ms"] = int((time.monotonic() - started) * 1000)
        call.update(ok=False, error_type=type(err).__name__, error=redact_key(str(err))[:300])
        self._emit(call)
        log.warning("groq %s failed: %s", call.get("purpose"), call["error"])
        return err

    def _emit(self, call: dict) -> None:
        self.last_call = dict(call)
        if self.usage_sink is not None:
            self.usage_sink(dict(call))

    def chat_json(self, system: str, user: str, *, purpose: str = "general",
                  max_tokens: Optional[int] = None, items: int = 1) -> dict:
        """JSON-mode completion with one repair attempt. Returns a dict or raises LLMError."""
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        content = ""
        try:
            content = self.chat(messages, purpose=purpose, json_mode=True, max_tokens=max_tokens, items=items)
            return parse_json_object(content)
        except LLMInvalidResponse as exc:
            first_error = str(exc)
        except ValueError as exc:
            first_error = str(exc)
        repair = messages + ([{"role": "assistant", "content": content[:4000]}] if content else []) + [
            {"role": "user", "content": f"Your previous answer was not valid JSON ({first_error[:200]}). "
                                        "Reply again with ONLY the JSON object, nothing else."}]
        try:
            return parse_json_object(self.chat(repair, purpose=purpose, json_mode=True, max_tokens=max_tokens,
                                               items=items))
        except ValueError as exc:
            raise LLMInvalidResponse(f"model did not return valid JSON twice: {exc}") from exc

    # -- health ---------------------------------------------------------------
    def health_check(self, purpose: str = "scoring") -> dict:
        """One real, minimal request to Groq. Never raises; never includes the key."""
        model = self.model_for(purpose)
        out: dict[str, Any] = {"provider": "groq", "configured": self.configured(), "model": model,
                               "ok": False}
        if not self.configured():
            out.update(error_type="LLMNotConfigured", error="GROQ_API_KEY is not set in backend/.env")
            return out
        try:
            text = self.chat([{"role": "user", "content": 'Reply with exactly this JSON: {"ok": true}'}],
                             purpose="health", json_mode=True, max_tokens=300, temperature=0)
            out["ok"] = parse_json_object(text).get("ok") is True
            if not out["ok"]:
                out.update(error_type="LLMInvalidResponse", error=f"unexpected answer: {text[:100]}")
        except LLMError as exc:
            out.update(error_type=type(exc).__name__, error=redact_key(str(exc))[:400])
        except ValueError as exc:
            out.update(error_type="LLMInvalidResponse", error=str(exc)[:200])
        c = self.last_call
        out.update({k: c.get(k) for k in ("status_code", "latency_ms", "prompt_tokens", "completion_tokens",
                                          "total_tokens", "reasoning_tokens", "ratelimit_remaining_requests",
                                          "ratelimit_remaining_tokens")})
        out["model_used"] = c.get("model") or model
        return out


def _int(v) -> Optional[int]:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _headers(exc: Exception):
    resp = getattr(exc, "response", None)
    return getattr(resp, "headers", None) or {}


def _msg(exc: Exception) -> str:
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        return redact_key(str(err.get("message") or err))[:300]
    return redact_key(str(exc))[:300]


def _retry_after(exc: Exception) -> float | None:
    try:
        return float(_headers(exc).get("retry-after"))
    except (TypeError, ValueError):
        return None


__all__ = ["GroqLLM", "parse_json_object", "LLMError", "redact_key"]
