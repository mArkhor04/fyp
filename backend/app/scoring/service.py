"""Scoring service: recency gate -> classifier (Groq or heuristic) -> decision -> status.

Order of operations for every lead
----------------------------------
1. Deterministic recency check on the stored publication date. Leads outside
   the window are marked `expired` and NEVER sent to the LLM.
2. Groq classification (scoring_backend = llm | auto-with-key), else the
   heuristic. Both go through assessment.finalize().
3. Status from the decision (qualified / uncertain / scored=rejected); a
   manual label always wins.

Groq failure policy
-------------------
* transient (rate limit / timeout / outage): stop calling Groq for this run,
  leave the remaining leads pending; they are retried on the next run.
* auth / model not found: same, logged as a configuration error.
* invalid answer for one lead: that lead falls back to the heuristic
  (backend "heuristic", flagged `llm_fallback`).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from ..config import Settings
from ..llm import LLMError, LLMInvalidResponse, LLMNotConfigured
from ..models import LeadStatus
from ..pipeline.recency import RecencyResult, check_recency
from . import heuristic
from .llm import GroqScorer, to_score

log = logging.getLogger(__name__)
decisions = logging.getLogger("leadgen.scoring")

DECISION_STATUS = {
    "qualified": LeadStatus.QUALIFIED.value,
    "uncertain": LeadStatus.UNCERTAIN.value,
    "rejected": LeadStatus.SCORED.value,
}
FINAL_STATUSES = [LeadStatus.SUPPRESSED.value, LeadStatus.CONTACTED.value]


def lead_date_source(lead: dict) -> Optional[str]:
    """Provenance of a stored lead's date. Leads stored before provenance was
    recorded are inferred conservatively from how they were collected."""
    if lead.get("date_source"):
        return lead["date_source"]
    extra = lead.get("extra") or {}
    if extra.get("agent_reach_channel") == "web":
        return "search_index"  # pre-fix Agent-Reach leads: date may be an index date
    if extra.get("feed"):
        return "updated"        # pre-fix RSS leads may carry <updated> dates
    return "platform_created"   # HN / Reddit API / GitHub: creation timestamps


def lead_recency(lead: dict, settings: Settings, now: Optional[datetime] = None) -> RecencyResult:
    return check_recency(lead.get("posted_at"), settings.recency_days, now, lead_date_source(lead))


def status_after_score(lead: dict, value: float, threshold: float, decision: Optional[str] = None,
                       recency_valid: Optional[bool] = None) -> str:
    """A manual label always wins; then the recency gate; then the decision."""
    label = lead.get("label")
    if label is not None:
        return LeadStatus.QUALIFIED.value if label.get("value") else LeadStatus.REJECTED.value
    stored = (lead.get("score") or {}).get("assessment") or {}
    if decision is None:
        decision = stored.get("decision")
        if recency_valid is None:
            recency_valid = stored.get("recency_valid")
    if recency_valid is False:
        return LeadStatus.EXPIRED.value
    if decision in DECISION_STATUS:
        return DECISION_STATUS[decision]
    return LeadStatus.QUALIFIED.value if value >= threshold else LeadStatus.SCORED.value


def expire_stale(db, settings: Settings, now: Optional[datetime] = None) -> int:
    """Mark every stored lead whose publication date left the window as expired."""
    n = 0
    q = {"status": {"$nin": FINAL_STATUSES + [LeadStatus.EXPIRED.value]}}
    for lead in db.leads.find(q, {"posted_at": 1, "date_source": 1, "extra": 1}):
        rec = lead_recency(lead, settings, now)
        if not rec.valid:
            db.leads.update_one({"_id": lead["_id"]}, {"$set": {
                "status": LeadStatus.EXPIRED.value, "recency": rec.as_dict()}})
            decisions.info("expired lead=%s reason=%s published=%s", lead["_id"], rec.reason,
                           rec.published_at.isoformat() if rec.published_at else None)
            n += 1
    return n


def _expired_score(lead: dict, rec: RecencyResult, settings: Settings):
    # Never sent to the LLM: build the assessment deterministically.
    from .assessment import finalize

    a = finalize({}, lead, rec, scorer="recency-gate", qualify_threshold=settings.qualify_threshold,
                 uncertain_threshold=settings.uncertain_threshold, min_confidence=settings.min_confidence)
    return to_score(a, "recency-gate")


def score_pending(db, settings: Settings, limit: int = 200, rescore: bool = False,
                  llm: GroqScorer | None = None, now: Optional[datetime] = None) -> dict:
    q: dict = {} if rescore else {"score": None}
    q["status"] = {"$nin": FINAL_STATUSES}

    mode = settings.scoring_backend
    llm = llm or GroqScorer(settings)
    use_llm = mode == "llm" or (mode == "auto" and llm.available())
    if mode == "llm" and not llm.available():
        raise LLMNotConfigured("SCORING_BACKEND=llm but GROQ_API_KEY is not set")

    done = {"scored": 0, "llm": 0, "heuristic": 0, "fallbacks": 0, "expired": 0, "deferred": 0,
            "qualified": 0, "uncertain": 0, "rejected": 0}
    started = datetime.now(timezone.utc)
    llm_error: Optional[str] = None

    for lead in list(db.leads.find(q).sort("collected_at", -1).limit(limit)):
        rec = lead_recency(lead, settings, now)
        sc = None
        if not rec.valid:
            sc = _expired_score(lead, rec, settings)
            done["expired"] += 1
        elif use_llm and llm_error is None:
            try:
                sc = llm.score(lead, rec)
                done["llm"] += 1
            except LLMInvalidResponse as exc:
                log.warning("Groq returned an unusable answer for lead %s: %s; using heuristic", lead["_id"], exc)
                done["fallbacks"] += 1
            except LLMError as exc:
                llm_error = f"{type(exc).__name__}: {exc}"
                log.error("Groq scoring stopped for this run (%s); remaining leads stay pending", llm_error)
        if sc is None and use_llm and llm_error is not None and rec.valid:
            done["deferred"] += 1   # retry on the next run instead of a silent downgrade
            continue
        if sc is None:
            sc = heuristic.score(lead, rec, settings)
            done["heuristic"] += 1
            if use_llm:
                sc.assessment["llm_fallback"] = True
        base = sc if sc.backend in ("heuristic", "recency-gate") else heuristic.score(lead, rec, settings)
        decision = sc.assessment.get("decision")
        status = status_after_score(lead, sc.value, settings.qualify_threshold, decision, rec.valid)
        db.leads.update_one(
            {"_id": lead["_id"]},
            {"$set": {"score": sc.model_dump(mode="python"),
                      "baseline_score": base.model_dump(mode="python"),
                      "recency": rec.as_dict(),
                      "status": status}},
        )
        a = sc.assessment
        decisions.info("scored lead=%s backend=%s decision=%s score=%s intent=%s conf=%s reasons=%s",
                       lead["_id"], sc.backend, decision, a.get("relevance_score"), a.get("intent"),
                       a.get("confidence"), "; ".join(a.get("rejection_reasons") or []) or "-")
        done["scored"] += 1
        if decision in done:
            done[decision] += 1

    done["expired_existing"] = expire_stale(db, settings, now)
    run = {"kind": "score", "started_at": started, "finished_at": datetime.now(timezone.utc), "totals": done}
    if llm_error:
        run["llm_error"] = llm_error
    db.runs.insert_one(run)
    log.info("scoring totals: %s", done)
    return done
