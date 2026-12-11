"""Transparent rule-based scorer.

Used (a) when no local LLM is available, (b) as the baseline the LLM and the
later supervised classifier are compared against (proposal Stage 4 / Sec. 5
metrics table: "heuristic vs. supervised model").
"""

from __future__ import annotations

import math
import re

from ..models import Score

WEIGHTS = {
    "services_match": 1.6,      # per matched service keyword, capped at 3
    "freelance_or_contract": 1.2,
    "mvp_or_project": 0.8,
    "budget_mentioned": 0.6,
    "remote": 0.7,
    "has_email": 0.5,
    "seeking_freelancer_thread": 1.0,
    "fulltime_only": -1.4,
    "senior_onsite": -0.8,
    "job_seeker_post": -3.0,
    "very_short": -1.0,
}
BIAS = -2.2

SERVICE_KEYS = {"web", "mobile", "react", "node", "python", "php", "dotnet", "cloud", "ai_ml", "ecommerce"}
FULLTIME_RE = re.compile(r"\b(full[- ]?time|fte|salary|benefits|401k|equity)\b", re.I)
CONTRACT_RE = re.compile(r"\b(contract|freelanc\w*|part[- ]?time|agency|outsourc\w*|consultant)\b", re.I)
ONSITE_RE = re.compile(r"\b(on-?site|onsite|in[- ]office|hybrid)\b", re.I)
SEEKER_RE = re.compile(r"\[\s*for\s*hire\s*\]|\bseeking work\b|\bhire me\b|\bmy portfolio\b", re.I)


def features(lead: dict) -> dict:
    text = f"{lead.get('title', '')}\n{lead.get('text', '')}"
    kws = set(lead.get("keywords") or [])
    contract = bool(CONTRACT_RE.search(text)) or "freelance" in kws
    return {
        "services_match": min(3, len(kws & SERVICE_KEYS)),
        "freelance_or_contract": int(contract),
        "mvp_or_project": int("mvp" in kws),
        "budget_mentioned": int("budget" in kws),
        "remote": int(lead.get("remote") is True),
        "has_email": int(bool((lead.get("contact") or {}).get("emails"))),
        "seeking_freelancer_thread": int((lead.get("extra") or {}).get("thread_kind") == "freelancer"),
        "fulltime_only": int(bool(FULLTIME_RE.search(text)) and not contract),
        "senior_onsite": int(bool(ONSITE_RE.search(text)) and lead.get("remote") is not True),
        "job_seeker_post": int(bool(SEEKER_RE.search(text))),
        "very_short": int(len(text.split()) < 30),
    }


def score(lead: dict) -> Score:
    f = features(lead)
    z = BIAS + sum(WEIGHTS[k] * v for k, v in f.items())
    p = 1 / (1 + math.exp(-z))
    reasons = [k.replace("_", " ") for k, v in f.items() if v and WEIGHTS[k] > 0]
    against = [k.replace("_", " ") for k, v in f.items() if v and WEIGHTS[k] < 0]
    rationale = "For: " + (", ".join(reasons) or "none")
    if against:
        rationale += ". Against: " + ", ".join(against)
    return Score(value=round(p, 4), backend="heuristic", rationale=rationale, features=f)
