"""Generate platform-specific copy for a piece of content with Groq.

The model writes the copy; platform limits are then enforced in code (X's
280-character weighted limit, Facebook length, freelance-profile field
lengths), so an over-long answer is never published as-is.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from typing import Iterable

from ..config import Settings
from ..llm import GroqLLM

log = logging.getLogger(__name__)

X_MAX = 280
X_URL_WEIGHT = 23  # every URL counts as 23 characters after t.co wrapping
_URL_RE = re.compile(r"https?://\S+")

PLATFORM_GUIDE = {
    "x": "X (Twitter) post: <= 240 characters of text BEFORE the link (the link is appended separately), "
         "1-2 relevant hashtags at most, no emojis spam.",
    "facebook": "Facebook Page post: 2-4 short paragraphs, friendly and professional, ends with a call to action.",
    "upwork": "Upwork profile / Project Catalog listing: a title (<= 70 chars) and an overview (<= 1200 chars) "
              "describing the service, deliverables and process. No contact details or external links "
              "(Upwork rules forbid them before a contract).",
    "fiverr": "Fiverr gig: a title starting with 'I will' (<= 80 chars), a description (<= 1200 chars), and "
              "up to 5 search tags. No contact details or external links (Fiverr rules forbid them).",
    "freelancer": "Freelancer.com profile / portfolio item: a headline (<= 50 chars) and a summary (<= 1000 chars). "
                  "No contact details or external links.",
}

SYSTEM = """You write marketing copy for a software development agency.
Agency services: {services}.
Write honest copy: no invented clients, numbers, awards or guarantees.
Return ONLY a JSON object mapping each requested platform key to an object:
{{"<platform>": {{"title": "<optional title>", "text": "<post body>", "tags": ["<optional>"]}}}}"""

USER = """Write copy for these platforms: {platforms}.
Platform rules:
{rules}

CONTENT BRIEF
title: {title}
link: {url}
brief:
<<<
{brief}
>>>"""


def x_weighted_length(text: str) -> int:
    """Approximation of X's weighted length: URLs = 23, CJK/emoji = 2, others = 1."""
    n = 0
    rest = _URL_RE.sub(lambda m: "\0", text)
    n += rest.count("\0") * X_URL_WEIGHT
    for ch in rest.replace("\0", ""):
        cp = ord(ch)
        light = cp <= 0x10FF or 0x2000 <= cp <= 0x200D or 0x2010 <= cp <= 0x201F or 0x2032 <= cp <= 0x2037
        n += 1 if light else 2
    return n


def fit_x(text: str, url: str | None = None) -> str:
    """Trim text so text + url fits in 280 weighted chars, cutting on a word boundary."""
    text = unicodedata.normalize("NFC", (text or "").strip())
    suffix = f" {url}" if url and url not in text else ""
    if x_weighted_length(text + suffix) <= X_MAX:
        return text + suffix
    budget = X_MAX - x_weighted_length(suffix) - 1  # room for the ellipsis
    out = ""
    for word in text.split(" "):
        cand = f"{out} {word}".strip()
        if x_weighted_length(cand) > budget:
            break
        out = cand
    return f"{out.rstrip(' ,.;:')}…{suffix}"


LIMITS = {"facebook": 5000, "upwork": 1200, "fiverr": 1200, "freelancer": 1000}
TITLE_LIMITS = {"upwork": 70, "fiverr": 80, "freelancer": 50}
CONTACT_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|https?://\S+|\b(?:whatsapp|telegram|skype)\b", re.I)


def enforce_limits(platform: str, variant: dict, url: str | None) -> dict:
    title = str(variant.get("title") or "").strip()
    text = str(variant.get("text") or "").strip()
    tags = [str(t).strip().lstrip("#") for t in (variant.get("tags") or []) if str(t).strip()][:5]
    if platform == "x":
        text = fit_x(text, url)
    elif platform in ("upwork", "fiverr", "freelancer"):
        # marketplaces forbid off-platform contact details in profiles/gigs
        text = CONTACT_RE.sub("", text)
        text = re.sub(r"[ \t]{2,}", " ", text).strip()[:LIMITS[platform]]
        title = title[:TITLE_LIMITS[platform]]
    elif platform in LIMITS:
        text = text[:LIMITS[platform]]
    return {"title": title, "text": text, "tags": tags}


class ContentGenerator:
    def __init__(self, settings: Settings, llm: GroqLLM | None = None):
        self.s = settings
        self.llm = llm or GroqLLM(settings)

    def generate(self, title: str, brief: str, platforms: Iterable[str], url: str | None = None) -> dict:
        """Returns {platform: {"title", "text", "tags"}}. Raises app.llm.LLMError."""
        plats = [p for p in platforms if p in PLATFORM_GUIDE]
        if not plats:
            return {}
        data = self.llm.chat_json(
            SYSTEM.format(services=self.s.agency_services),
            USER.format(platforms=", ".join(plats), rules="\n".join(f"- {p}: {PLATFORM_GUIDE[p]}" for p in plats),
                        title=title, url=url or "(none)", brief=brief[:6000]),
            purpose="content", max_tokens=2500)
        out = {}
        for p in plats:
            v = data.get(p)
            if isinstance(v, str):
                v = {"text": v}
            if not isinstance(v, dict) or not v.get("text"):
                log.warning("content generator: no copy returned for %s", p)
                continue
            out[p] = enforce_limits(p, v, url)
        return out
