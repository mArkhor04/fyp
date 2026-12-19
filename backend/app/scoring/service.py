"""Scoring service: recency gate -> pre-filter -> cache -> Groq (batched) -> rules -> status.

Order of operations
-------------------
1. Recency (deterministic): each lead is re-checked against the time window it
   was collected under (`collection_window`, else RECENCY_DAYS). Outside ->
   `expired`, never sent to Groq.
2. Pre-filter (deterministic, PREFILTER_ENABLED): explicit job-seeker labels,
   decisive self-promotion without any hiring request, and English posts with
   neither hiring language nor a technical topic are rejected without Groq.
3. Cache: a previous Groq answer for the same post text under the same analysis
   configuration (model + prompt + services + text cut) is reused.
4. Groq, GROQ_BATCH_SIZE posts per request; a post missing from a batch answer
   is retried alone once.
5. assessment.finalize() validates every answer and makes the decision.

Backends (SCORING_BACKEND)
--------------------------
llm (default)  Groq only. Without GROQ_API_KEY scoring refuses to run (LLMNotConfigured).
auto           Groq if GROQ_API_KEY is set, otherwise the heuristic - logged as a WARNING
               and recorded on the run (`groq_skipped_reason`), never silent.
heuristic      rule-based only (no API calls).

Groq failure policy
-------------------
* rate limit / quota / timeout / outage / auth / unknown model: stop calling Groq
  for this run, leave the remaining leads pending (retried next run).
* invalid answer for a post: that post falls back to the heuristic, flagged
  `llm_fallback` and counted as a fallback.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional

from ..config import Settings
from ..llm import GroqLLM, LLMError, LLMInvalidResponse, LLMNotConfigured, LLMRequestTooLarge
from ..llm.usage import UsageTracker
from ..models import LeadStatus
from ..pipeline.progress import Progress, progress_for
from ..pipeline.recency import RecencyResult, TimeWindow, check_recency
from . import heuristic
from .assessment import finalize
from .llm import GroqScorer, to_score
from .screening import PASSABLE, effective_threshold, gate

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


def lead_window(lead: dict, settings: Settings, window: Optional[TimeWindow] = None) -> TimeWindow:
    if lead.get("collection_window"):
        return TimeWindow.from_dict(lead["collection_window"], settings.recency_days)
    return window or TimeWindow.last_days(settings.recency_days)


def lead_recency(lead: dict, settings: Settings, now: Optional[datetime] = None,
                 window: Optional[TimeWindow] = None) -> RecencyResult:
    """Check a stored lead. `window` (the user's current view) overrides the lead's own
    collection window when given; otherwise the collection window (or RECENCY_DAYS) applies."""
    w = window or lead_window(lead, settings)
    return check_recency(lead.get("posted_at"), w, now, lead_date_source(lead))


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
    """Mark every stored lead whose publication date left its collection window as expired."""
    n = 0
    q = {"status": {"$nin": FINAL_STATUSES + [LeadStatus.EXPIRED.value]}}
    for lead in db.leads.find(q, {"posted_at": 1, "date_source": 1, "extra": 1, "collection_window": 1}):
        rec = lead_recency(lead, settings, now)
        if not rec.valid:
            db.leads.update_one({"_id": lead["_id"]}, {"$set": {
                "status": LeadStatus.EXPIRED.value, "recency": rec.as_dict()}})
            decisions.info("expired lead=%s reason=%s published=%s", lead["_id"], rec.reason,
                           rec.published_at.isoformat() if rec.published_at else None)
            n += 1
    return n


def _rules(settings: Settings) -> dict:
    return dict(qualify_threshold=settings.qualify_threshold, uncertain_threshold=settings.uncertain_threshold,
                min_confidence=settings.min_confidence)


def _gate_score(lead: dict, rec: RecencyResult, settings: Settings, scorer: str, raw: dict | None = None):
    """Deterministic decision without Groq (expired or pre-filtered)."""
    a = finalize(raw or {}, lead, rec, scorer=scorer, **_rules(settings))
    return to_score(a, scorer)


def _filtered_raw(h: dict) -> dict:
    """Assessment input for a post the heuristic gate filtered (never sent to Groq)."""
    intent = {"job_seeker": "offering_services", "employment_ad": "hiring_employee",
              "discussion": "discussion"}.get(h.get("classification"), "other")
    return {"intent": intent, "confidence": 0.9, "author_role": "other",
            "reasoning": f"Not sent to Groq. {h.get('explanation', '')}. "
                         + "; ".join((h.get("reasons") or [])[:4])}


def _prefilter_raw(reason: str) -> dict:
    seeker = reason.startswith("job seeker")
    return {"intent": "offering_services" if seeker else "other",
            "lead_type": "job_seeker" if seeker else "not_a_lead",
            "author_role": "job_seeker" if seeker else "other", "confidence": 0.9,
            "reasoning": f"Rejected before Groq: {reason}."}


def cache_key(scorer: GroqScorer, lead: dict) -> str:
    content = f"{(lead.get('title') or '')[:300]}\n{scorer.post_text(lead)}"
    return hashlib.sha256(f"{scorer.config_hash()}|{content}".encode()).hexdigest()


def _gemini_post_text(lead: dict, settings: Settings) -> str:
    from .llm import clean_for_llm

    title, body = (lead.get("title") or "").strip(), lead.get("text") or ""
    text = body if body.startswith(title) else f"{title}\n{body}"
    return clean_for_llm(text)[: max(200, int(settings.groq_max_post_chars))]


def _gemini_raw(c: dict) -> dict:
    """Assessment input for a post Gemini did not qualify (never sent to Groq)."""
    intent = {"seller": "offering_services"}.get(c.get("poster_role"), "other")
    if c.get("engagement_type") == "full_time_job":
        intent = "hiring_employee"
    return {"intent": intent, "confidence": c.get("confidence_score", 0.9), "author_role": "other",
            "reasoning": f"Not sent to Groq - Gemini: {c.get('reasoning', '')} (role {c.get('poster_role')}, "
                         f"engagement {c.get('engagement_type')})"}


def _gemini_stage(db, settings: Settings, to_groq: list, done: dict, progress, save, gemini=None) -> list:
    """Rule pre-filter + Gemini classification. Returns the posts Gemini qualified (-> Groq).
    Posts whose Gemini call failed stay pending (retried next run), never silently rejected."""
    from .gemini_filter import GeminiClassifier, prefilter_reason

    clf = gemini or GeminiClassifier(settings, usage_sink=UsageTracker(db).record)
    if not settings.gemini_enabled or not clf.configured():
        progress.event("gemini", "Gemini buyer filter skipped: " + (
            "GEMINI_ENABLED=false" if not settings.gemini_enabled else "GEMINI_API_KEY is not set in backend/.env")
            + f" - {len(to_groq)} post(s) go straight to Groq", level="warning")
        return to_groq
    now = datetime.now(timezone.utc)
    survivors, need = [], []

    def decide(item, c: dict, meta: dict) -> None:
        lead, rec, key = item
        record = {**c, **meta, "at": now}
        if c.get("is_qualified_lead"):
            done["gemini_qualified"] += 1
            db.leads.update_one({"_id": lead["_id"]}, {"$set": {"gemini": record}})
            survivors.append(item)
        else:
            done["gemini_rejected"] += 1
            sc = _gate_score(lead, rec, settings, "gemini", _gemini_raw(c))
            sc.assessment["gemini"] = record
            save(lead, sc, rec, ai_status="gemini_rejected")
            db.leads.update_one({"_id": lead["_id"]}, {"$set": {"gemini": record}})

    for item in to_groq:
        lead, rec, _ = item
        text = _gemini_post_text(lead, settings)
        reason = prefilter_reason(text)
        if reason:
            done["gemini_prefiltered"] += 1
            sc = _gate_score(lead, rec, settings, "gemini-prefilter",
                             {"intent": "offering_services" if reason.startswith("seller") else "other",
                              "confidence": 0.9, "reasoning": f"Not sent to Gemini or Groq: {reason}"})
            save(lead, sc, rec, ai_status="prefilter_rejected")
            db.leads.update_one({"_id": lead["_id"]}, {"$set": {"gemini": {"prefilter": reason, "at": now}}})
            continue
        gkey = clf.cache_key(text)
        hit = db.gemini_cache.find_one({"key": gkey})
        if hit:
            done["gemini_cached"] += 1
            decide(item, hit["classification"], {"model": hit.get("model"), "cached": True})
            continue
        need.append((item, text, gkey))

    progress.event("gemini", f"Gemini buyer filter: {done['gemini_prefiltered']} post(s) rejected by the rule "
                             f"pre-filter, {done['gemini_cached']} answered from cache, {len(need)} sent to "
                             f"Gemini ({clf.model}, up to {settings.gemini_max_workers} at a time)",
                   current=0, total=len(need))
    chunk = max(1, int(settings.gemini_max_workers)) * 2
    for start in range(0, len(need), chunk):
        part = need[start:start + chunk]
        results = clf.classify_many([t for _, t, _ in part])
        for (item, text, gkey), res in zip(part, results):
            if not res.ok:
                done["gemini_failed"] += 1
                done["deferred"] += 1
                db.leads.update_one({"_id": item[0]["_id"]}, {"$set": {
                    "ai_status": "pending", "gemini": {"error": res.error, "at": now}}})
                continue
            done["gemini_classified"] += 1
            c = res.classification.model_dump()
            db.gemini_cache.update_one({"key": gkey}, {"$set": {"key": gkey, "classification": c, "model": res.model,
                                                                "created_at": now}}, upsert=True)
            decide(item, c, {"model": res.model, "cached": False, "tokens": res.total_tokens})
        progress.event("gemini", f"Gemini classified {min(start + chunk, len(need))}/{len(need)} post(s): "
                                 f"{done['gemini_qualified']} qualified buyers so far, {done['gemini_rejected']} "
                                 f"not qualified, {done['gemini_failed']} failed",
                       current=min(start + chunk, len(need)), total=len(need),
                       level="warning" if done["gemini_failed"] else "info")
        if not any(r.ok for r in results) and start + chunk < len(need):
            # every call in this chunk failed after retries (quota / outage): stop instead of
            # waiting through the backoff for each remaining post; they stay pending
            rest = need[start + chunk:]
            for item, _, _ in rest:
                db.leads.update_one({"_id": item[0]["_id"]}, {"$set": {"ai_status": "pending"}})
            done["gemini_failed"] += len(rest)
            done["deferred"] += len(rest)
            progress.event("gemini", f"Gemini stopped answering ({results[-1].error}); {len(rest)} remaining "
                                     "post(s) stay pending for the next run", level="error")
            break
    progress.event("gemini", f"{len(survivors)} post(s) qualified by Gemini go on to Groq"
                             + (f"; {done['gemini_failed']} failed Gemini call(s) stay pending for the next run"
                                if done["gemini_failed"] else ""), current=len(need), total=len(need))
    return survivors


def make_scorer(db, settings: Settings) -> GroqScorer:
    tracker = UsageTracker(db)
    return GroqScorer(settings, GroqLLM(settings, usage_sink=tracker.record, budget_used=tracker.tokens_today))


def score_pending(db, settings: Settings, limit: int = 200, rescore: bool = False,
                  llm: GroqScorer | None = None, now: Optional[datetime] = None,
                  window: Optional[TimeWindow] = None, run_id=None,
                  progress: Optional[Progress] = None, gemini=None) -> dict:
    """Score pending leads. `progress` receives an event at every real step.
    `gemini`: a GeminiClassifier (tests); by default one is built from settings."""
    progress = progress or progress_for(db, run_id)
    progress.event("score_init", "Initializing lead scoring" + (" (re-scoring all leads)" if rescore else ""))
    threshold = effective_threshold(db, settings)
    # Unscored leads, plus leads the gate filtered earlier whose heuristic score now clears a
    # LOWERED threshold. Leads already analyzed are not touched (their Groq answers are kept).
    q: dict = {} if rescore else {"$or": [
        {"score": None},
        {"ai_status": "filtered", "heuristic.score": {"$gte": threshold},
         "heuristic.classification": {"$in": list(PASSABLE)}}]}
    q["status"] = {"$nin": FINAL_STATUSES}

    mode = settings.scoring_backend
    scorer = llm or make_scorer(db, settings)
    groq_ready = scorer.available()
    skipped_reason = None
    if mode == "llm" and not groq_ready:
        progress.event("score_init", "Groq is not configured: GROQ_API_KEY is missing in backend/.env",
                       level="error")
        raise LLMNotConfigured("SCORING_BACKEND=llm but GROQ_API_KEY is not set in backend/.env "
                               "(.env.example is only a template and is never loaded)")
    use_llm = mode in ("llm", "auto") and groq_ready
    if mode == "auto" and not groq_ready:
        skipped_reason = "GROQ_API_KEY not set: scored with the heuristic (SCORING_BACKEND=auto)"
        log.warning(skipped_reason)

    done = {"scored": 0, "llm": 0, "heuristic": 0, "fallbacks": 0, "expired": 0, "deferred": 0,
            "prefiltered": 0, "cache_hits": 0, "groq_requests": 0, "heuristic_evaluated": 0, "eligible": 0,
            "threshold": threshold, "qualified": 0, "uncertain": 0, "rejected": 0,
            "gemini_prefiltered": 0, "gemini_classified": 0, "gemini_cached": 0, "gemini_rejected": 0,
            "gemini_qualified": 0, "gemini_failed": 0}
    started = datetime.now(timezone.utc)
    llm_error: Optional[str] = None

    def save(lead: dict, sc, rec: RecencyResult, cached: bool = False, ai_status: Optional[str] = None,
             h: Optional[dict] = None) -> None:
        base = sc if sc.backend in ("heuristic", "recency-gate", "prefilter", "heuristic-filter", "gemini",
                                    "gemini-prefilter") \
            else heuristic.score(lead, rec, settings)
        if cached:
            sc.assessment["from_cache"] = True
        decision = sc.assessment.get("decision")
        status = status_after_score(lead, sc.value, settings.qualify_threshold, decision, rec.valid)
        db.leads.update_one({"_id": lead["_id"]}, {"$set": {
            "score": sc.model_dump(mode="python"), "baseline_score": base.model_dump(mode="python"),
            "recency": rec.as_dict(), "status": status,
            **({"ai_status": ai_status} if ai_status else {}), **({"heuristic": h} if h else {})}})
        a = sc.assessment
        decisions.info("scored lead=%s backend=%s decision=%s score=%s intent=%s conf=%s cached=%s reasons=%s",
                       lead["_id"], sc.backend, decision, a.get("relevance_score"), a.get("intent"),
                       a.get("confidence"), cached, "; ".join(a.get("rejection_reasons") or []) or "-")
        done["scored"] += 1
        if decision in done:
            done[decision] += 1

    # ---- phase 1: recency, stage-1 heuristic gate, cache (no API calls) ---------------
    to_groq: list[tuple[dict, RecencyResult, str]] = []
    pending = list(db.leads.find(q).sort("collected_at", -1).limit(limit))
    reopened = sum(1 for x in pending if x.get("ai_status") == "filtered" and x.get("score") is not None)
    progress.event("score_fetch",
                   f"Retrieved {len(pending)} post(s) to process"
                   + (f" ({reopened} filtered earlier, now above the threshold {threshold})" if reopened else "")
                   + (" - re-scoring all leads" if rescore else ""), current=0, total=len(pending))
    if pending:
        progress.event("score_prepare", f"Preparing posts: checking publication dates, heuristic gate "
                                        f"(threshold {threshold}) and cached Groq results",
                       current=0, total=len(pending))
    for n, lead in enumerate(pending, 1):
        progress.position("score_prepare", n, len(pending))
        rec = lead_recency(lead, settings, now, None if lead.get("collection_window") else window)
        if not rec.valid:
            save(lead, _gate_score(lead, rec, settings, "recency-gate"), rec, ai_status="expired")
            done["expired"] += 1
            continue
        if not use_llm:
            sc = heuristic.score(lead, rec, settings)
            if skipped_reason:
                sc.assessment["groq_skipped_reason"] = skipped_reason
            save(lead, sc, rec, ai_status="rules_only")
            done["heuristic"] += 1
            continue
        # stage 1: heuristic gate (stored at collection; recomputed when rules/threshold changed)
        h = gate(lead, threshold)
        done["heuristic_evaluated"] += 1
        if settings.prefilter_enabled and not h["passed"]:
            save(lead, _gate_score(lead, rec, settings, "heuristic-filter", _filtered_raw(h)), rec,
                 ai_status="filtered", h=h)
            done["prefiltered"] += 1
            continue
        done["eligible"] += 1
        key = cache_key(scorer, lead)
        hit = db.llm_cache.find_one({"key": key})
        if hit:
            save(lead, scorer.finalize(hit["raw"], lead, rec), rec, cached=True, ai_status="analyzed", h=h)
            done["cache_hits"] += 1
            continue
        db.leads.update_one({"_id": lead["_id"]}, {"$set": {"heuristic": h, "ai_status": "pending"}})
        to_groq.append((lead, rec, key))

    if pending:
        if use_llm:
            progress.event(
                "score_filter",
                f"Heuristic gate: {done['heuristic_evaluated']} post(s) evaluated - {done['eligible']} eligible for "
                f"Groq, {done['prefiltered']} filtered (below {threshold} or not a client); "
                f"{done['expired']} outside the time window",
                current=len(pending) - len(to_groq), total=len(pending))
            progress.event(
                "score_filter",
                f"Skipped {done['cache_hits']} post(s) already analyzed (cached Groq results, no API call) - "
                f"{len(to_groq)} post(s) go on to the Gemini buyer filter, then Groq (text trimmed to {settings.groq_max_post_chars} "
                f"characters, {max(1, int(settings.groq_batch_size))} per request)",
                current=len(pending) - len(to_groq), total=len(pending))
        elif done["heuristic"]:
            progress.event("score_filter", f"{done['heuristic']} post(s) scored by the rule-based scorer",
                           current=len(pending), total=len(pending))
    if skipped_reason:
        progress.event("score_filter", skipped_reason, level="warning")

    # ---- phase 1b: Gemini buyer-intent filter (rules, then Gemini) before Groq ----------
    if use_llm and to_groq:
        to_groq = _gemini_stage(db, settings, to_groq, done, progress, save, gemini)

    # ---- phase 2: Groq, batched ------------------------------------------------------------
    def remember(key: str, raw: dict) -> None:
        db.llm_cache.update_one({"key": key}, {"$set": {"key": key, "raw": raw, "model": scorer.model,
                                                        "created_at": datetime.now(timezone.utc)}}, upsert=True)

    def fallback(lead: dict, rec: RecencyResult, why: str) -> None:
        log.warning("Groq gave no usable answer for lead %s (%s); using heuristic", lead["_id"], why)
        sc = heuristic.score(lead, rec, settings)
        sc.assessment["llm_fallback"] = True
        sc.assessment["llm_fallback_reason"] = why[:200]
        save(lead, sc, rec, ai_status="failed")
        done["fallbacks"] += 1
        done["heuristic"] += 1

    leads_by_id = {id(x[0]): x for x in to_groq}
    batches = list(scorer.batches([x[0] for x in to_groq]))
    n_groq, handled = len(to_groq), 0
    for b, batch in enumerate(batches, 1):
        if llm_error:
            done["deferred"] += len(batch)
            continue
        items = [leads_by_id[id(lead)] for lead in batch]
        progress.event("score_groq", f"Sending batch {b}/{len(batches)} to Groq ({len(batch)} post(s), "
                                     f"{handled}/{n_groq} analysed so far)", current=handled, total=n_groq)
        try:
            done["groq_requests"] += 1
            raws = scorer.classify_batch(batch)
        except LLMRequestTooLarge as exc:
            if len(batch) == 1:
                llm_error = f"{type(exc).__name__}: {exc}"
                done["deferred"] += 1
                progress.event("score_groq", f"A single post is too large for {scorer.model}'s per-minute limit "
                                             f"({exc.kind} {exc.limit}); scoring stopped", level="error",
                               current=handled, total=n_groq)
                continue
            raws = [None] * len(batch)  # the per-post retry below sends them one at a time
            progress.event("score_groq", f"Batch {b}/{len(batches)} is too large for {scorer.model} "
                                         f"({exc.kind} limit {exc.limit} per minute): scoring its {len(batch)} "
                                         "posts one at a time", level="warning", current=handled, total=n_groq)
        except LLMInvalidResponse as exc:
            raws = [None] * len(batch)
            if len(batch) == 1:
                fallback(items[0][0], items[0][1], str(exc))
                continue
        except LLMError as exc:
            llm_error = f"{type(exc).__name__}: {exc}"
            log.error("Groq scoring paused for this run (%s); remaining leads stay pending", llm_error)
            done["deferred"] += len(batch)
            progress.event("score_groq", f"Groq stopped answering: {llm_error[:300]}. The remaining "
                                         f"{n_groq - handled} post(s) stay unscored and are retried next time",
                           current=handled, total=n_groq, level="error")
            continue
        progress.event("score_results", f"Processing results of batch {b}/{len(batches)} and updating the database",
                       current=handled, total=n_groq)
        for (lead, rec, key), raw in zip(items, raws):
            if raw is None and llm_error is None:
                try:  # missing from the batch answer: one retry on its own
                    done["groq_requests"] += 1
                    raw = scorer.classify(lead)
                except LLMInvalidResponse as exc:
                    fallback(lead, rec, str(exc))
                    continue
                except LLMError as exc:
                    llm_error = f"{type(exc).__name__}: {exc}"
                    log.error("Groq scoring paused for this run (%s)", llm_error)
            if raw is None:
                done["deferred"] += 1
                continue
            remember(key, raw)
            save(lead, scorer.finalize(raw, lead, rec), rec, ai_status="analyzed")
            done["llm"] += 1
        handled += len(batch)
        progress.position("score_results", handled, n_groq)
        if llm_error:
            progress.event("score_groq", f"Groq stopped answering: {llm_error[:300]}", level="error",
                           current=handled, total=n_groq)

    done["expired_existing"] = expire_stale(db, settings, now)
    run = {"kind": "score", "started_at": started, "finished_at": datetime.now(timezone.utc), "totals": done,
           "backend": scorer.backend if use_llm else "heuristic"}
    if llm_error:
        run["llm_error"] = llm_error
    if skipped_reason:
        run["groq_skipped_reason"] = skipped_reason
    if run_id is not None:
        db.runs.update_one({"_id": run_id}, {"$set": {"score": run}})
    db.runs.insert_one(run)
    log.info("scoring totals: %s", done)
    progress.event(
        "score_done",
        f"Scoring completed: {done['heuristic_evaluated']} evaluated by heuristics, {done['prefiltered']} filtered, "
        f"{done['eligible']} eligible for Groq - {done['llm']} scored by Groq in {done['groq_requests']} request(s), "
        f"{done['cache_hits']} reused from cache, {done['fallbacks']} failed AI analyses"
        + (f"; Gemini: {done['gemini_prefiltered']} rule-rejected, {done['gemini_rejected']} not qualified, "
           f"{done['gemini_qualified']} qualified, {done['gemini_failed']} failed"
           if any(done[k] for k in ("gemini_prefiltered", "gemini_classified", "gemini_cached", "gemini_failed"))
           else "")
        + f"; {done['qualified']} qualified, {done['uncertain']} uncertain, {done['rejected']} rejected"
        + (f"; {done['deferred']} left unscored because Groq/Gemini stopped" if done["deferred"] else "")
        + (f"; {done['fallbacks']} fell back to the rule-based scorer" if done["fallbacks"] else ""),
        current=done["scored"], total=done["scored"] + done["deferred"],
        level="warning" if (llm_error or done["fallbacks"]) else "info")
    return done
