"""Normalisation: canonical URLs, clean text, keywords, remote flag, company guess."""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PARAMS = re.compile(r"^(utm_|fbclid$|gclid$|ref$|ref_src$|mc_cid$|mc_eid$|igshid$|si$)", re.I)


def canonical_url(url: str | None) -> str | None:
    if not url:
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    host = parts.netloc.lower().removeprefix("www.").removeprefix("old.").removeprefix("m.")
    path = re.sub(r"/+$", "", parts.path) or "/"
    query = urlencode(sorted((k, v) for k, v in parse_qsl(parts.query) if not TRACKING_PARAMS.match(k)))
    return urlunsplit(("https", host, path, query, ""))


def normalize_text(text: str) -> str:
    """Lower-case, strip accents/URLs/punctuation and collapse whitespace (for hashing)."""
    t = unicodedata.normalize("NFKD", text or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"[^a-z0-9@.+ ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# Skills/keywords relevant to the agency's services (used as features & filters).
KEYWORDS = {
    "web": r"\b(web ?app|website|web development|frontend|front-end|full[- ]?stack)\b",
    "mobile": r"\b(mobile app|ios|android|flutter|react native|swift|kotlin)\b",
    "react": r"\breact(\.js|js)?\b",
    "node": r"\b(node(\.js|js)?|express)\b",
    "python": r"\b(python|django|flask|fastapi)\b",
    "php": r"\b(php|laravel|wordpress)\b",
    "dotnet": r"\b(\.net|c#|asp\.net|blazor)\b",
    "cloud": r"\b(aws|azure|gcp|cloud|devops|kubernetes|docker)\b",
    "ai_ml": r"\b(ai|machine learning|ml|llm|gpt|chatbot|nlp|computer vision)\b",
    "ecommerce": r"\b(shopify|woocommerce|e-?commerce|online store)\b",
    "mvp": r"\b(mvp|prototype|proof of concept|poc)\b",
    "freelance": r"\b(freelanc\w*|contract(or)?|part[- ]time|project[- ]based|fixed[- ]price)\b",
    "budget": r"(\$\s?\d[\d,]*k?|\busd\b|\bbudget\b|\bper hour\b|/hr\b|\brate\b)",
}
_KW = {k: re.compile(v, re.I) for k, v in KEYWORDS.items()}

REMOTE_RE = re.compile(r"\b(remote|anywhere|distributed|wfh|work from home)\b", re.I)
ONSITE_ONLY_RE = re.compile(r"\b(on-?site only|no remote|in[- ]office only)\b", re.I)


def extract_keywords(text: str) -> list[str]:
    return sorted(k for k, rx in _KW.items() if rx.search(text or ""))


def detect_remote(text: str) -> bool | None:
    if ONSITE_ONLY_RE.search(text or ""):
        return False
    if REMOTE_RE.search(text or ""):
        return True
    return None


def guess_company(title: str, source: str) -> str | None:
    """HN posts conventionally start 'Company | Role | Location | ...'."""
    if source.startswith("hn") and "|" in (title or ""):
        head = title.split("|", 1)[0].strip()
        head = re.sub(r"^seeking freelancer\s*[-:|]?\s*", "", head, flags=re.I).strip()
        if 1 < len(head) <= 80:
            return head
    return None
