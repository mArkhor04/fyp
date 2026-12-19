"""LLM usage accounting (Groq, and Gemini rows tagged provider="gemini"): one document per API call in `llm_usage`, aggregated on demand.

Recorded per call (from Groq's own response): model, purpose, ok/error type,
HTTP status, latency, prompt/completion/total tokens, cached prompt tokens,
reasoning tokens, number of leads in the request, and the rate-limit headers.
No prompt text, post text or API key is stored.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

log = logging.getLogger("leadgen.llm_usage")


class UsageTracker:
    def __init__(self, db):
        self.db = db

    def record(self, call: dict) -> None:
        doc = {"at": datetime.now(timezone.utc), **call}
        try:
            self.db.llm_usage.insert_one(doc)
        except Exception:  # accounting must never break scoring
            log.exception("could not record Groq usage")
        log.info("%s call purpose=%s model=%s ok=%s status=%s latency_ms=%s tokens=%s/%s cached=%s error=%s",
                 call.get("provider") or "groq",
                 call.get("purpose"), call.get("model"), call.get("ok"), call.get("status_code"),
                 call.get("latency_ms"), call.get("prompt_tokens"), call.get("completion_tokens"),
                 call.get("cached_tokens"), call.get("error_type"))

    def tokens_since(self, since: datetime) -> int:
        rows = self.db.llm_usage.aggregate([
            {"$match": {"at": {"$gte": since}, "provider": {"$ne": "gemini"}}},
            {"$group": {"_id": None, "t": {"$sum": "$total_tokens"}}}])
        return int(next(iter(rows), {}).get("t") or 0)

    def tokens_today(self) -> int:
        now = datetime.now(timezone.utc)
        return self.tokens_since(now.replace(hour=0, minute=0, second=0, microsecond=0))


def usage_summary(db, since: Optional[datetime] = None) -> dict:
    """Totals for the dashboard: API calls from llm_usage, pipeline counters from score runs."""
    since = since or datetime.now(timezone.utc) - timedelta(days=30)
    every = list(db.llm_usage.find({"at": {"$gte": since}}))
    calls = [c for c in every if c.get("provider") != "gemini"]  # Groq figures stay Groq-only
    gem = [c for c in every if c.get("provider") == "gemini"]
    gem_ok = [c for c in gem if c.get("ok")]
    gem_lat = [c["latency_ms"] for c in gem_ok if c.get("latency_ms") is not None]
    ok = [c for c in calls if c.get("ok")]
    s = lambda k, rows=calls: int(sum((c.get(k) or 0) for c in rows))  # noqa: E731
    latencies = [c["latency_ms"] for c in ok if c.get("latency_ms") is not None]
    by_purpose: dict[str, int] = {}
    for c in calls:
        by_purpose[c.get("purpose") or "?"] = by_purpose.get(c.get("purpose") or "?", 0) + 1
    runs = list(db.runs.find({"kind": "score", "started_at": {"$gte": since}}))
    tot = lambda k: int(sum(((r.get("totals") or {}).get(k) or 0) for r in runs))  # noqa: E731
    # items rejected while collecting (never stored, never sent to Groq)
    collect_totals = [r.get("totals") or {} for r in db.runs.find({"kind": "collect", "started_at": {"$gte": since}})]
    collect_totals += [(r.get("collect") or {}).get("totals") or {}
                       for r in db.runs.find({"kind": "pipeline", "started_at": {"$gte": since}})]
    ckeys = {"outdated": ("stale", "future_dated"), "no_trusted_date": ("undated",),
             "duplicates": ("dup_same_item", "dup_exact", "dup_near", "dup_url"),
             "other": ("too_short", "suppressed", "deleted_before")}
    at_collection = {name: int(sum(t.get(k) or 0 for t in collect_totals for k in keys))
                     for name, keys in ckeys.items()}
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    last = max(calls, key=lambda c: c["at"]) if calls else None
    return {
        "since": since,
        "requests": len(calls),
        "successful_requests": len(ok),
        "failed_requests": len(calls) - len(ok),
        "rate_limited": sum(1 for c in calls if c.get("error_type") == "LLMRateLimited"),
        "input_tokens": s("prompt_tokens"),
        "output_tokens": s("completion_tokens"),
        "total_tokens": s("total_tokens"),
        "cached_input_tokens": s("cached_tokens"),
        "reasoning_tokens": s("reasoning_tokens"),
        "tokens_today": UsageTracker(db).tokens_since(today),
        "avg_latency_ms": round(sum(latencies) / len(latencies)) if latencies else None,
        "requests_by_purpose": by_purpose,
        "leads_analyzed_by_groq": tot("llm"),
        "leads_from_cache": tot("cache_hits"),
        "items_collected": int(sum(t.get("fetched") or 0 for t in collect_totals)),
        "items_rejected_at_collection": at_collection,
        "leads_rejected_before_groq": tot("prefiltered") + tot("expired") + sum(at_collection.values())
        + tot("gemini_prefiltered") + tot("gemini_rejected"),
        "leads_rejected_by_gemini_stage": tot("gemini_prefiltered") + tot("gemini_rejected"),
        "leads_prefiltered": tot("prefiltered"),
        "heuristic_evaluated": tot("heuristic_evaluated"),
        "heuristic_filtered": tot("prefiltered"),
        "eligible_for_groq": tot("eligible"),
        "sent_to_groq": tot("llm"),
        "failed_ai_analyses": tot("fallbacks") + tot("deferred"),
        "collection_heuristic_passed": int(sum(t.get("heuristic_passed") or 0 for t in collect_totals)),
        "collection_heuristic_filtered": int(sum(t.get("heuristic_filtered") or 0 for t in collect_totals)),
        "leads_expired_before_groq": tot("expired"),
        "leads_deferred": tot("deferred"),
        "gemini": {
            "requests": len(gem),
            "successful_requests": len(gem_ok),
            "failed_requests": len(gem) - len(gem_ok),
            "rate_limited": sum(1 for c in gem if c.get("status_code") == 429),
            "input_tokens": s("prompt_tokens", gem),
            "output_tokens": s("completion_tokens", gem),
            "total_tokens": s("total_tokens", gem),
            "thinking_tokens": s("reasoning_tokens", gem),
            "avg_latency_ms": round(sum(gem_lat) / len(gem_lat)) if gem_lat else None,
            "rule_rejected": tot("gemini_prefiltered"),
            "classified": tot("gemini_classified"),
            "from_cache": tot("gemini_cached"),
            "not_qualified": tot("gemini_rejected"),
            "qualified": tot("gemini_qualified"),
            "failed": tot("gemini_failed"),
        },
        "last_call": {k: last.get(k) for k in ("at", "model", "ok", "error_type", "latency_ms",
                                               "ratelimit_remaining_requests", "ratelimit_remaining_tokens")}
        if last else None,
    }
