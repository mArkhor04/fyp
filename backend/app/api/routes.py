"""REST API used by the React dashboard."""

from __future__ import annotations

import csv
import io
import re
import threading
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlsplit

from bson import ObjectId
from bson.errors import InvalidId
from pydantic import BaseModel as _BaseModel
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from ..collectors import load_sources
from ..collectors.base import CollectorError
from ..collectors.agent_reach import ALLOWED_CHANNELS, BLOCKED_CHANNELS, AgentReachClient
from ..config import Settings, get_settings
from ..db import get_db
from ..content.generator import ContentGenerator
from ..llm import GroqLLM, LLMError
from ..models import (ContentIn, GenerateIn, Label, LabelIn, LeadStatus, ManualCompleteIn, PublishIn,
                      SuppressIn)
from ..pipeline import suppression
from ..pipeline.ingest import run_collection
from ..pipeline.recency import TimeWindow, WindowError, WINDOW_PRESETS, check_recency
from ..publishing.service import ALL_PLATFORMS, build_publishers, complete_manual, distribute
from ..collectors import build_collectors_checked
from ..collectors.catalog import lead_sources
from ..config import env_diagnostics
from ..llm.usage import UsageTracker, usage_summary
from ..models import PipelineRunIn
from ..scoring.llm import GroqScorer
from ..scoring.service import cache_key, lead_date_source, lead_recency, make_scorer, score_pending, status_after_score

router = APIRouter(prefix="/api")
_job_lock = threading.Lock()


def jsonable(doc: Any) -> Any:
    if isinstance(doc, ObjectId):
        return str(doc)
    if isinstance(doc, datetime):
        return (doc if doc.tzinfo else doc.replace(tzinfo=timezone.utc)).isoformat()
    if isinstance(doc, dict):
        return {("id" if k == "_id" else k): jsonable(v) for k, v in doc.items()}
    if isinstance(doc, list):
        return [jsonable(v) for v in doc]
    return doc


def window_from(s: Settings, window: Optional[str] = None, hours: Optional[float] = None,
                start: Optional[str] = None, end: Optional[str] = None) -> TimeWindow:
    """Validate the time window sent by the dashboard (HTTP 400 when invalid)."""
    try:
        return TimeWindow.from_request(preset=window, hours=hours, start=start, end=end,
                                       default_days=s.recency_days)
    except WindowError as exc:
        raise HTTPException(400, f"invalid time window: {exc}")


def _oid(lead_id: str) -> ObjectId:
    try:
        return ObjectId(lead_id)
    except (InvalidId, TypeError):
        raise HTTPException(404, "lead not found")


@router.get("/health")
def health():
    return {"ok": True, "time": datetime.now(timezone.utc).isoformat()}


@router.get("/stats")
def stats(db=Depends(get_db)):
    by_status = {d["_id"]: d["n"] for d in db.leads.aggregate([{"$group": {"_id": "$status", "n": {"$sum": 1}}}])}
    by_source = {d["_id"]: d["n"] for d in db.leads.aggregate([{"$group": {"_id": "$source", "n": {"$sum": 1}}}])}
    labelled = db.leads.count_documents({"label": {"$ne": None}})
    relevant = db.leads.count_documents({"label.value": True})
    last_runs = list(db.runs.find({}, {"_id": 0}).sort("started_at", -1).limit(5))
    return jsonable({
        "total": db.leads.count_documents({}),
        "by_status": by_status, "by_source": by_source,
        "labelled": labelled, "labelled_relevant": relevant,
        "suppressed_contacts": db.suppression.count_documents({}),
        "last_runs": last_runs,
    })


SORTS = {"newest": ("posted_at", -1), "score": ("score.value", -1), "collected": ("collected_at", -1),
         "heuristic": ("heuristic.score", -1)}

# Pipeline-stage filters for the lead list (two-stage scoring)
STAGES = {
    "passed": {"heuristic.passed": True},                                   # passed the heuristic gate
    "filtered": {"ai_status": "filtered"},                                  # rejected by heuristics
    "sent": {"ai_status": "analyzed"},                                      # analyzed by Groq (or its cache)
    "awaiting": {"ai_status": "pending"},                                   # eligible, waiting for Gemini/Groq
    "rule_rejected": {"ai_status": "prefilter_rejected"},                   # Gemini-stage keyword pre-filter
    "gemini_rejected": {"ai_status": "gemini_rejected"},                    # Gemini: not a qualified buyer
    "gemini_qualified": {"gemini.is_qualified_lead": True},                 # Gemini: qualified -> Groq
    "clients": {"$or": [{"ai_status": "analyzed",
                         "score.assessment.decision": {"$in": ["qualified", "uncertain"]}},
                        {"ai_status": "pending", "heuristic.classification": "potential_client"}]},
    "not_clients": {"$or": [{"heuristic.classification": {"$in": ["job_seeker", "employment_ad",
                                                                  "discussion", "irrelevant"]}},
                            {"ai_status": {"$in": ["prefilter_rejected", "gemini_rejected"]}},
                            {"ai_status": "analyzed", "score.assessment.decision": "rejected"}]},
}


@router.get("/leads")
def list_leads(
    status: Optional[str] = None,
    source: Optional[str] = None,
    q: Optional[str] = Query(None, max_length=100),
    labelled: Optional[bool] = None,
    min_score: Optional[float] = Query(None, ge=0, le=1),
    sort: str = "score",
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    include_expired: bool = False,
    decision: Optional[str] = Query(None, pattern="^(qualified|uncertain|rejected)$"),
    stage: Optional[str] = Query(None, pattern="^(passed|filtered|sent|awaiting|rule_rejected|gemini_rejected|gemini_qualified|clients|not_clients)$"),
    window: Optional[str] = Query(None, description="preset: " + ", ".join(WINDOW_PRESETS)),
    hours: Optional[float] = Query(None, gt=0),
    start: Optional[str] = None,
    end: Optional[str] = None,
    db=Depends(get_db),
    s: Settings = Depends(get_settings),
):
    flt: dict[str, Any] = {}
    if status:
        flt["status"] = status
    w = window_from(s, window, hours, start, end)
    if not include_expired and status != LeadStatus.EXPIRED.value:
        # final recency check at display time, in the database query: the selected
        # window is applied to the ORIGINAL publication time on every request, so a
        # lead that aged out since it was collected is never shown as fresh
        flt.update(w.mongo_filter())
        flt["date_source"] = {"$nin": ["search_index", "updated", "retrieved", "unknown"]}
        if not status:
            flt["status"] = {"$ne": LeadStatus.EXPIRED.value}
    if decision:
        flt["score.assessment.decision"] = decision
    if stage:
        flt.setdefault("$and", []).append(STAGES[stage])
    if source:
        flt["source"] = source
    if labelled is not None:
        flt["label"] = {"$ne": None} if labelled else None
    if min_score is not None:
        flt["score.value"] = {"$gte": min_score}
    if q:
        rx = {"$regex": re.escape(q), "$options": "i"}
        flt["$or"] = [{"title": rx}, {"text": rx}, {"company": rx}]
    key, direction = SORTS.get(sort, SORTS["score"])
    total = db.leads.count_documents(flt)
    proj = {"text": 0, "extra.simhash": 0}
    cur = db.leads.find(flt, proj).sort([(key, direction), ("_id", -1)]).skip((page - 1) * page_size).limit(page_size)
    from ..scoring.final import final_summary

    items = [{**d, "final": final_summary(d)} for d in cur]
    return {"total": total, "page": page, "page_size": page_size, "window": w.describe(),
            "items": jsonable(items)}


@router.get("/leads/{lead_id}")
def get_lead(lead_id: str, db=Depends(get_db), s: Settings = Depends(get_settings)):
    doc = db.leads.find_one({"_id": _oid(lead_id)}, {"extra.simhash": 0})
    if not doc:
        raise HTTPException(404, "lead not found")
    doc["recency_now"] = lead_recency(doc, s).as_dict()
    from ..scoring.post_score import post_score_status
    doc["post_score_status"] = post_score_status(doc, s)
    from ..scoring.final import final_summary
    doc["final"] = final_summary(doc)
    return jsonable(doc)


@router.post("/leads/{lead_id}/post-score")
def score_one_post(lead_id: str, force: bool = False, db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Individual post score (Groq, this post only). Same credit-saving rules as bulk scoring:
    a post the heuristic gate filtered is NOT sent (answer: skipped + the reason), and a stored
    result is reused unless the post or configuration changed. force=true overrides both."""
    from ..llm import LLMNotConfigured
    from ..scoring.post_score import score_post

    lead = db.leads.find_one({"_id": _oid(lead_id)})
    if not lead:
        raise HTTPException(404, "lead not found")
    from ..scoring.screening import effective_threshold, gate

    h = gate(lead, effective_threshold(db, s))
    if s.prefilter_enabled and not h["passed"] and not force:
        return jsonable({"lead_id": lead_id, "skipped": True, "heuristic": h,
                         "reason": h["explanation"] + ". Not sent to Groq - use 'Score anyway' to force it."})
    g = lead.get("gemini") or {}
    if not force and lead.get("ai_status") in ("prefilter_rejected", "gemini_rejected"):
        why = (f"Rejected by the Gemini-stage keyword pre-filter ({g['prefilter']})" if g.get("prefilter")
               else f"Gemini did not qualify this post as a buyer: {g.get('reasoning', '')}")
        return jsonable({"lead_id": lead_id, "skipped": True, "heuristic": h, "gemini": g,
                         "reason": why + ". Not sent to Groq - use 'Score anyway' to force it."})
    tracker = UsageTracker(db)
    llm = GroqLLM(s, usage_sink=tracker.record, budget_used=tracker.tokens_today)
    if not llm.configured():
        raise HTTPException(400, "GROQ_API_KEY is not set in backend/.env; post scoring needs Groq")
    try:
        result = score_post(db, s, lead, llm, force=force)
    except LLMNotConfigured as exc:
        raise HTTPException(400, str(exc))
    except LLMError as exc:
        code = 503 if getattr(exc, "transient", False) else 502
        raise HTTPException(code, f"Groq could not score this post ({type(exc).__name__}): {exc}")
    return jsonable({"lead_id": lead_id, "post_score": result})


@router.post("/leads/{lead_id}/label")
def label_lead(lead_id: str, body: LabelIn, db=Depends(get_db), s: Settings = Depends(get_settings)):
    oid = _oid(lead_id)
    lead = db.leads.find_one({"_id": oid})
    if not lead:
        raise HTTPException(404, "lead not found")
    label = Label(value=body.relevant, reviewer=body.reviewer, note=body.note).model_dump(mode="python")
    lead["label"] = label
    new_status = status_after_score(lead, (lead.get("score") or {}).get("value", 0.0), s.qualify_threshold)
    db.leads.update_one({"_id": oid}, {"$set": {"label": label, "status": new_status}})
    db.labels_audit.insert_one({"lead_id": oid, **label, "previous": lead.get("label")})
    return {"ok": True, "status": new_status}


@router.delete("/leads/{lead_id}/label")
def clear_label(lead_id: str, db=Depends(get_db), s: Settings = Depends(get_settings)):
    oid = _oid(lead_id)
    lead = db.leads.find_one({"_id": oid})
    if not lead:
        raise HTTPException(404, "lead not found")
    lead["label"] = None
    sc = lead.get("score")
    new_status = status_after_score(lead, sc["value"], s.qualify_threshold) if sc else LeadStatus.NEW.value
    db.leads.update_one({"_id": oid}, {"$set": {"label": None, "status": new_status}})
    return {"ok": True, "status": new_status}


BUSY = "a collection or scoring job is already running"


def _claim_job() -> None:
    """Take the job lock in the request itself, so two clicks cannot start two jobs."""
    if not _job_lock.acquire(blocking=False):
        raise HTTPException(409, BUSY)


def _locked(fn, *args, **kw):
    """Run a background job that already holds the job lock (see _claim_job); release it after."""
    try:
        fn(*args, **kw)
    except Exception:  # background task: make the failure visible in the log
        import logging
        logging.getLogger(__name__).exception("background job %s failed", getattr(fn, "__name__", fn))
    finally:
        _job_lock.release()


@router.post("/collect")
def trigger_collect(bg: BackgroundTasks, sources: Optional[list[str]] = None,
                    db=Depends(get_db), s: Settings = Depends(get_settings)):
    _claim_job()
    bg.add_task(_locked, run_collection, db, s, sources)
    return {"ok": True, "message": "collection started"}


@router.post("/score")
def trigger_score(bg: BackgroundTasks, rescore: bool = False,
                  db=Depends(get_db), s: Settings = Depends(get_settings)):
    """'Score new': a tracked run. Poll GET /api/runs/{run_id} for live progress."""
    if s.scoring_backend == "llm" and not s.groq_api_key:
        raise HTTPException(400, "GROQ_API_KEY is not set in backend/.env (.env.example is never loaded); "
                                 "scoring would not run")
    _claim_job()
    try:
        run_id = db.runs.insert_one({"kind": "score_job", "status": "running", "stage": "queued",
                                     "rescore": rescore, "started_at": datetime.now(timezone.utc),
                                     "events": []}).inserted_id
    except Exception:
        _job_lock.release()
        raise
    bg.add_task(_locked, _score_job, db, s, run_id, rescore)
    return {"ok": True, "message": "scoring started", "run_id": str(run_id)}


def _score_job(db, s: Settings, run_id, rescore: bool) -> None:
    from ..pipeline.progress import Progress

    now = lambda: datetime.now(timezone.utc)  # noqa: E731
    progress = Progress(db, run_id)
    try:
        totals = score_pending(db, s, limit=1000, rescore=rescore, run_id=run_id, progress=progress)
        bad = totals.get("deferred") or totals.get("fallbacks")
        db.runs.update_one({"_id": run_id}, {"$set": {"score_totals": totals, "stage": "done", "finished_at": now(),
                                                     "status": "completed_with_errors" if bad else "completed"}})
    except LLMError as exc:
        db.runs.update_one({"_id": run_id}, {"$set": {"status": "failed", "stage": "done", "finished_at": now(),
                                                     "score_error": f"{type(exc).__name__}: {exc}"}})
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("scoring run failed")
        progress.event("done", f"Scoring failed: {type(exc).__name__}: {exc}", level="error")
        db.runs.update_one({"_id": run_id}, {"$set": {"status": "failed", "stage": "done", "finished_at": now(),
                                                     "error": f"{type(exc).__name__}: {exc}"}})


@router.get("/runs")
def runs(limit: int = Query(20, le=100), db=Depends(get_db)):
    return jsonable(list(db.runs.find({}, {"_id": 0}).sort("started_at", -1).limit(limit)))


@router.get("/sources")
def sources(s: Settings = Depends(get_settings)):
    return {
        "sources": [{k: v for k, v in src.items() if k != "options"} | {"options": src.get("options", {})}
                    for src in load_sources(s.sources_file)],
        "agent_reach_status": {"installed": (path := AgentReachClient(s.agent_reach_bin).path()) is not None,
                               "path": path},
        "agent_reach_policy": {
            "allowed": {k: {"actions": sorted(v["actions"]), "why": v["why"]} for k, v in ALLOWED_CHANNELS.items()},
            "blocked": BLOCKED_CHANNELS,
        },
    }


@router.post("/suppression")
def suppress(body: SuppressIn, db=Depends(get_db)):
    """Opt-out / deletion request: block forever and purge existing lead data."""
    key = suppression.add(db, body.value, body.reason)
    purged = suppression.purge_lead_data(db, body.value)
    return {"ok": True, "key": key, "purged_leads": purged}


@router.get("/labels/export")
def export_labels(fmt: str = Query("csv", pattern="^(csv|json)$"), include_expired: bool = False,
                  db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Verified labels for training/evaluating the scorer (proposal Stage 4 phase ii).
    Leads outside the recency window are left out unless include_expired=true."""
    rows = []
    for d in db.leads.find({"label": {"$ne": None}}):
        if not include_expired and not lead_recency(d, s).valid:
            continue
        rows.append({
            "id": str(d["_id"]), "source": d.get("source"), "title": d.get("title"), "text": d.get("text"),
            "keywords": ";".join(d.get("keywords") or []), "remote": d.get("remote"),
            "has_email": bool((d.get("contact") or {}).get("emails")),
            "llm_score": (d.get("score") or {}).get("value"),
            "heuristic_score": (d.get("baseline_score") or {}).get("value"),
            "label": int(bool(d["label"]["value"])), "reviewer": d["label"].get("reviewer"),
        })
    if fmt == "json":
        return rows
    buf = io.StringIO()
    fields = ["id", "source", "title", "text", "keywords", "remote", "has_email",
              "llm_score", "heuristic_score", "label", "reviewer"]
    w = csv.DictWriter(buf, fieldnames=fields)
    w.writeheader()
    w.writerows(rows)
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=labels.csv"})


# ---- qualified-lead export (final recency validation) -------------------------

LEAD_EXPORT_FIELDS = ["id", "decision", "relevance_score", "confidence", "lead_type", "intent",
                      "technical_category", "project_description", "hiring_evidence", "reasoning",
                      "publication_date", "source", "source_url", "title", "text", "emails", "scorer"]


@router.get("/leads/export/all")
def export_leads(fmt: str = Query("csv", pattern="^(csv|json)$"),
                 decision: str = Query("qualified", pattern="^(qualified|uncertain|rejected|any)$"),
                 window: Optional[str] = None, hours: Optional[float] = Query(None, gt=0),
                 start: Optional[str] = None, end: Optional[str] = None,
                 db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Leads with their classification. Every row passes the recency gate again
    at export time; anything that aged out is dropped."""
    flt: dict[str, Any] = {"score": {"$ne": None}}
    if decision != "any":
        flt["score.assessment.decision"] = decision
    w = window_from(s, window, hours, start, end) if (window or hours or start) else None
    rows = []
    for d in db.leads.find(flt).sort("posted_at", -1):
        rec = lead_recency(d, s, window=w)
        if not rec.valid:
            continue
        a = (d.get("score") or {}).get("assessment") or {}
        rows.append({
            "id": str(d["_id"]), "decision": a.get("decision"), "relevance_score": a.get("relevance_score"),
            "confidence": a.get("confidence"), "lead_type": a.get("lead_type"), "intent": a.get("intent"),
            "technical_category": a.get("technical_category"), "project_description": a.get("project_description"),
            "hiring_evidence": a.get("hiring_evidence"), "reasoning": a.get("reasoning"),
            "publication_date": rec.published_at.isoformat() if rec.published_at else None,
            "source": d.get("source"), "source_url": d.get("url") or d.get("canonical_url"),
            "title": d.get("title"), "text": d.get("text"),
            "emails": ";".join((d.get("contact") or {}).get("emails") or []), "scorer": a.get("scorer"),
        })
    if fmt == "json":
        return rows
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=LEAD_EXPORT_FIELDS)
    w.writeheader()
    w.writerows(rows)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=leads.csv"})


# ---- LLM ------------------------------------------------------------------------

@router.get("/llm/status")
def llm_status(s: Settings = Depends(get_settings)):
    """Configuration only (no API call). Use /api/llm/health for a real request."""
    llm = GroqLLM(s)
    return {"provider": "groq", "configured": llm.configured(), "model": s.groq_model,
            "scoring_model": llm.model_for("scoring"), "content_model": llm.model_for("content"),
            "scoring_backend": s.scoring_backend, "batch_size": s.groq_batch_size,
            "prefilter_enabled": s.prefilter_enabled, "daily_token_budget": s.groq_daily_token_budget,
            "environment": env_diagnostics(s)}


@router.get("/llm/gemini/status")
def gemini_status(s: Settings = Depends(get_settings)):
    """Gemini buyer-filter configuration (no API call, never the key itself)."""
    return {"provider": "gemini", "configured": bool(s.gemini_api_key), "enabled": s.gemini_enabled,
            "model": s.gemini_model, "temperature": s.gemini_temperature, "max_workers": s.gemini_max_workers,
            "min_interval_seconds": s.gemini_min_interval_seconds, "max_retries": s.gemini_max_retries}


@router.post("/llm/gemini/health")
def gemini_health(db=Depends(get_db), s: Settings = Depends(get_settings)):
    """ONE real Gemini request (a sample buyer post) to verify the key, model and JSON schema."""
    from ..scoring.gemini_filter import SAMPLE_POSTS, GeminiClassifier

    clf = GeminiClassifier(s, usage_sink=UsageTracker(db).record)
    if not clf.configured():
        return {"ok": False, "configured": False, "model": s.gemini_model,
                "error": "GEMINI_API_KEY is not set in backend/.env"}
    import time as _t
    t0 = _t.monotonic()
    r = clf.classify(SAMPLE_POSTS["genuine freelance buyer"])
    return jsonable({"ok": r.ok, "configured": True, "model": r.model, "attempts": r.attempts,
                     "latency_ms": int((_t.monotonic() - t0) * 1000), "total_tokens": r.total_tokens,
                     "error": r.error, "classification": r.classification.model_dump()})


@router.post("/llm/health")
def llm_health(db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Makes ONE real, minimal request to Groq and reports model, status, latency and tokens."""
    tracker = UsageTracker(db)
    out = GroqLLM(s, usage_sink=tracker.record, budget_used=tracker.tokens_today).health_check()
    out["environment"] = env_diagnostics(s)
    return jsonable(out)


@router.get("/llm/usage")
def llm_usage(days: int = Query(30, ge=1, le=365), db=Depends(get_db)):
    from datetime import timedelta
    return jsonable(usage_summary(db, datetime.now(timezone.utc) - timedelta(days=days)))


# ---- stage-1 heuristic threshold -------------------------------------------------------

@router.get("/settings/heuristic")
def get_heuristic_settings(preview: Optional[int] = Query(None, ge=0, le=100), db=Depends(get_db),
                           s: Settings = Depends(get_settings)):
    """Current threshold and how the stored posts' heuristic scores are distributed, so the effect
    of another threshold (`preview`) can be seen before saving it."""
    from ..scoring.screening import PASSABLE, effective_threshold

    current = effective_threshold(db, s)
    rows = list(db.leads.find({"heuristic.score": {"$exists": True}},
                              {"heuristic.score": 1, "heuristic.classification": 1}))
    def would_pass(t):
        return sum(1 for r in rows if r["heuristic"]["score"] >= t and r["heuristic"].get("classification") in PASSABLE)
    buckets = {f"{b}-{b + 9}": 0 for b in range(0, 100, 10)}
    for r in rows:
        b = min(90, (int(r["heuristic"]["score"]) // 10) * 10)
        buckets[f"{b}-{b + 9}"] += 1
    by_class: dict[str, int] = {}
    for r in rows:
        c = r["heuristic"].get("classification", "?")
        by_class[c] = by_class.get(c, 0) + 1
    out = {"min_score": current, "default": int(s.heuristic_min_score),
           "source": "dashboard" if db.app_settings.find_one({"_id": "heuristic"}) else "env (HEURISTIC_MIN_SCORE)",
           "gate_enabled": s.prefilter_enabled, "posts_with_heuristic": len(rows),
           "would_pass_now": would_pass(current), "score_histogram": buckets, "by_classification": by_class}
    if preview is not None:
        out["preview"] = {"min_score": preview, "would_pass": would_pass(preview)}
    return out


@router.put("/settings/heuristic")
def put_heuristic_settings(body: dict, db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Save the threshold (0-100) used from now on, or {"min_score": null} to go back to .env."""
    from ..scoring.screening import set_threshold

    v = body.get("min_score")
    if v is not None:
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise HTTPException(400, "min_score must be an integer 0-100 or null")
        if not 0 <= v <= 100:
            raise HTTPException(400, "min_score must be between 0 and 100")
    set_threshold(db, v)
    return get_heuristic_settings(None, db, s)


# ---- lead sources (Agent-Reach + native) ---------------------------------------------

@router.get("/lead-sources")
def get_lead_sources(refresh: bool = False, s: Settings = Depends(get_settings)):
    """Every source the dashboard may offer, with live Agent-Reach status. Single source of truth."""
    return lead_sources(s, refresh=refresh)


@router.post("/lead-sources/x/login")
def open_x_login(request: Request, s: Settings = Depends(get_settings)):
    """Open a local desktop window for user-controlled sign-in."""
    loopback = {"localhost", "127.0.0.1", "::1"}
    origin = urlsplit(request.headers.get("origin", ""))
    if (request.client is None or request.client.host not in loopback
            or request.url.hostname not in loopback
            or origin.scheme not in {"http", "https"} or origin.hostname not in loopback):
        raise HTTPException(403, "Open X sign-in from the dashboard on the computer running the API.")
    try:
        AgentReachClient(s.agent_reach_bin, max(180, s.agent_reach_timeout)).open_x_login()
    except CollectorError as exc:
        raise HTTPException(502, str(exc)) from exc
    return {"opened": True}


@router.post("/lead-sources/{source_id}/test")
def test_lead_source(source_id: str, window: Optional[str] = None, hours: Optional[float] = Query(None, gt=0),
                     start: Optional[str] = None, end: Optional[str] = None,
                     s: Settings = Depends(get_settings)):
    """Run ONE source live with a tiny query (nothing is stored, Groq is not called) and report
    what came back and what the recency gate would do with each item."""
    w = window_from(s, window, hours, start, end)
    collectors, problems = build_collectors_checked(s, [source_id])
    if problems:
        raise HTTPException(409, f"{source_id}: {problems[source_id]}")
    c = collectors[0]
    c.window = w
    o = dict(c.options)
    if o.get("queries"):
        o["queries"] = o["queries"][:1]
    if o.get("nodes"):
        o["nodes"] = o["nodes"][:1]
    o["limit"] = min(int(o.get("limit", 5)), 5)
    o["max_reads"] = min(int(o.get("max_reads", 3)), 3)
    c.options = o
    items, error = [], None
    started = datetime.now(timezone.utc)
    try:
        for raw in c.collect():
            rec = check_recency(raw.posted_at, w, date_source=raw.date_source or "unknown")
            items.append({"title": (raw.title or "")[:120], "url": raw.url,
                          "published_at": raw.posted_at, "date_source": raw.date_source,
                          "recency": rec.reason})
            if len(items) >= 5:
                break
    except Exception as exc:  # report, never crash the API
        error = f"{type(exc).__name__}: {exc}"
    return jsonable({"source": source_id, "ok": error is None, "error": error, "window": w.describe(),
                     "elapsed_ms": int((datetime.now(timezone.utc) - started).total_seconds() * 1000),
                     "items": items, "accepted": sum(1 for i in items if i["recency"] == "ok")})


# ---- pipeline run: selected sources + time window -> collect -> Groq -> store -------------

def _pipeline(db, s: Settings, run_id, sources: list[str], w: TimeWindow, score: bool,
              keywords: Optional[list[str]] = None) -> None:
    from ..pipeline.progress import Progress

    now = lambda: datetime.now(timezone.utc)  # noqa: E731
    progress = Progress(db, run_id)  # one sequence of events for the whole run
    try:
        rep = run_collection(db, s, only=sources, window=w, run_id=run_id, progress=progress, keywords=keywords)
        update: dict[str, Any] = {"collect_totals": rep.totals(),
                                  "source_errors": {k: v.error for k, v in rep.sources.items() if v.error}}
        if score:
            db.runs.update_one({"_id": run_id}, {"$set": update})
            try:
                update["score_totals"] = score_pending(db, s, limit=1000, window=w, run_id=run_id, progress=progress)
            except LLMError as exc:
                update["score_error"] = f"{type(exc).__name__}: {exc}"
        status = "completed_with_errors" if (update.get("score_error") or update["source_errors"]) else "completed"
        db.runs.update_one({"_id": run_id}, {"$set": {**update, "status": status, "stage": "done",
                                                     "finished_at": now()}})
    except Exception as exc:
        import logging
        logging.getLogger(__name__).exception("pipeline run failed")
        progress.event("done", f"Run failed: {type(exc).__name__}: {exc}", level="error")
        db.runs.update_one({"_id": run_id}, {"$set": {"status": "failed", "stage": "done",
                                                     "error": f"{type(exc).__name__}: {exc}",
                                                     "finished_at": now()}})


@router.post("/pipeline/run")
def run_pipeline(body: PipelineRunIn, bg: BackgroundTasks, db=Depends(get_db), s: Settings = Depends(get_settings)):
    """The dashboard's "Run collection": only the selected sources, only the selected window."""
    from ..collectors import keywords as kwmod

    w = window_from(s, body.window, body.hours, body.start, body.end)
    try:
        keywords = kwmod.validate_keywords(body.keywords)
    except kwmod.KeywordError as exc:
        raise HTTPException(400, f"keywords: {exc}")
    known = {e["id"]: e for e in lead_sources(s)["sources"]}
    unknown = [x for x in body.sources if x not in known]
    if unknown:
        raise HTTPException(400, f"unknown source(s): {', '.join(unknown)}")
    _claim_job()
    try:
        run_id = db.runs.insert_one({"kind": "pipeline", "status": "running", "stage": "queued",
                                     "sources": body.sources, "keywords": keywords, "window": w.to_dict(),
                                     "window_label": w.describe(),
                                     "started_at": datetime.now(timezone.utc), "events": []}).inserted_id
        kwmod.remember(db, keywords, datetime.now(timezone.utc))
    except Exception:
        _job_lock.release()
        raise
    bg.add_task(_locked, _pipeline, db, s, run_id, body.sources, w, body.score, keywords)
    not_ready = {x: known[x]["status"] for x in body.sources if known[x]["status"] != "ready"}
    return {"ok": True, "run_id": str(run_id), "window": w.describe(), "not_ready": not_ready,
            "keywords": keywords}


# ---- collection keywords ---------------------------------------------------------------------

class KeywordPlanIn(_BaseModel):
    sources: list[str] = []
    keywords: list[str] = []


@router.get("/collection/keywords")
def collection_keywords(db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Defaults (config/sources.yaml), the previous run's keywords and the keyword history."""
    from ..collectors import keywords as kwmod

    defaults = kwmod.default_keywords(s.sources_file)
    last = kwmod.last_used(db)
    return jsonable({"defaults": defaults, "last_used": last, "initial": defaults if last is None else last,
                     "history": kwmod.history(db), "max_keywords": kwmod.MAX_KEYWORDS,
                     "max_length": kwmod.MAX_LEN})


@router.post("/collection/keywords/plan")
def collection_keyword_plan(body: KeywordPlanIn, s: Settings = Depends(get_settings)):
    """What each selected source will do with these keywords (no network call): search with
    the listed queries, filter its posts (cannot search), or use its built-in queries."""
    from ..collectors import keywords as kwmod
    from ..collectors import load_sources

    try:
        keywords = kwmod.validate_keywords(body.keywords)
    except kwmod.KeywordError as exc:
        raise HTTPException(400, f"keywords: {exc}")
    srcs = {x["name"]: x for x in load_sources(s.sources_file)}
    out = []
    for name in body.sources:
        src = srcs.get(name)
        if src is None:
            raise HTTPException(400, f"unknown source: {name}")
        out.append({"source": name, "label": src.get("label") or name,
                    **kwmod.plan_for(src["kind"], src.get("options") or {}, keywords)})
    return {"keywords": keywords, "sources": out}


@router.delete("/collection/keywords/history")
def forget_keyword(keyword: str = Query(..., min_length=1), db=Depends(get_db)):
    from ..collectors import keywords as kwmod

    if not kwmod.forget(db, keyword):
        raise HTTPException(404, "keyword not in history")
    return {"ok": True}


@router.get("/runs/active")
def active_run(db=Depends(get_db)):
    """The collection/scoring run in progress, if any (so a reloaded page can resume showing it)."""
    doc = db.runs.find_one({"status": "running", "kind": {"$in": ["pipeline", "score_job"]}},
                           {"events": 0}, sort=[("started_at", -1)])
    return jsonable({"active": doc is not None and _job_lock.locked(), "run": doc})


@router.get("/runs/{run_id}")
def get_run(run_id: str, after: int = Query(0, ge=0, description="only events with seq > after"),
            db=Depends(get_db)):
    """Run status + live progress. Pass ?after=<last seq seen> to receive only new events."""
    doc = db.runs.find_one({"_id": _oid(run_id)})
    if not doc:
        raise HTTPException(404, "run not found")
    doc["events"] = [e for e in (doc.get("events") or []) if e.get("seq", 0) > after]
    return jsonable(doc)


# ---- lead deletion -------------------------------------------------------------------------

DELETE_ALL_TOKEN = "DELETE_ALL_LEADS"


@router.delete("/leads/{lead_id}")
def delete_lead(lead_id: str, db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Permanently delete one lead and its label history; it will not be collected again."""
    oid = _oid(lead_id)
    lead = db.leads.find_one({"_id": oid})
    if not lead:
        raise HTTPException(404, "lead not found")
    db.deleted_leads.update_one(
        {"source_id_key": f"{lead['source']}\x00{lead['source_id']}"},
        {"$set": {"source_id_key": f"{lead['source']}\x00{lead['source_id']}",
                  "fingerprint": lead.get("fingerprint"), "deleted_at": datetime.now(timezone.utc)}},
        upsert=True)
    db.llm_cache.delete_one({"key": cache_key(GroqScorer(s), lead)})
    audits = db.labels_audit.delete_many({"lead_id": oid}).deleted_count
    res = db.leads.delete_one({"_id": oid})
    if res.deleted_count != 1:
        raise HTTPException(500, "lead could not be deleted")
    return {"ok": True, "deleted": 1, "label_history_deleted": audits}


@router.delete("/leads")
def delete_all_leads(confirm: str = Query("", description=f"must be exactly {DELETE_ALL_TOKEN}"),
                     db=Depends(get_db)):
    """Permanently delete ALL leads and data derived from them (label history, collected raw
    items, cached Groq classifications). Runs, usage statistics, suppression list, content and
    publications are kept. Requires ?confirm=DELETE_ALL_LEADS."""
    if confirm != DELETE_ALL_TOKEN:
        raise HTTPException(400, f"refusing to delete all leads: pass confirm={DELETE_ALL_TOKEN}")
    if _job_lock.locked():
        raise HTTPException(409, "a collection or scoring job is running; try again when it finishes")
    out = {"leads": db.leads.delete_many({}).deleted_count,
           "label_history": db.labels_audit.delete_many({}).deleted_count,
           "raw_items": db.raw_items.delete_many({}).deleted_count,
           "cached_classifications": db.llm_cache.delete_many({}).deleted_count}
    return {"ok": True, "deleted": out}


# ---- content distribution -----------------------------------------------------------

def _content(db, content_id: str) -> dict:
    doc = db.content.find_one({"_id": _oid(content_id)})
    if not doc:
        raise HTTPException(404, "content not found")
    return doc


@router.get("/publishing/platforms")
def publishing_platforms(s: Settings = Depends(get_settings)):
    return {"dry_run": s.publish_dry_run,
            "platforms": [p.status() for p in build_publishers(s).values()]}


@router.post("/content")
def create_content(body: ContentIn, db=Depends(get_db)):
    now = datetime.now(timezone.utc)
    doc = {**body.model_dump(), "created_at": now, "updated_at": now}
    doc["_id"] = db.content.insert_one(doc).inserted_id
    return jsonable(doc)


@router.get("/content")
def list_content(limit: int = Query(50, le=200), db=Depends(get_db)):
    return jsonable(list(db.content.find().sort("created_at", -1).limit(limit)))


@router.get("/content/{content_id}")
def get_content(content_id: str, db=Depends(get_db)):
    doc = _content(db, content_id)
    doc["publications"] = list(db.publications.find({"content_id": doc["_id"]}).sort("attempted_at", -1))
    return jsonable(doc)


@router.post("/content/{content_id}/generate")
def generate_content(content_id: str, body: GenerateIn, db=Depends(get_db), s: Settings = Depends(get_settings)):
    doc = _content(db, content_id)
    try:
        variants = ContentGenerator(s).generate(doc["title"], doc.get("body") or "", body.platforms, doc.get("url"))
    except LLMError as exc:
        raise HTTPException(503 if getattr(exc, "transient", False) else 502, f"content generation failed: {exc}")
    merged = {**(doc.get("variants") or {}), **variants}
    db.content.update_one({"_id": doc["_id"]}, {"$set": {"variants": merged,
                                                        "updated_at": datetime.now(timezone.utc)}})
    return {"ok": True, "variants": variants}


@router.put("/content/{content_id}/variants/{platform}")
def edit_variant(content_id: str, platform: str, body: dict, db=Depends(get_db)):
    if platform not in ALL_PLATFORMS:
        raise HTTPException(400, f"unknown platform {platform}")
    doc = _content(db, content_id)
    db.content.update_one({"_id": doc["_id"]}, {"$set": {f"variants.{platform}": body,
                                                        "updated_at": datetime.now(timezone.utc)}})
    return {"ok": True}


@router.post("/content/{content_id}/publish")
def publish_content(content_id: str, body: PublishIn, db=Depends(get_db), s: Settings = Depends(get_settings)):
    doc = _content(db, content_id)
    results = distribute(db, s, doc["_id"], body.platforms, force=body.force, dry_run=body.dry_run)
    return jsonable({"results": results})


@router.get("/publications")
def list_publications(status: Optional[str] = None, platform: Optional[str] = None,
                      limit: int = Query(50, le=200), db=Depends(get_db)):
    flt: dict[str, Any] = {}
    if status:
        flt["status"] = status
    if platform:
        flt["platform"] = platform
    return jsonable(list(db.publications.find(flt).sort("attempted_at", -1).limit(limit)))


@router.post("/publications/{publication_id}/complete")
def complete_publication(publication_id: str, body: ManualCompleteIn, db=Depends(get_db)):
    if not complete_manual(db, _oid(publication_id), body.external_url, body.note):
        raise HTTPException(409, "publication not found or not a pending manual task")
    return {"ok": True}
