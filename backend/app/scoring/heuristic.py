"""Transparent rule-based classifier (fallback + evaluation baseline).

Used (a) when Groq is not configured, (b) as the baseline the LLM is compared
against (`baseline_score`). It produces the same structured proposal as the
LLM and goes through the same deterministic rules (assessment.finalize).

It looks for *intent phrases* - who wants what - rather than counting topic
keywords: "need a developer to build ..." is a client, "I'm a Python
developer ... available for work" is a job seeker, a post about Python with
neither is not a lead at all, however many keywords it contains.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from ..models import Score
from ..pipeline.recency import RecencyReason, RecencyResult
from .assessment import finalize

BACKEND = "heuristic"

_HIRE_NOUN = (r"(?:someone|somebody|developers?|devs?|engineers?|programmers?|coders?|freelancers?|agency|"
              r"agencies|team|contractors?|consultants?|experts?|designers?|data scientists?|analysts?|"
              r"specialists?|person|partner|builder)")
_NOT_A_JOB = r"(?!\s+(?:jobs?|roles?|positions?|work|opportunit\w*|gigs?|internships?)\b)"

HIRE_PATTERNS = [
    # "looking for / need / hiring (an experienced ML) engineer"
    re.compile(r"\b(?:looking for|look for|need|needs|needed|seeking|searching for|want|wanted|hiring|"
               r"to hire|require|requires|in search of)\s+(?:an?\s+|some\s+|the\s+)?(?:[\w.+#/-]+\s+){0,3}?"
               + _HIRE_NOUN + r"\b" + _NOT_A_JOB, re.I),
    # "someone / a developer to build / who can develop ..."
    re.compile(_HIRE_NOUN + r"\s+(?:to|who can|that can|who could|able to|for)\s+(?:help\s+(?:us\s+|me\s+)?)?"
               r"(?:build|develop|create|make|implement|design|automate|code|set up|setup|fix|integrate|"
               r"migrate|finish|complete|clean|analy[sz]e|visuali[sz]e|train|deploy|maintain)\b", re.I),
    re.compile(r"\b(?:request for proposals?|rfp|invit\w+ proposals|seeking proposals|accepting proposals)\b", re.I),
    re.compile(r"\b(?:we|i)(?:'re|'m| are| am)?\s+(?:looking to|want to|planning to|would like to)\s+"
               r"(?:outsource|hire|contract)\b", re.I),
    re.compile(r"\bwho can (?:build|develop|create|make|automate|implement)\b", re.I),
    # money offered for a specific piece of work: "paid bounty ($300) for fixing ...", "will pay $500 to build"
    re.compile(r"\b(?:paid bounty|bounty|will pay|paying|we pay|i pay)\b[^.\n]{0,40}?\b(?:for|to)\s+"
               r"(?:fix|build|develop|implement|add|creat|mak|integrat|migrat|automat)\w*", re.I),
]
HIRING_TAG = re.compile(r"\[\s*hiring\s*\]|^\s*seeking freelancer\b", re.I)

# Decisive: the author offers their own services or wants a job.
SEEKER_DECISIVE = [
    re.compile(r"\bavailable for (?:hire|work|freelance\w*|new projects|projects|contracts?|gigs)\b", re.I),
    re.compile(r"\b(?:hire|dm|message|contact|ping) me (?:for|if)\b|\bhire me\b", re.I),
    re.compile(r"\b(?:i'?m|i am|currently)\s+(?:actively\s+)?(?:looking|searching|seeking)\s+for\s+"
               r"(?:an?\s+)?(?:new\s+)?(?:[\w-]+\s+){0,3}?(?:jobs?|roles?|positions?|work|employment|"
               r"internships?|opportunit\w*|gigs?|clients|projects)\b", re.I),
    re.compile(r"^\s*(?:looking|searching|seeking)\s+for\s+(?:an?\s+)?(?:[\w-]+\s+){0,3}?"
               r"(?:jobs?|roles?|positions?|employment|internships?|opportunit\w*|gigs?)\b", re.I | re.M),
    re.compile(r"\bopen to (?:new )?(?:work|opportunit\w*|projects|offers|roles)\b", re.I),
    re.compile(r"\[\s*for\s*hire\s*\]|^\s*seeking work\b", re.I | re.M),
]
# Suggestive: self-description; together with a hire phrase the post is ambiguous.
SEEKER_SUGGESTIVE = [
    re.compile(r"\b(?:i'?m|i am)\s+(?:an?\s+)?(?:[\w.+#/-]+\s+){0,3}?(?:developer|engineer|programmer|"
               r"designer|data scientist|analyst|freelancer|expert|consultant|specialist)\b", re.I),
    re.compile(r"\bi have \d+\+?\s+years? of (?:professional\s+)?experience\b", re.I),
    re.compile(r"\b(?:my|see my|check (?:out )?my) (?:portfolio|github|resume|cv)\b", re.I),
]
NON_LEAD = [
    (re.compile(r"\b(?:tutorial|how to|step[- ]by[- ]step|guide to|course|learn(?:ing)? resources?)\b", re.I), "educational"),
    (re.compile(r"\b(?:i (?:just )?(?:built|made|launched|shipped|finished)|show hn|check out what i built)\b", re.I), "showcase"),
    (re.compile(r"\b(?:career advice|should i (?:learn|become|switch)|how do i get (?:a|my first) job)\b", re.I), "career_advice"),
]
EMPLOYMENT = re.compile(r"\b(?:full[- ]?time|fte|salary|benefits|401k|equity|pto|w-?2|permanent (?:role|position)|"
                        r"join our team)\b", re.I)
CONTRACT = re.compile(r"\b(?:contract(?:or)?|freelanc\w*|project[- ]based|fixed[- ]price|outsourc\w*|agency|"
                      r"one[- ]off|gig|per project|milestone)\b", re.I)
STAFFING = re.compile(
    r"\b(?:contract[- ]to[- ]hire|staff augmentation|job opening|job description|"
    r"(?:employee|part[- ]?time|full[- ]?time|contract)\b[^.!?\n]{0,50}\b(?:role|position|vacancy|internship))\b", re.I)

CATEGORY_PATTERNS = [
    ("AI Development", r"\b(?:ai|llm|gpt|chatbot|chat bot|rag|genai|generative ai|openai)\b"),
    ("Machine Learning", r"\b(?:machine learning|ml|deep learning|recommendation system|computer vision|nlp|"
                         r"predictive model|neural network)\b"),
    ("Automation & AI Agents", r"\b(?:automat\w+|ai agents?|agentic|workflow|zapier|n8n|make\.com|rpa|bot)\b"),
    ("Dashboards & BI", r"\b(?:dashboards?|power ?bi|tableau|looker|business intelligence|bi report\w*)\b"),
    ("Data Science & Analytics", r"\b(?:data scien\w+|data analy\w+|analytics|statistical|forecast\w*)\b"),
    ("Data Engineering & Processing", r"\b(?:data clean\w*|etl|data pipeline|data process\w*|scrap\w+|"
                                      r"data visuali[sz]ation|excel|spreadsheet|sql)\b"),
    ("Mobile Development", r"\b(?:mobile app|ios|android|flutter|react native|swift|kotlin|app store)\b"),
    ("Web Development", r"\b(?:website|web ?app|web application|web development|frontend|front-end|backend|"
                        r"full[- ]?stack|e-?commerce|shopify|wordpress|landing page|react|next\.?js|django|"
                        r"laravel|saas|portal)\b"),
    ("Python & Software Development", r"\b(?:python|software|api|script|desktop app|mvp|prototype)\b"),
]
_CATS = [(c, re.compile(p, re.I)) for c, p in CATEGORY_PATTERNS]
NON_TECH = re.compile(r"\b(?:plumb\w+|electrician|cleaner|babysit\w*|tutor|driver|cook|nanny|handyman|"
                      r"translator|voice actor|video editor|copywrit\w+|ghostwrit\w+|logo design)\b", re.I)
BUDGET = re.compile(r"(?:\$\s?\d[\d,]*k?|\b\d[\d,]*\s?(?:usd|eur|gbp|pkr)\b|\bbudget\b|\bper hour\b|/hr\b|"
                    r"\bhourly\b|\bfixed[- ]price\b|\bpaid\b|\bbounty\b)", re.I)
TIMELINE = re.compile(r"\b(?:\d+\s*(?:days?|weeks?|months?)|deadline|asap|urgent\w*|by (?:jan|feb|mar|apr|may|"
                      r"jun|jul|aug|sep|oct|nov|dec)\w*|timeline)\b", re.I)
BUSINESS = re.compile(r"\b(?:our (?:company|business|startup|clinic|store|shop|team|customers|clients|firm|"
                      r"agency|product|platform|organi[sz]ation)|my (?:company|business|startup|store|shop|"
                      r"clients|customers)|small business|startup|nonprofit|we are an?|we're an?|customers)\b", re.I)
SCOPE = re.compile(r"\b(?:pages?|features?|integrat\w+|login|payments?|booking|admin panel|database|api|"
                   r"deploy\w*|requirements|deliverables?|screens?|users?)\b", re.I)
CONTACT = re.compile(r"\b(?:email|e-mail|dm|pm|message|reach (?:us|me)|contact|apply|send (?:your|us))\b|@", re.I)
REMOTE = re.compile(r"\b(?:remote|anywhere|worldwide|freelancers? welcome|agenc(?:y|ies) welcome)\b", re.I)

_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def _sentence_with(text: str, m: re.Match) -> str:
    """Return the sentence of `text` containing the match (verbatim)."""
    start = max(text.rfind("\n", 0, m.start()), max((text.rfind(p, 0, m.start()) for p in (". ", "! ", "? ")),
                                                      default=-1))
    start = 0 if start < 0 else start + 1
    ends = [i for i in (text.find(". ", m.end()), text.find("! ", m.end()), text.find("? ", m.end()),
                        text.find("\n", m.end())) if i != -1]
    end = min(ends) + 1 if ends else len(text)
    return text[start:end].strip()[:300]


def _first(patterns, text: str) -> Optional[re.Match]:
    for p in patterns:
        m = p.search(text)
        if m:
            return m
    return None


def classify(lead: dict) -> dict:
    """Propose a structured classification (same keys the LLM returns)."""
    title = lead.get("title") or ""
    body = lead.get("text") or ""
    text = f"{title}\n{body}" if body and not body.startswith(title) else (body or title)
    extra = lead.get("extra") or {}

    hire = _first(HIRE_PATTERNS, text)
    tag = HIRING_TAG.search(title) or HIRING_TAG.search(body[:200])
    decisive = _first(SEEKER_DECISIVE, text)
    suggestive = _first(SEEKER_SUGGESTIVE, text)
    hn_hiring_thread = extra.get("thread_kind") in ("who_is_hiring", "freelancer")
    contract = bool(CONTRACT.search(text))
    employment = bool(STAFFING.search(text)) or (bool(EMPLOYMENT.search(text)) and not contract)

    category = next((c for c, rx in _CATS if rx.search(text)), "None")
    non_tech = bool(NON_TECH.search(text)) and category == "None"

    out: dict = {"technical_category": "Non-Technical" if non_tech else category,
                 "is_technical_request": category != "None"}

    if decisive and not tag:
        wants_job = re.search(r"\b(?:jobs?|roles?|positions?|employment|internships?)\b", decisive.group(0), re.I)
        out.update(intent="seeking_employment" if wants_job else "offering_services",
                   lead_type="job_seeker", author_role="job_seeker",
                   confidence=0.85, hiring_evidence="",
                   reasoning=f"Author advertises their own availability: \"{decisive.group(0)}\".")
        return out
    if hire is None and not tag and not hn_hiring_thread:
        non_lead = next((kind for rx, kind in NON_LEAD if rx.search(text)), None)
        out.update(intent=non_lead or ("offering_services" if suggestive else "other"),
                   lead_type="job_seeker" if (suggestive and not non_lead) else "not_a_lead",
                   author_role="job_seeker" if (suggestive and not non_lead) else "other",
                   confidence=0.6, hiring_evidence="",
                   reasoning="No sentence in the post asks for someone to build or deliver work.")
        return out

    evidence = _sentence_with(text, hire) if hire else (title.strip() if tag else "")
    intent_pts = 30 if hire else 20  # an explicit request vs. only a [Hiring] tag / hiring thread
    if employment:
        intent, lead_type, role = "hiring_employee", "employment_job", "employer"
    else:
        intent, lead_type, role = "looking_to_hire", "project_request", "client"
    confidence = 0.75 if hire else 0.65
    if suggestive and not tag:
        intent, lead_type, role, confidence = "unclear", "unclear", "unclear", 0.4

    budget, timeline = bool(BUDGET.search(text)), bool(TIMELINE.search(text))
    business, scope = bool(BUSINESS.search(text)), len(set(m.group(0).lower() for m in SCOPE.finditer(text)))
    contact = bool(CONTACT.search(text)) or bool((lead.get("contact") or {}).get("emails"))
    remote = bool(REMOTE.search(text)) or lead.get("remote") is True

    relevance = 0 if category == "None" else (25 if category != "Python & Software Development" else 18)
    specificity = min(15, (5 if category != "None" else 0) + min(scope, 2) * 3 + (4 if len(body.split()) >= 40 else 0))
    business_pts = min(15, (7 if business else 0) + (4 if budget else 0) + (4 if timeline else 0))
    conversion = min(15, (5 if budget else 0) + (5 if contact else 0) + (5 if (remote or contract) else 0))

    out.update(intent=intent, lead_type=lead_type, author_role=role, confidence=confidence,
               hiring_evidence=evidence,
               project_description=evidence[:200],
               criteria={"hiring_intent": intent_pts, "service_relevance": relevance,
                         "project_specificity": specificity, "business_need": business_pts,
                         "conversion_likelihood": conversion},
               reasoning=(f"Hiring phrase found ({'explicit request' if hire else 'hiring tag/thread'}); "
                          f"category {category}; budget={budget}, timeline={timeline}, contact={contact}"
                          + ("; employee role (full-time/salary terms)" if employment else "")
                          + ("; author also describes their own skills, intent ambiguous" if suggestive and not tag else "")))
    return out


def score(lead: dict, recency: RecencyResult | None = None, settings=None) -> Score:
    """Score a lead. Pass the deterministic `recency` result in production; when
    omitted (text-only evaluation) the post is treated as inside the window."""
    from .llm import to_score

    if recency is None:
        now = datetime.now(timezone.utc)
        recency = RecencyResult(True, RecencyReason.OK, lead.get("posted_at") or now, now)
    a = finalize(classify(lead), lead, recency, scorer=BACKEND,
                 qualify_threshold=getattr(settings, "qualify_threshold", 0.6),
                 uncertain_threshold=getattr(settings, "uncertain_threshold", 0.4),
                 min_confidence=getattr(settings, "min_confidence", 0.6))
    return to_score(a, BACKEND)


# ---- deterministic pre-filter (runs before Groq) -------------------------------------

def prefilter_reason(lead: dict) -> Optional[str]:
    """Why this post can be rejected WITHOUT asking Groq, or None to send it to Groq.

    Only cases rule-based checks decide reliably:
      * the author labelled the post as offering services ([For Hire], SEEKING WORK);
      * decisive self-promotion ("available for hire", "hire me", "looking for a job")
        and no hiring phrase anywhere in the post;
      * neither any hiring language nor any technical topic.
    Ambiguous posts always go to Groq."""
    from .assessment import platform_seeker_label

    label = platform_seeker_label(lead)
    if label:
        return f"job seeker ({label})"
    title, body = lead.get("title") or "", lead.get("text") or ""
    text = f"{title}\n{body}"
    hire = _first(HIRE_PATTERNS, text)
    tag = HIRING_TAG.search(title) or HIRING_TAG.search(body[:200])
    hiring_thread = (lead.get("extra") or {}).get("thread_kind") in ("who_is_hiring", "freelancer")
    if hire or tag or hiring_thread:
        return None
    decisive = _first(SEEKER_DECISIVE, text)
    if decisive:
        return f"job seeker (self-promotion: \"{decisive.group(0)[:60]}\", no hiring request)"
    letters = [c for c in text if c.isalpha()]
    if letters and sum(c.isascii() for c in letters) / len(letters) < 0.8:
        return None  # the patterns are English-only: other languages are always judged by Groq
    technical = any(rx.search(text) for _, rx in _CATS)
    # Words like "need", "looking for", "want" + a builder noun are covered by HIRE_PATTERNS;
    # also keep posts that ask for help/quotes in other phrasings when they are technical.
    if not technical and not re.search(r"\b(?:need|looking|hire|hiring|quote|budget|pay|project)\b", text, re.I):
        return "no hiring language and no technical topic"
    return None
