"""LLM error hierarchy.

Callers decide what to do from the *type* of failure:
  * transient (rate limit, timeout, connection, 5xx): stop the batch, retry next run
  * auth / not configured: stop, surface a configuration error
  * invalid response for one input: fall back for that input only
"""

from __future__ import annotations


class LLMError(RuntimeError):
    """Base class for every LLM failure."""

    transient: bool = False


class LLMNotConfigured(LLMError):
    """GROQ_API_KEY (or the model name) is missing."""


class LLMModelNotFound(LLMNotConfigured):
    """GROQ_MODEL names a model that does not exist / was decommissioned / is not enabled."""


class LLMQuotaExceeded(LLMError):
    """Account quota / spend limit / GROQ_DAILY_TOKEN_BUDGET reached. Pause, do not retry now."""

    transient = True


class LLMAuthError(LLMError):
    """The API key was rejected (401/403)."""


class LLMRateLimited(LLMError):
    """429 after the SDK's own retries were exhausted."""

    transient = True

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class LLMTimeout(LLMError):
    """Request timed out after retries."""

    transient = True


class LLMUnavailable(LLMError):
    """Connection failure or server-side (5xx) error after retries."""

    transient = True


class LLMInvalidResponse(LLMError):
    """The model answered, but not with usable JSON / the expected schema."""


class LLMRequestTooLarge(LLMError):
    """The request can never fit the model's per-minute limit (e.g. 'Request too large ... output tokens
    per minute (OTPM): Limit 1000, Requested 2050'). Retrying the same request is pointless; send less."""

    def __init__(self, message: str, limit: int | None = None, requested: int | None = None, kind: str = ""):
        super().__init__(message)
        self.limit, self.requested, self.kind = limit, requested, kind
