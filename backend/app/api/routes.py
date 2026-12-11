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
from ..models import Label, LabelIn, LeadStatus, SuppressIn
from ..pipeline import suppression
from ..pipeline.ingest import run_collection
from ..scoring.service import score_pending, status_after_score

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
    db=Depends(get_db),
):
    flt: dict[str, Any] = {}
    if status:
        flt["status"] = status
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
def get_lead(lead_id: str, db=Depends(get_db)):
    doc = db.leads.find_one({"_id": _oid(lead_id)}, {"extra.simhash": 0})
    if not doc:
        raise HTTPException(404, "lead not found")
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
def export_labels(fmt: str = Query("csv", pattern="^(csv|json)$"), db=Depends(get_db)):
    """Verified labels for training/evaluating the scorer (proposal Stage 4 phase ii)."""
    rows = []
    for d in db.leads.find({"label": {"$ne": None}}):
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
