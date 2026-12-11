"""REST API used by the React dashboard."""

from __future__ import annotations

import csv
import io
import re
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from ..collectors import load_sources
from ..collectors.agent_reach import ALLOWED_CHANNELS, BLOCKED_CHANNELS, AgentReachClient
from ..config import Settings, get_settings
from ..db import get_db
from ..content.generator import ContentGenerator
from ..llm import GroqLLM, LLMError
from ..models import (ContentIn, GenerateIn, Label, LabelIn, LeadStatus, ManualCompleteIn, PublishIn,
                      SuppressIn)
from ..pipeline import suppression
from ..pipeline.ingest import run_collection
from ..pipeline.recency import cutoff_for
from ..publishing.service import ALL_PLATFORMS, build_publishers, complete_manual, distribute
from ..scoring.service import lead_recency, score_pending, status_after_score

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


SORTS = {"newest": ("posted_at", -1), "score": ("score.value", -1), "collected": ("collected_at", -1)}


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
    db=Depends(get_db),
    s: Settings = Depends(get_settings),
):
    flt: dict[str, Any] = {}
    if status:
        flt["status"] = status
    if not include_expired and status != LeadStatus.EXPIRED.value:
        # final recency check at display time: the window is re-applied on every
        # request, so a lead that aged out since scoring is never shown as fresh
        flt["posted_at"] = {"$gte": cutoff_for(s.recency_days)}
        if not status:
            flt["status"] = {"$ne": LeadStatus.EXPIRED.value}
    if decision:
        flt["score.assessment.decision"] = decision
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
    return {"total": total, "page": page, "page_size": page_size, "items": jsonable(list(cur))}


@router.get("/leads/{lead_id}")
def get_lead(lead_id: str, db=Depends(get_db), s: Settings = Depends(get_settings)):
    doc = db.leads.find_one({"_id": _oid(lead_id)}, {"extra.simhash": 0})
    if not doc:
        raise HTTPException(404, "lead not found")
    doc["recency_now"] = lead_recency(doc, s).as_dict()
    return jsonable(doc)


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


def _locked(fn, *args, **kw):
    if not _job_lock.acquire(blocking=False):
        return
    try:
        fn(*args, **kw)
    finally:
        _job_lock.release()


@router.post("/collect")
def trigger_collect(bg: BackgroundTasks, sources: Optional[list[str]] = None,
                    db=Depends(get_db), s: Settings = Depends(get_settings)):
    if _job_lock.locked():
        raise HTTPException(409, "a collection or scoring job is already running")
    bg.add_task(_locked, run_collection, db, s, sources)
    return {"ok": True, "message": "collection started"}


@router.post("/score")
def trigger_score(bg: BackgroundTasks, rescore: bool = False,
                  db=Depends(get_db), s: Settings = Depends(get_settings)):
    if _job_lock.locked():
        raise HTTPException(409, "a collection or scoring job is already running")
    bg.add_task(_locked, score_pending, db, s, 500, rescore)
    return {"ok": True, "message": "scoring started"}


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
                 db=Depends(get_db), s: Settings = Depends(get_settings)):
    """Leads with their classification. Every row passes the recency gate again
    at export time; anything that aged out is dropped."""
    flt: dict[str, Any] = {"score": {"$ne": None}}
    if decision != "any":
        flt["score.assessment.decision"] = decision
    rows = []
    for d in db.leads.find(flt).sort("posted_at", -1):
        rec = lead_recency(d, s)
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
    llm = GroqLLM(s)
    return {"provider": "groq", "configured": llm.configured(), "model": s.groq_model,
            "scoring_model": llm.model_for("scoring"), "content_model": llm.model_for("content"),
            "scoring_backend": s.scoring_backend}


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
