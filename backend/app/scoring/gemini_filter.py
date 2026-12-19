"""Gemini (Google AI Studio) buyer-intent filter: the stage between heuristics and Groq.

Pipeline position
-----------------
    collection -> heuristic screening (separate measure, app.scoring.heuristic.screen)
               -> passes_prefilter()          fast rules, no API call (this module)
               -> GeminiClassifier            zero-shot, native structured output (this module)
               -> Groq qualification/scoring  only posts Gemini marks is_qualified_lead

A post reaches Gemini only if it passed the heuristic gate AND passes_prefilter();
it reaches Groq only if Gemini says is_qualified_lead = true.

SDK: the official `google-genai` package (`from google import genai`), NOT the
deprecated `google-generativeai`. Key: GEMINI_API_KEY. Model: GEMINI_MODEL
(default gemini-2.5-flash). Run `python -m app.scoring.gemini_filter` for the
live verification test (3 sample posts).
"""

from __future__ import annotations

import hashlib
import logging
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, Field, ValidationError

log = logging.getLogger("leadgen.gemini")

# ======================================================================================
# Stage 1 - rule pre-filter (keyword lists are configurable here)
# ======================================================================================

SELLER_PHRASES: list[str] = [
    "open to work",
    "opentowork",
    "available for hire",
    "available for projects",
    "looking for my next role",
    "dm me if you need",
    "check out my portfolio",
]
BUYER_SIGNALS: list[str] = [
    "looking for",
    "hiring",
    "need a",
    "seeking",
    "in search of",
    "budget",
    "rfp",
    "quote",
    "contractors",
    "freelancers",
    "agency",
]
MIN_POST_CHARS = 40


@lru_cache(maxsize=256)
def _phrase_re(phrase: str) -> "re.Pattern[str]":
    """Seller phrases match as whole words, so "open to working with an early-stage founder"
    (a buyer, real LinkedIn post) is not read as "open to work". Buyer signals stay plain
    substrings on purpose: "need a" also matches "need an app", "quote" matches "quotes"."""
    words = [re.escape(w) for w in phrase.lower().split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)")


def prefilter_reason(post_text: str) -> Optional[str]:
    """None when the post may go to Gemini, otherwise why it is rejected."""
    text = (post_text or "").lower()
    seller = next((p for p in SELLER_PHRASES if _phrase_re(p).search(text)), None)
    if seller:
        return f'seller / self-promotion phrase "{seller}"'
    if len(text.strip()) <= MIN_POST_CHARS:
        return f"too short ({len(text.strip())} characters, needs more than {MIN_POST_CHARS})"
    if not any(s in text for s in BUYER_SIGNALS):
        return "no buyer / engagement signal (looking for, hiring, need a, budget, rfp, quote, ...)"
    return None


def passes_prefilter(post_text: str) -> bool:
    """True if the post shows buyer + engagement signals and no seller phrase (case-insensitive)."""
    return prefilter_reason(post_text) is None


# ======================================================================================
# Stage 2 - Gemini zero-shot classifier with native structured output
# ======================================================================================

SYSTEM_INSTRUCTION = """You are an expert B2B lead qualification classifier. Your job is to analyze a LinkedIn post and determine whether the author (or their company) is actively looking to hire and pay an external freelancer, independent contractor, or agency/company for a project or contract role.

### Classification Rules
1. Buyer vs. Seller (CRITICAL):
   - Classify `poster_role` as "buyer" ONLY if the author is seeking outside help and has work to offer.
   - Classify `poster_role` as "seller" if a freelancer, contractor, or agency is promoting their own services, sharing a portfolio, or saying they are "open to work" or "available for projects."
   - Classify `poster_role` as "other" if the post is general advice, industry news, a meme, or celebrating a past project launch.
2. Engagement Type:
   - "freelance_project": One-off project, deliverable-based work, agency RFP, or short-term gig.
   - "contract_role": Fixed-term contract, hourly/daily rate contractor, or fractional role.
   - "full_time_job": Traditional W-2 / permanent full-time employee hiring.
   - "none": Not hiring at all.
3. Qualification Logic:
   - Set `is_qualified_lead` to true ONLY IF `poster_role` is "buyer" AND `engagement_type` is either "freelance_project" or "contract_role".
   - Set `is_qualified_lead` to false for all full-time job postings, self-promotions, unpaid/equity-only searches, and ambiguous posts."""

PROMPT_VERSION = "2026-12-19.gemini-buyer-v1"  # part of the cache key


class LeadClassification(BaseModel):
    """Enforced output. Field order is the exact property order sent to Gemini."""

    reasoning: str = Field(description="A 1-sentence explanation of why the author is or is not a buyer.")
    poster_role: Literal["buyer", "seller", "other"]
    engagement_type: Literal["freelance_project", "contract_role", "full_time_job", "none"]
    service_needed: Optional[str] = Field(
        description="Short description of the skill/service requested, or null if not a buyer.")
    contact_method: Optional[str] = Field(
        description='How to apply (e.g. "DM author", "email address", "comment below", "external link"), or null.')
    confidence_score: float = Field(ge=0.0, le=1.0)
    is_qualified_lead: bool


PROPERTY_ORDER = list(LeadClassification.model_fields)


def response_schema():
    """The Gemini schema for LeadClassification, with the field order pinned explicitly
    (property_ordering) so Gemini writes `reasoning` first and decides last."""
    from google.genai import types

    S, T = types.Schema, types.Type
    return S(
        type=T.OBJECT,
        properties={
            "reasoning": S(type=T.STRING, description=LeadClassification.model_fields["reasoning"].description),
            "poster_role": S(type=T.STRING, enum=["buyer", "seller", "other"]),
            "engagement_type": S(type=T.STRING, enum=["freelance_project", "contract_role", "full_time_job", "none"]),
            "service_needed": S(type=T.STRING, nullable=True,
                                description=LeadClassification.model_fields["service_needed"].description),
            "contact_method": S(type=T.STRING, nullable=True,
                                description=LeadClassification.model_fields["contact_method"].description),
            "confidence_score": S(type=T.NUMBER, minimum=0.0, maximum=1.0),
            "is_qualified_lead": S(type=T.BOOLEAN),
        },
        required=PROPERTY_ORDER,
        property_ordering=PROPERTY_ORDER,
    )


def fallback_classification(error: str) -> LeadClassification:
    """Returned instead of raising, so a batch never crashes. Never a qualified lead."""
    return LeadClassification(reasoning=f"Classification failed: {error[:200]}", poster_role="other",
                              engagement_type="none", service_needed=None, contact_method=None,
                              confidence_score=0.0, is_qualified_lead=False)


class GeminiResult(BaseModel):
    classification: LeadClassification
    ok: bool                       # False = fallback (API error / invalid answer)
    cached: bool = False
    error: Optional[str] = None
    model: str = ""
    attempts: int = 0
    prompt_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    total_tokens: Optional[int] = None


class _Pace:
    lock = threading.Lock()
    last = 0.0


class GeminiClassifier:
    """Zero-shot buyer-intent classifier on Google AI Studio (Gemini API)."""

    RETRYABLE = {429, 500, 503, 504}

    def __init__(self, settings, client: Any = None, usage_sink: Optional[Callable[[dict], None]] = None,
                 sleep: Callable[[float], None] = time.sleep):
        self.s = settings
        self._client = client
        self.usage_sink = usage_sink
        self._sleep = sleep

    # -- configuration ---------------------------------------------------------------
    def configured(self) -> bool:
        return bool(self.s.gemini_api_key)

    @property
    def model(self) -> str:
        return self.s.gemini_model

    def client(self):
        if self._client is None:
            from google import genai
            from google.genai import types

            self._client = genai.Client(api_key=self.s.gemini_api_key,
                                        http_options=types.HttpOptions(timeout=int(self.s.gemini_timeout * 1000)))
        return self._client

    def cache_key(self, post_text: str) -> str:
        return hashlib.sha256(f"{PROMPT_VERSION}|{self.model}|{post_text}".encode()).hexdigest()

    # -- one post --------------------------------------------------------------------
    def _pace(self) -> None:
        gap = float(self.s.gemini_min_interval_seconds or 0)
        if gap <= 0:
            return
        with _Pace.lock:
            wait = _Pace.last + gap - time.monotonic()
            if wait > 0:
                self._sleep(wait)
            _Pace.last = time.monotonic()

    def classify(self, post_text: str) -> GeminiResult:
        """Classify one post. Never raises: failures return a fallback with ok=False."""
        from google.genai import errors, types

        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=response_schema(),
            temperature=float(self.s.gemini_temperature),
        )
        max_retries = max(0, int(self.s.gemini_max_retries))
        last_error = "unknown error"
        for attempt in range(1, max_retries + 2):
            self._pace()
            started = time.monotonic()
            call: dict[str, Any] = {"purpose": "gemini_filter", "model": self.model, "provider": "gemini",
                                    "items": 1, "ok": False}
            try:
                resp = self.client().models.generate_content(model=self.model, contents=post_text, config=config)
                call["latency_ms"] = int((time.monotonic() - started) * 1000)
                um = getattr(resp, "usage_metadata", None)
                if um is not None:
                    call.update(prompt_tokens=um.prompt_token_count, completion_tokens=um.candidates_token_count,
                                total_tokens=um.total_token_count,
                                reasoning_tokens=getattr(um, "thoughts_token_count", None))
                text = getattr(resp, "text", None)
                if not text:
                    raise ValueError("empty response")
                parsed = LeadClassification.model_validate_json(text)
                call.update(ok=True, status_code=200)
                self._emit(call)
                return GeminiResult(classification=parsed, ok=True, model=self.model, attempts=attempt,
                                    prompt_tokens=call.get("prompt_tokens"),
                                    output_tokens=call.get("completion_tokens"),
                                    total_tokens=call.get("total_tokens"))
            except errors.APIError as exc:
                code = getattr(exc, "code", None)
                last_error = f"Gemini API error {code}: {str(exc)[:200]}"
                call.update(status_code=code, error_type="RateLimited" if code == 429 else "APIError",
                            error=last_error, latency_ms=int((time.monotonic() - started) * 1000))
                self._emit(call)
                if code in self.RETRYABLE and attempt <= max_retries:
                    delay = self._backoff(attempt, exc)
                    log.warning("Gemini %s (attempt %s/%s): retrying in %.1fs", code, attempt, max_retries + 1, delay)
                    self._sleep(delay)
                    continue
                break
            except (ValidationError, ValueError) as exc:  # answer did not match the schema
                last_error = f"invalid structured output: {str(exc)[:200]}"
                call.update(error_type="InvalidResponse", error=last_error)
                self._emit(call)
                if attempt <= 1 and max_retries:  # one retry for a malformed answer
                    continue
                break
            except Exception as exc:  # network errors etc.: never crash the batch
                last_error = f"{type(exc).__name__}: {str(exc)[:200]}"
                call.update(error_type=type(exc).__name__, error=last_error)
                self._emit(call)
                if attempt <= max_retries:
                    self._sleep(self._backoff(attempt, None))
                    continue
                break
        log.error("Gemini classification failed: %s", last_error)
        return GeminiResult(classification=fallback_classification(last_error), ok=False, error=last_error,
                            model=self.model, attempts=attempt)

    def _backoff(self, attempt: int, exc: Optional[Exception]) -> float:
        """Exponential backoff with jitter; honours the server's retry delay when it gives one."""
        base = float(self.s.gemini_backoff_seconds) * (2 ** (attempt - 1))
        hint = _retry_after(exc)
        return min(60.0, max(base, hint or 0.0)) + random.uniform(0, 0.25 * base)

    def _emit(self, call: dict) -> None:
        if self.usage_sink is not None:
            try:
                self.usage_sink(dict(call))
            except Exception:
                log.exception("could not record Gemini usage")

    # -- many posts --------------------------------------------------------------------
    def classify_many(self, posts: list[str]) -> list[GeminiResult]:
        """Classify posts with at most GEMINI_MAX_WORKERS concurrent requests (default 5)
        plus optional spacing (GEMINI_MIN_INTERVAL_SECONDS), in the input order."""
        workers = max(1, min(int(self.s.gemini_max_workers), len(posts) or 1))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(self.classify, posts))


def _retry_after(exc: Optional[Exception]) -> Optional[float]:
    """Seconds from a 429's RetryInfo ('retryDelay': '27s') or Retry-After header."""
    if exc is None:
        return None
    details = getattr(exc, "details", None) or {}
    try:
        for d in (details.get("error", {}) or {}).get("details", []) if isinstance(details, dict) else []:
            delay = d.get("retryDelay")
            if delay and str(delay).endswith("s"):
                return float(str(delay)[:-1])
    except (TypeError, ValueError, AttributeError):
        pass
    resp = getattr(exc, "response", None)
    try:
        return float(resp.headers.get("retry-after")) if resp is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


# ======================================================================================
# Verification test:  python -m app.scoring.gemini_filter   (needs GEMINI_API_KEY in backend/.env)
# ======================================================================================

SAMPLE_POSTS = {
    "genuine freelance buyer": (
        "We're looking for a freelance React Native developer to build the MVP of our booking app. "
        "Fixed-price project, budget around $8k, 8 weeks. Please DM me with your portfolio."),
    "freelancer pitching themselves": (
        "#OpenToWork I'm a full-stack developer available for projects! 5 years of React and Node. "
        "Check out my portfolio and DM me if you need a website built."),
    "full-time job post": (
        "We're hiring! Senior Backend Engineer, full-time, permanent W-2 position in Austin, TX. "
        "Salary $160k + benefits + equity. Apply via the link on our careers page."),
}

if __name__ == "__main__":
    import json

    from ..config import get_settings

    s = get_settings()
    clf = GeminiClassifier(s)
    if not clf.configured():
        raise SystemExit("GEMINI_API_KEY is not set in backend/.env")
    print(f"model: {clf.model}\n")
    for name, text in SAMPLE_POSTS.items():
        pf = prefilter_reason(text)
        print(f"== {name}\n   pre-filter: {'PASS' if pf is None else 'REJECT - ' + pf}")
        r = clf.classify(text)  # classified even when pre-filtered, to verify the API + schema
        print(f"   api ok: {r.ok}  tokens: {r.total_tokens}  attempts: {r.attempts}"
              + (f"  error: {r.error}" if r.error else ""))
        print("   " + json.dumps(r.classification.model_dump(), ensure_ascii=False))
