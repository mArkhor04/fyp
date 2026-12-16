"""Stage 1 of the two-stage pipeline: the heuristic gate in front of Groq.

* `effective_threshold(db, settings)` - HEURISTIC_MIN_SCORE from .env, unless the
  dashboard saved another value (collection `app_settings`, id "heuristic").
* `screen_lead(lead, threshold)` - runs heuristic.screen() and returns the record
  stored on the lead as `heuristic`.
* `ai_status` on each lead tells where it is in stage 2:
      pending   passed the gate, waiting for Groq (also: Groq paused mid-run)
      filtered  did not pass the gate; never sent unless forced
      analyzed  classified by Groq (or reused from Groq's cached answer)
      expired   outside its time window before analysis
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from ..config import Settings
from . import heuristic

SETTINGS_ID = "heuristic"
PASSABLE = ("potential_client", "unclear")
NOT_CLIENT = ("job_seeker", "employment_ad", "discussion", "irrelevant")


def effective_threshold(db, settings: Settings) -> int:
    doc = db.app_settings.find_one({"_id": SETTINGS_ID}) if db is not None else None
    if doc and doc.get("min_score") is not None:
        return int(doc["min_score"])
    return int(settings.heuristic_min_score)


def set_threshold(db, value: Optional[int]) -> None:
    if value is None:
        db.app_settings.delete_one({"_id": SETTINGS_ID})
    else:
        db.app_settings.update_one({"_id": SETTINGS_ID}, {"$set": {
            "min_score": int(value), "updated_at": datetime.now(timezone.utc)}}, upsert=True)


def screen_lead(lead: dict, threshold: int) -> dict:
    return heuristic.screen(lead, threshold)


def gate(lead: dict, threshold: int) -> dict:
    """Current gate decision for a stored lead (re-screens when the rules or threshold changed)."""
    h = lead.get("heuristic")
    if not h or h.get("version") != heuristic.SCREEN_VERSION:
        return screen_lead(lead, threshold)
    if h.get("threshold") != threshold:  # same score, new threshold
        passed = h["score"] >= threshold and h.get("classification") in PASSABLE
        h = {**h, "threshold": threshold, "passed": passed,
             "explanation": (f"Selected for AI analysis: heuristic score {h['score']} >= threshold {threshold}"
                             if passed else
                             f"Filtered: heuristic score {h['score']} < threshold {threshold}"
                             if h.get("classification") in PASSABLE else h.get("explanation", ""))}
    return h
