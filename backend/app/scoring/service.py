"""Scoring service: picks the backend, scores pending leads, applies thresholds."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from ..config import Settings
from ..models import LeadStatus
from . import heuristic
from .llm import LLMUnavailable, OllamaScorer

log = logging.getLogger(__name__)


def status_after_score(lead: dict, value: float, threshold: float) -> str:
    """A manual label always wins over the model score."""
    label = lead.get("label")
    if label is not None:
        return LeadStatus.QUALIFIED.value if label.get("value") else LeadStatus.REJECTED.value
    return LeadStatus.QUALIFIED.value if value >= threshold else LeadStatus.SCORED.value


def score_pending(db, settings: Settings, limit: int = 200, rescore: bool = False,
                  llm: OllamaScorer | None = None) -> dict:
    q = {} if rescore else {"score": None}
    q["status"] = {"$nin": [LeadStatus.SUPPRESSED.value, LeadStatus.CONTACTED.value]}

    mode = settings.scoring_backend
    llm = llm or OllamaScorer(settings)
    use_llm = mode == "llm" or (mode == "auto" and llm.available())
    if mode == "llm" and not llm.available():
        raise LLMUnavailable(f"Ollama model {settings.ollama_model} not reachable at {settings.ollama_url}")

    done = {"scored": 0, "llm": 0, "heuristic": 0, "fallbacks": 0}
    started = datetime.now(timezone.utc)
    for lead in db.leads.find(q).sort("collected_at", -1).limit(limit):
        sc = None
        if use_llm:
            try:
                sc = llm.score(lead)
                done["llm"] += 1
            except LLMUnavailable as exc:
                log.warning("LLM scoring failed for %s: %s; using heuristic", lead["_id"], exc)
                done["fallbacks"] += 1
        if sc is None:
            sc = heuristic.score(lead)
            done["heuristic"] += 1
        # Always keep the heuristic score as well: it is the comparison baseline.
        base = sc if sc.backend == "heuristic" else heuristic.score(lead)
        db.leads.update_one(
            {"_id": lead["_id"]},
            {"$set": {"score": sc.model_dump(mode="python"),
                      "baseline_score": base.model_dump(mode="python"),
                      "status": status_after_score(lead, sc.value, settings.qualify_threshold)}},
        )
        done["scored"] += 1
    db.runs.insert_one({"kind": "score", "started_at": started,
                        "finished_at": datetime.now(timezone.utc), "totals": done})
    return done
