"""Structured lead assessment + the deterministic rules applied to every scorer.

The LLM (or the heuristic fallback) only *proposes* a classification. This
module validates it and makes the final decision, so the model can never:
  * override the recency check (computed in code, passed in, LLM fields ignored),
  * qualify a job seeker, a non-technical request or an employment ad,
  * let keyword relevance compensate for missing hiring intent,
  * qualify a lead without a hiring sentence that really occurs in the post,
  * qualify an ambiguous post (it becomes "uncertain").

Weighted rubric (points; total 100):
    hiring_intent          30  clear intent to hire / outsource a project
    service_relevance      25  relevance to our technical services
    project_specificity    15  specificity of the requested project
    business_need          15  evidence of an actual business need
    conversion_likelihood  15  potential client intent / likelihood of conversion
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from ..pipeline.recency import RecencyResult

CRITERIA_MAX: dict[str, int] = {
    "hiring_intent": 30,
    "service_relevance": 25,
    "project_specificity": 15,
    "business_need": 15,
    "conversion_likelihood": 15,
}

INTENTS = ("looking_to_hire", "offering_services", "seeking_employment", "hiring_employee",
           "discussion", "showcase", "educational", "news", "career_advice", "other", "unclear")
LEAD_TYPES = ("project_request", "employment_job", "job_seeker", "not_a_lead", "unclear")
AUTHOR_ROLES = ("client", "job_seeker", "employer", "other", "unclear")
CATEGORIES = ("Web Development", "Mobile Development", "AI Development", "Machine Learning",
              "Data Science & Analytics", "Dashboards & BI", "Automation & AI Agents",
              "Python & Software Development", "Data Engineering & Processing", "Custom Software",
              "Other Technical", "Non-Technical", "None")

SEEKER_INTENTS = {"offering_services", "seeking_employment"}
NON_LEAD_INTENTS = {"discussion", "showcase", "educational", "news", "career_advice", "other"}

Decision = Literal["qualified", "uncertain", "rejected"]


class LeadAssessment(BaseModel):
    is_potential_client: bool
    lead_type: str
    intent: str
    author_role: str = "unclear"
    technical_category: str = "None"
    project_description: str = ""
    relevance_score: int = Field(ge=0, le=100)
    criteria: dict[str, int] = Field(default_factory=dict)
    confidence: float = Field(ge=0, le=1)
    hiring_evidence: str = ""
    evidence_verified: bool = False
    reasoning: str = ""
    publication_date: Optional[str] = None
    recency_valid: bool
    recency_reason: str = "ok"
    decision: Decision
    rejection_reasons: list[str] = Field(default_factory=list)
    scorer: str = ""
    assessed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


# --- coercion helpers (never trust the model's types) -------------------------------

def _enum(value: Any, allowed: tuple[str, ...], default: str = "unclear") -> str:
    v = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    for a in allowed:
        if v == a.lower().replace(" ", "_").replace("-", "_"):
            return a
    return default


def _category(value: Any) -> str:
    v = str(value or "").strip().lower()
    for c in CATEGORIES:
        if v == c.lower():
            return c
    return "Other Technical" if v and v not in ("none", "n/a", "null") else "None"


def _num(value: Any, lo: float, hi: float) -> float:
    try:
        x = float(value)
    except (TypeError, ValueError):
        return lo
    if x != x:  # NaN
        return lo
    return max(lo, min(hi, x))


def _bool(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "yes"):
        return True
    if isinstance(value, str) and value.strip().lower() in ("false", "no"):
        return False
    return None


def coerce_criteria(raw: Any) -> dict[str, int]:
    raw = raw if isinstance(raw, dict) else {}
    out = {}
    for key, mx in CRITERIA_MAX.items():
        v = _num(raw.get(key, 0), 0, 100)
        # Accept either points (0..max) or a 0-100 percentage of the criterion.
        if v > mx:
            v = v * mx / 100.0
        out[key] = int(round(min(v, mx)))
    return out


# --- evidence verification -------------------------------------------------------------

_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-"})


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "").translate(_QUOTES).lower()
    return re.sub(r"\s+", " ", s).strip()


def evidence_in_text(evidence: str, title: str, text: str) -> bool:
    """True if the quoted evidence really appears in the post (verbatim, modulo
    whitespace/case/quote style). An ellipsis may join several exact fragments."""
    ev = _norm(evidence).strip(" \"'")
    if len(ev) < 8:
        return False
    hay = _norm(f"{title}\n{text}")
    fragments = [f.strip(" \"'.,") for f in re.split(r"\.\.\.|…", ev)]
    fragments = [f for f in fragments if f]
    return bool(fragments) and all(len(f) >= 5 and f in hay for f in fragments)


# --- platform conventions (explicit self-labels, not keyword scoring) --------------------

FOR_HIRE_TAG = re.compile(r"\[\s*for\s*hire\s*\]", re.I)
SEEKING_WORK = re.compile(r"^\s*seeking\s+work\b", re.I)


def platform_seeker_label(lead: dict) -> Optional[str]:
    """Posts the author explicitly labelled as offering services, per the
    community's own posting rules (r/forhire "[For Hire]", HN "SEEKING WORK")."""
    title, text = lead.get("title") or "", lead.get("text") or ""
    if FOR_HIRE_TAG.search(title):
        return "post is tagged [For Hire] (author offers services)"
    if SEEKING_WORK.search(title) or SEEKING_WORK.search(text):
        return "post starts with SEEKING WORK (author offers services)"
    if (lead.get("extra") or {}).get("thread_kind") == "who_wants_to_be_hired":
        return "post is in a 'Who wants to be hired' thread"
    return None


# --- tentative intent (can only DOWNGRADE to uncertain) ------------------------------------

# a hedge word that modifies the hiring action itself ("could maybe help", "thinking about
# hiring") - not hedges about details such as "budget maybe $5k"
HEDGE_RE = re.compile(
    r"\b(?:maybe|might|possibly|perhaps)\s+(?:\w+\s+){0,2}?(?:help|hire|hiring|need|want|look|outsource|"
    r"get someone|find someone|pay someone|work with)\w*"
    r"|\b(?:thinking|thought)\s+(?:about|of)\s+(?:hiring|outsourcing|getting someone|finding someone|paying someone)"
    r"|\bconsidering\s+(?:hiring|outsourcing|getting someone)"
    r"|\b(?:not sure|wondering)\s+(?:if|whether)\s+(?:i|we)\s+(?:should|need|want)\b", re.I)
UNDECIDED_RE = re.compile(r"\b(?:not sure (?:yet|if|whether)|haven'?t decided|undecided|"
                          r"(?:still )?deciding whether|might (?:just )?do it myself|"
                          r"(?:if|whether) i(?:'ll| will)? (?:do|build) it myself)\b", re.I)


def tentative_reason(evidence: str, title: str, text: str) -> Optional[str]:
    if evidence and HEDGE_RE.search(evidence):
        return f"tentative intent in the hiring sentence (\"{HEDGE_RE.search(evidence).group(0)}\")"
    m = UNDECIDED_RE.search(f"{title}\n{text}")
    if m:
        return f"author is undecided (\"{m.group(0)}\")"
    return None


# --- the decision ------------------------------------------------------------------------

def finalize(raw: dict, lead: dict, recency: RecencyResult, *, scorer: str,
             qualify_threshold: float, uncertain_threshold: float, min_confidence: float,
             accept_employment_jobs: bool = False) -> LeadAssessment:
    """Validate a proposed classification and apply the hard rules."""
    raw = raw if isinstance(raw, dict) else {}
    intent = _enum(raw.get("intent"), INTENTS)
    lead_type = _enum(raw.get("lead_type"), LEAD_TYPES)
    role = _enum(raw.get("author_role"), AUTHOR_ROLES)
    category = _category(raw.get("technical_category"))
    is_technical = _bool(raw.get("is_technical_request"))
    criteria = coerce_criteria(raw.get("criteria"))
    confidence = round(_num(raw.get("confidence", 0.5), 0, 1), 3)
    evidence = str(raw.get("hiring_evidence") or "").strip()[:500]
    reasoning = str(raw.get("reasoning") or "").strip()[:800]
    description = str(raw.get("project_description") or "").strip()[:400]
    verified = evidence_in_text(evidence, lead.get("title") or "", lead.get("text") or "")

    reasons: list[str] = []
    zero = False        # score forced to 0 AND decision rejected
    no_points = False   # score forced to 0, decision decided by the other rules
    uncertain = False   # cannot be qualified

    # 1. deterministic recency (the model's own opinion on dates is ignored)
    if not recency.valid:
        reasons.append(f"recency: {recency.reason}")
        zero = True

    # 2. explicit platform self-labels
    label = platform_seeker_label(lead)
    if label:
        reasons.append(f"job seeker: {label}")
        intent, lead_type, role, zero = "offering_services", "job_seeker", "job_seeker", True

    # 3. job seekers always score 0
    if intent in SEEKER_INTENTS or lead_type == "job_seeker" or role == "job_seeker":
        if not label:
            reasons.append("job seeker: the author is offering their own services / looking for work")
        lead_type, zero = "job_seeker", True

    # 4. employee job ads are not outsourced projects (unless configured)
    elif intent == "hiring_employee" or lead_type == "employment_job":
        if not accept_employment_jobs:
            reasons.append("employment job advertisement, not an outsourced project")
            zero = True
        lead_type = "employment_job"

    # 5. no request at all (discussion, showcase, tutorial, news, career advice...)
    elif intent in NON_LEAD_INTENTS or lead_type == "not_a_lead":
        reasons.append(f"no hiring request (intent: {intent})")
        lead_type, zero = "not_a_lead", True

    ambiguous = intent == "unclear" or lead_type == "unclear"

    # 6. must be a development / implementation / technical service. When the model says
    #    the intent itself is unclear, zero points express that doubt - not irrelevance.
    if not zero and (is_technical is False or category == "Non-Technical"
                     or (criteria["service_relevance"] == 0 and not ambiguous)):
        reasons.append("not a request for development, implementation or technical services")
        zero = True

    # 7. keyword relevance never compensates for missing hiring intent
    if not zero and criteria["hiring_intent"] == 0:
        if intent == "looking_to_hire" or ambiguous:
            # no hiring intent scored: topic relevance must not produce a score, but an
            # ambiguous post goes to human review instead of being thrown away
            reasons.append("no hiring intent scored; ambiguous post kept for review with score 0")
            uncertain = no_points = True
        else:
            reasons.append("no clear intent to hire or outsource")
            zero = True

    # 8. ambiguity -> uncertain, never qualified
    if not zero:
        if intent == "unclear" or lead_type == "unclear":
            reasons.append("ambiguous intent")
            uncertain = True
        if confidence < min_confidence:
            reasons.append(f"low confidence ({confidence:.2f} < {min_confidence:.2f})")
            uncertain = True
        if not verified:
            reasons.append("hiring evidence is missing or not found verbatim in the post")
            uncertain = True
        tentative = tentative_reason(evidence if verified else "", lead.get("title") or "", lead.get("text") or "")
        if tentative:
            reasons.append(tentative)
            uncertain = True

    if zero or no_points:
        criteria = {k: 0 for k in CRITERIA_MAX}
    total = int(sum(criteria.values()))

    if zero:
        decision: Decision = "rejected"
    elif uncertain:
        decision = "uncertain"
    elif total >= round(qualify_threshold * 100):
        decision = "qualified"
    elif total >= round(uncertain_threshold * 100):
        decision = "uncertain"
        reasons.append(f"score {total} below qualify threshold {round(qualify_threshold * 100)}")
    else:
        decision = "rejected"
        reasons.append(f"score {total} below {round(uncertain_threshold * 100)}")

    if lead_type == "unclear" and intent == "looking_to_hire" and not zero:
        lead_type = "project_request"

    return LeadAssessment(
        is_potential_client=decision == "qualified",
        lead_type=lead_type,
        intent=intent,
        author_role=role,
        technical_category=category,
        project_description=description,
        relevance_score=total,
        criteria=criteria,
        confidence=confidence,
        hiring_evidence=evidence if verified else "",
        evidence_verified=verified,
        reasoning=reasoning or "; ".join(reasons),
        publication_date=recency.published_at.isoformat() if recency.published_at else None,
        recency_valid=recency.valid,
        recency_reason=recency.reason,
        decision=decision,
        rejection_reasons=reasons,
        scorer=scorer,
    )
