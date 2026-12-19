"""The ONE final lead score shown in the dashboard, derived (never stored twice) from the
pipeline's own result in `lead.score`.

`lead.score` is written by exactly one place, scoring.service.score_pending, at the stage
where the pipeline decided the post:

  backend                 decided by                                  ai_status
  llm:groq:<model>        Groq qualification (final AI stage)         analyzed
  heuristic-filter        heuristic gate: not sent to Groq            filtered
  gemini-prefilter        Gemini-stage keyword rules                  prefilter_rejected
  gemini                  Gemini buyer filter: not sent to Groq       gemini_rejected
  recency-gate            outside the time window                     expired
  prefilter               legacy rule pre-filter                      (older leads)
  heuristic               rule-based scorer (Groq not configured)     rules_only

`final_summary()` turns that into what the list and the detail panel display. Intermediate
scores (heuristic score, Gemini verdict, individual post score) stay in their own fields
and are shown only as supporting details.
"""

from __future__ import annotations

from typing import Any, Optional

SOURCES = {
    "heuristic-filter": "Heuristic filter (not sent to Groq)",
    "gemini-prefilter": "Keyword rules before Gemini (not sent to Groq)",
    "gemini": "Gemini buyer filter (not sent to Groq)",
    "recency-gate": "Recency check (outside the time window)",
    "prefilter": "Rule pre-filter (not sent to Groq)",
    "heuristic": "Rule-based scorer (Groq not configured)",
}

CLASS_LABELS = {
    "potential_client": "Potential client",
    "job_seeker": "Job seeker / freelancer offering services",
    "employment_ad": "Employment ad (full-time job)",
    "discussion": "General discussion",
    "irrelevant": "Irrelevant",
    "unclear": "Unclear",
}

_DISCUSSION = {"discussion", "showcase", "educational", "news", "career_advice"}


def classify(a: dict) -> Optional[str]:
    """Final classification from the assessment the pipeline stored."""
    if not a:
        return None
    intent, lead_type, role = a.get("intent"), a.get("lead_type"), a.get("author_role")
    if a.get("is_potential_client") or (a.get("decision") in ("qualified", "uncertain")
                                        and intent == "looking_to_hire"):
        return "potential_client"
    if intent in ("offering_services", "seeking_employment") or lead_type == "job_seeker" or role == "job_seeker":
        return "job_seeker"
    if intent == "hiring_employee" or lead_type == "employment_job":
        return "employment_ad"
    if intent in _DISCUSSION:
        return "discussion"
    if intent == "unclear" and lead_type == "unclear":
        return "unclear"
    return "irrelevant"


def final_summary(lead: dict) -> dict[str, Any]:
    """{status, value (0-100 or None), decision, source, by_ai, classification, label,
    explanation}. status: "scored" | "not_scored" | "awaiting_ai"."""
    sc = lead.get("score")
    if not sc:
        pending = lead.get("ai_status") == "pending"
        return {"status": "awaiting_ai" if pending else "not_scored", "value": None, "decision": None,
                "source": None, "by_ai": False, "classification": None, "classification_label": None,
                "label": "Not scored",
                "explanation": ("Passed the heuristic filter; waiting for AI analysis (Score new)." if pending
                                else "This post has not been through scoring yet (Score new).")}
    backend = sc.get("backend") or ""
    a = sc.get("assessment") or {}
    by_ai = backend.startswith("llm:")
    cls = classify(a)
    if cls is None and lead.get("heuristic"):
        cls = lead["heuristic"].get("classification")
    return {
        "status": "scored",
        "value": round(float(sc.get("value") or 0) * 100),
        "decision": a.get("decision") or ("qualified" if lead.get("status") == "qualified" else None),
        "source": f"Groq AI ({backend.split(':', 2)[-1]})" if by_ai else SOURCES.get(backend, backend),
        "backend": backend,
        "by_ai": by_ai,
        "classification": cls,
        "classification_label": CLASS_LABELS.get(cls or "", cls),
        "label": str(round(float(sc.get("value") or 0) * 100)),
        "explanation": sc.get("rationale") or a.get("reasoning") or "",
    }
