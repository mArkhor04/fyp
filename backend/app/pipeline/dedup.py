"""De-duplication.

Three layers, cheapest first:
  1. (source, source_id)        - same item fetched again on the next run
  2. exact fingerprint          - SHA-256 of normalised text (cross-posted copies)
  3. near-duplicate             - 64-bit SimHash over word 3-shingles.
        Hamming <= NEAR_DUP_BITS            -> duplicate
        Hamming <= CANDIDATE_BITS           -> candidate, confirmed when the
                                               normalised texts have rapidfuzz
                                               ratio >= TEXT_SIMILARITY (order-sensitive)
                                               and similar length
     Catches reposts with small edits ("Still looking!", new rate...).
     Plus same-author + fuzzy title (>= 92) for short posts where SimHash is
     unreliable.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Optional

from rapidfuzz import fuzz

from .normalize import normalize_text

NEAR_DUP_BITS = 3
CANDIDATE_BITS = 18
TEXT_SIMILARITY = 90
MIN_LENGTH_RATIO = 0.7
SHORT_TEXT_WORDS = 25
TITLE_SIMILARITY = 92


def fingerprint(title: str, text: str) -> str:
    norm = normalize_text(f"{title}\n{text}")[:5000]
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def _h64(token: str) -> int:
    return int.from_bytes(hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest(), "big")


def simhash(text: str, n: int = 3) -> int:
    words = normalize_text(text).split()
    if not words:
        return 0
    shingles = [" ".join(words[i:i + n]) for i in range(max(1, len(words) - n + 1))]
    v = [0] * 64
    for sh in shingles:
        h = _h64(sh)
        for b in range(64):
            v[b] += 1 if (h >> b) & 1 else -1
    out = 0
    for b in range(64):
        if v[b] > 0:
            out |= 1 << b
    return out


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def to_signed64(x: int) -> int:
    """MongoDB stores int64 signed; convert for storage."""
    return x - (1 << 64) if x >= (1 << 63) else x


def from_signed64(x: int) -> int:
    return x + (1 << 64) if x < 0 else x


@dataclass
class _Entry:
    lead_id: object
    simhash: int
    author: Optional[str]
    title: str
    short: bool
    norm: str


@dataclass
class NearDupIndex:
    """In-memory index of recent leads (loaded once per run; fine for 10^4-10^5 leads)."""

    entries: list[_Entry] = field(default_factory=list)

    @classmethod
    def from_db(cls, db, since) -> "NearDupIndex":
        idx = cls()
        cur = db.leads.find(
            {"collected_at": {"$gte": since}},
            {"_id": 1, "extra.simhash": 1, "author": 1, "title": 1, "text": 1},
        )
        for d in cur:
            sh = (d.get("extra") or {}).get("simhash")
            if sh is None:
                continue
            idx.add(d["_id"], from_signed64(sh), d.get("author"), d.get("title", ""), d.get("text", ""))
        return idx

    def add(self, lead_id, sh: int, author: Optional[str], title: str, text: str) -> None:
        short = len((text or "").split()) < SHORT_TEXT_WORDS
        norm = normalize_text(f"{title}\n{text}")[:2000]
        self.entries.append(_Entry(lead_id, sh, (author or "").lower() or None, title or "", short, norm))

    def find(self, sh: int, author: Optional[str], title: str, text: str):
        short = len((text or "").split()) < SHORT_TEXT_WORDS
        a = (author or "").lower() or None
        norm = normalize_text(f"{title}\n{text}")[:2000]
        for e in self.entries:
            if not short and not e.short and sh:
                d = hamming(sh, e.simhash)
                if d <= NEAR_DUP_BITS:
                    return e.lead_id
                if d <= CANDIDATE_BITS and _similar_text(norm, e.norm):
                    return e.lead_id
            if a and e.author == a and fuzz.token_sort_ratio(title, e.title) >= TITLE_SIMILARITY:
                return e.lead_id
        return None


def _similar_text(a: str, b: str) -> bool:
    la, lb = len(a), len(b)
    if not la or not lb or min(la, lb) / max(la, lb) < MIN_LENGTH_RATIO:
        return False
    # fuzz.ratio, not token_set_ratio: token_set_ratio scores 100 whenever one
    # text's words are a subset of the other's, which wrongly merged different
    # GitHub bounty issues that share the same bot-generated template.
    return fuzz.ratio(a, b) >= TEXT_SIMILARITY
