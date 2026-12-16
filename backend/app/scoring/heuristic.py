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
              r"specialists?|person|partners?|builders?)")
_NOT_A_JOB = r"(?!\s+(?:jobs?|roles?|positions?|work|opportunit\w*|gigs?|internships?)\b)"

HIRE_PATTERNS = [
    # "looking for / need / hiring (an experienced ML) engineer"
    re.compile(r"\b(?:looking for|look for|need|needs|needed|seeking|searching for|want|wanted|hiring|"
               r"to hire|require|requires|in search of|scouting)\s+(?:an?\s+|some\s+|the\s+|\d+\s+)?(?:[\w.+#/-]+\s+){0,4}?"
               + _HIRE_NOUN + r"\b" + _NOT_A_JOB, re.I),
    # "someone / a developer to build / who can develop ..."
    re.compile(_HIRE_NOUN + r"\s+(?:to|who can|that can|who could|able to|for)\s+(?:help\s+(?:us\s+|me\s+)?)?"
               r"(?:build|develop|create|make|implement|design|automate|code|set up|setup|fix|integrate|"
               r"migrate|finish|complete|clean|analy[sz]e|visuali[sz]e|train|deploy|maintain)\b", re.I),
    re.compile(r"\b(?:request for proposals?|rfp|invit\w+ proposals|seeking proposals|accepting proposals)\b", re.I),
    re.compile(r"\b(?:we|i)(?:'re|'m| are| am)?\s+(?:looking to|want to|planning to|would like to)\s+"
               r"(?:outsource|hire|contract)\b", re.I),
    re.compile(r"\bwho can (?:build|develop|create|make|automate|implement)\b", re.I),
    # "AI Automation Expert Wanted", "Flutter developer needed"
    re.compile(_HIRE_NOUN + r"\s+(?:wanted|needed|required)\b", re.I),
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
    ("Python & Software Development", r"\b(?:python|software|api|script|desktop app|mvp|prototype|apps?|saas|"
                                      r"marketplace|platform)\b"),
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


# ======================================================================================
# Stage 1 screening: the deterministic gate in front of Groq
# ======================================================================================
#
# `screen()` gives every collected post a heuristic score (0-100), a preliminary
# classification and the reasons, using the patterns above plus the signals below.
# Posts scoring >= the configured threshold (HEURISTIC_MIN_SCORE, adjustable in the
# dashboard) whose classification is not a confident negative go on to Groq; the
# rest are stored as "filtered" and never sent unless the user forces it.
#
# Design rules:
#   * topic keywords alone are worth very little (+5); a post needs request language
#     to score well, and request language is weighed against negative context;
#   * weaker phrasings ("can anyone recommend...", "need a website", "looking to build")
#     still pass, so differently-worded requests reach Groq;
#   * sellers phrased like buyers ("looking for companies with an AI project", "opening
#     my calendar for paid projects", white-label partner calls) are pushed down;
#   * non-English text cannot be judged by these English patterns and is passed on
#     unless a platform rule (V2EX) recognises it.

SCREEN_VERSION = "2026-12-16.screen-v1"

REQUEST_PATTERNS = [
    re.compile(r"\b(?:can|could) (?:anyone|someone|you(?: all)?) recommend\b|\bany recommendations? for (?:an? )?"
               r"(?:good |reliable )?(?:dev|developer|agency|freelancer|team|company|firm|vendor|consultant)", re.I),
    re.compile(r"\bwho (?:do you|would you) (?:know|recommend)\b|\blooking for (?:recommendations|referrals)\b", re.I),
    re.compile(r"\b(?:i|we) (?:need|want|require) (?:an? |our |my )?(?:new |simple |custom )?(?:website|web ?site|"
               r"web ?app|mobile app|app|application|dashboard|chat ?bot|ai agent|ai tool|automation|crm|"
               r"e-?commerce (?:site|store)|online store|landing page|mvp|platform|portal|software)\b", re.I),
    re.compile(r"\b(?:need|want|get|have)\s+(?:an? |my |our )?(?:[\w-]+\s+){0,2}?(?:website|app|dashboard|"
               r"platform|chat ?bot|automation|software|tool|system)\s+(?:built|made|developed|created|done)\b", re.I),
    re.compile(r"\b(?:need|needs|looking for)\s+help\s+(?:to\s+|with\s+)?(?:build|building|develop|developing|creat|"
               r"automat|set(?:ting)? up|design|migrat|integrat)\w*", re.I),
    re.compile(r"\b(?:looking|planning|want(?:ing)?|hoping)\s+to\s+(?:build|develop|create|launch)\s+(?:an?\s+|our\s+|my\s+)?"
               r"(?:[\w-]+\s+){0,3}?(?:website|app|platform|mvp|dashboard|tool|saas|software|marketplace|system)\b", re.I),
    re.compile(r"\b(?:quotes?|proposals?|estimates?|bids?)\s+(?:for|on)\s+(?:an?\s+|our\s+|my\s+|the\s+)?"
               r"(?:[\w-]+\s+){0,3}?(?:project|website|app|build|development|platform|system)\b", re.I),
    re.compile(r"\banyone (?:who can|that can|available to|able to|know (?:someone|anyone|a))\b", re.I),
    re.compile(r"\b(?:looking for|seeking|need)\s+(?:an?\s+)?(?:tech(?:nical)?|development|implementation|"
               r"software|ai)\s+(?:partner|vendor|agency|team|company|firm|help|support)\b", re.I),
]
HIRING_HEAD = re.compile(r"^\W{0,4}(?:#?hiring|we'?re hiring|now hiring)\b[^\n]{0,80}\b(?:freelanc\w*|contract\w*|"
                         r"project|developer|dev|agency|consultant|team)\b", re.I | re.M)
SELLER_PATTERNS = [
    re.compile(r"\b(?:we|i)\s+(?:help|build|develop|design|create|offer|provide|deliver|specialize|automate)\s+"
               r"(?:\w+\s+){0,3}?(?:businesses|companies|clients|brands|startups|founders|teams|you|your)\b", re.I),
    re.compile(r"\bi can help (?:you|with|businesses|companies|your)\b|\bhere(?:'s| is) how (?:i|we) can help\b", re.I),
    re.compile(r"\b(?:book|schedule) (?:a|your) (?:free )?(?:call|demo|consultation|strategy call)\b|"
               r"\bfree (?:consultation|audit|demo|strategy call)\b", re.I),
    re.compile(r"\b(?:opening|open) (?:up )?my calendar\b|\btaking on (?:a few |new |\d+ )?(?:new )?"
               r"(?:clients|projects)\b|\baccepting new (?:clients|projects)\b|\b(?:slots?|spots?) (?:available|open|left)\b",
               re.I),
    re.compile(r"\blooking (?:to connect with|for) (?:\w+\s+){0,3}?(?:companies|businesses|clients|founders|startups|"
               r"brands|agencies) (?:with|that|who)\b", re.I),
    re.compile(r"\b(?:our|my) (?:services|portfolio|team can|agency (?:helps|offers|builds))\b|"
               r"\b(?:dm|message|contact) (?:me|us) (?:to|for|if you) (?:get|start|build|discuss your|learn)\b", re.I),
    re.compile(r"#(?:opentowork|freelancer(?:forhire|available)|hireme)\b|\bopen to (?:freelance|contract) work\b", re.I),
]
JOB_AD_PATTERNS = [
    re.compile(r"\b(?:job opening|job opportunity|apply (?:now|here|via)|send (?:your |us your )?(?:resume|cv)|"
               r"notice period|ctc|years of experience (?:required|needed)|immediate joiners?|walk-?in)\b", re.I),
    EMPLOYMENT, STAFFING,
]
DISCUSSION_PATTERNS = [
    re.compile(r"\b(?:what do you think|thoughts\?|agree\??|do you agree|let me know in the comments|here are \d+|"
               r"\d+ (?:tips|lessons|ways|mistakes|reasons)|(?:excited|thrilled|proud|happy) to (?:share|announce)|"
               r"we(?:'ve| have)? just launched|case study|webinar|newsletter|podcast episode|key takeaways?)\b", re.I),
    *[rx for rx, _ in NON_LEAD],
]
# Recruiting partners/resellers is the sell side even though it says "looking for ... agency"
PARTNER_RE = re.compile(r"\b(?:white[- ]label|referral partners?|partnership program|resell(?:er)?s?|"
                        r"affiliate partners?)\b", re.I)
# "agency partners" / "sales partners": either someone outsourcing projects or a seller -> mild, Groq decides
PARTNER_SOFT_RE = re.compile(r"\b(?:agency|sales|delivery|tech(?:nology)?) partners\b", re.I)

# V2EX (Chinese): [项目外包]/外包/需求/预算 = a client; [个人接单]/[远程接单]/接单/承接 = a seller
V2EX_CLIENT = re.compile(r"项目外包|寻找.{0,10}(?:团队|开发|外包|技术)|找人(?:开发|做)|外包需求|预算|求(?:开发|外包)|招募|有偿")
V2EX_SELLER = re.compile(r"个人接单|远程接单|接单|承接|接外包|承接各类")


def _platform(lead: dict) -> str:
    extra = lead.get("extra") or {}
    if extra.get("platform"):
        return extra["platform"]
    url, src = (lead.get("url") or lead.get("canonical_url") or ""), lead.get("source") or ""
    if "linkedin.com" in url or "linkedin" in src:
        return "linkedin"
    if "v2ex" in url or "v2ex" in src:
        return "v2ex"
    return src.split("_")[0] or "other"


def _quote(m: re.Match) -> str:
    return m.group(0).strip()[:70]


def screen(lead: dict, threshold: int) -> dict:
    """Stage-1 heuristic screening. Deterministic, no network. Returns
    {score, classification, passed, threshold, reasons, signals, explanation, version}."""
    title, body = lead.get("title") or "", lead.get("text") or ""
    text = body if body.startswith(title) else f"{title}\n{body}"
    extra = lead.get("extra") or {}
    platform = _platform(lead)
    pts: dict[str, int] = {}
    why: list[str] = []

    def add(key: str, points: int, reason: str) -> None:
        pts[key] = pts.get(key, 0) + points
        why.append(f"{'+' if points >= 0 else ''}{points} {reason}")

    from .assessment import platform_seeker_label

    label = platform_seeker_label(lead)
    hire = _first(HIRE_PATTERNS, text)
    tag = HIRING_TAG.search(title) or HIRING_TAG.search(body[:200]) or HIRING_HEAD.search(text[:300])
    request = _first(REQUEST_PATTERNS, text)
    hn_thread = extra.get("thread_kind") in ("who_is_hiring", "freelancer")
    decisive = _first(SEEKER_DECISIVE, text)
    suggestive = _first(SEEKER_SUGGESTIVE, text)
    seller = _first(SELLER_PATTERNS, text)
    if decisive and re.search(r"\b" + _HIRE_NOUN + r"\b", decisive.group(0), re.I):
        decisive = None  # "looking for someone who can work with me" is a hiring request, not a job hunt
    job_ad = _first(JOB_AD_PATTERNS, text)
    discussion = _first(DISCUSSION_PATTERNS, text)
    category = next((c for c, rx in _CATS if rx.search(text)), None)
    contract = bool(CONTRACT.search(text))
    letters = [c for c in text if c.isalpha()]
    non_english = bool(letters) and sum(c.isascii() for c in letters) / len(letters) < 0.8

    # ---- positive evidence of a project request
    if hire:
        add("hiring_phrase", 45, f'hiring phrase "{_quote(hire)}"')
    if tag and not hire:
        add("hiring_tag", 30, f'hiring label "{_quote(tag)}"')
    if hn_thread and not (hire or tag):
        add("hiring_thread", 30, "post in a hiring thread")
    if request:
        add("request_phrase", 25 if not (hire or tag) else 10, f'project request "{_quote(request)}"')
    asking = bool(hire or tag or request or hn_thread)
    if category:
        add("technical_topic", 15 if asking else 5, f"technical topic: {category}")
    if asking:
        if BUDGET.search(text):
            add("budget", 8, "budget / payment mentioned")
        if TIMELINE.search(text):
            add("timeline", 5, "timeline mentioned")
        if BUSINESS.search(text):
            add("business_context", 5, "business context")
        if contract:
            add("project_based", 5, "freelance / contract / project-based")
        if SCOPE.search(text):
            add("scope", 4, "scope details")

    # ---- platform rules
    if platform == "v2ex" and non_english:
        if V2EX_SELLER.search(text) and not V2EX_CLIENT.search(text[:120]):
            add("v2ex_seller", -60, "V2EX seller tag (接单/承接)")
        elif V2EX_CLIENT.search(text):
            add("v2ex_client", 55, "V2EX client request (外包/需求/预算)")
    if platform == "linkedin" and re.search(r"#hiring\b", text, re.I) and contract and not hire:
        add("linkedin_hiring_tag", 15, "#hiring with freelance/project terms")

    # ---- negative evidence
    if label:
        add("self_label", -80, label)
    if decisive:
        add("job_seeker", -60, f'job seeker / self-promotion "{_quote(decisive)}"')
    elif suggestive and not asking:
        add("self_description", -15, f'describes own skills "{_quote(suggestive)}"')
    partner = PARTNER_RE.search(text)
    if partner and not (hire or request):
        add("partner_call", -55, f'white-label / reseller / referral offer "{_quote(partner)}"')
    elif partner:  # with a hiring request it may be a buyer wanting a white-label delivery partner
        add("partner_ambiguous", -25, f'white-label / reseller wording "{_quote(partner)}" (ambiguous: Groq decides)')
    elif PARTNER_SOFT_RE.search(text):
        add("partner_soft", -15, f'partner call "{_quote(PARTNER_SOFT_RE.search(text))}" (ambiguous: Groq decides)')
    if seller:
        add("seller", -45 if not hire else -30, f'offers services "{_quote(seller)}"')
    if job_ad and not contract:
        add("employment_ad", -30, f'employee job ad "{_quote(job_ad)}"')
    if discussion and not asking:
        add("discussion", -25, f'discussion / announcement "{_quote(discussion)}"')
    if NON_TECH.search(text) and not category:
        add("non_technical", -30, "non-technical request")

    if non_english and not any(k.startswith("v2ex") for k in pts):
        pts.clear()
        why[:] = ["non-English post: the rule patterns cannot judge it, sent to Groq"]
        score = max(threshold, 50)
    else:
        score = max(0, min(100, sum(pts.values())))

    # ---- preliminary classification
    if label or decisive or pts.get("partner_call") or (seller and not (hire or tag or request)) \
            or pts.get("v2ex_seller"):
        classification = "job_seeker"
    elif (job_ad and not contract and not request) and not (platform == "linkedin" and contract):
        classification = "employment_ad"
    elif asking or pts.get("v2ex_client"):
        classification = "potential_client"
    elif discussion:
        classification = "discussion"
    elif not category and not non_english:
        classification = "irrelevant"
    else:
        classification = "unclear"
    passed = score >= threshold and classification in ("potential_client", "unclear")
    if passed:
        explanation = f"Selected for AI analysis: heuristic score {score} >= threshold {threshold}"
    elif classification not in ("potential_client", "unclear"):
        explanation = f"Filtered: classified as {classification.replace('_', ' ')} (score {score})"
    else:
        explanation = f"Filtered: heuristic score {score} < threshold {threshold}"
    if not asking and classification in ("unclear", "irrelevant", "discussion") and not non_english:
        explanation += "; no request to build or hire found"
    return {"score": int(score), "classification": classification, "passed": passed, "threshold": int(threshold),
            "reasons": why[:12], "signals": pts, "platform": platform, "explanation": explanation,
            "version": SCREEN_VERSION}
