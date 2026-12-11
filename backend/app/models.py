"""Data model shared by collectors, the pipeline and the API."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class LeadStatus(str, Enum):
    NEW = "new"                # collected, not yet scored
    SCORED = "scored"          # has an AI score
    QUALIFIED = "qualified"    # score >= threshold or manually verified relevant
    REJECTED = "rejected"      # manually verified irrelevant
    SUPPRESSED = "suppressed"  # contact opted out / asked for deletion
    CONTACTED = "contacted"    # (Task 5) outreach email sent


class RawItem(BaseModel):
    """What a collector yields before normalisation."""

    source: str                         # e.g. "hn_whoishiring", "reddit", "github", "agent_reach:web"
    source_id: str                      # stable id within the source
    url: Optional[str] = None
    title: Optional[str] = None
    text: str = ""
    author: Optional[str] = None
    posted_at: Optional[datetime] = None
    extra: dict[str, Any] = Field(default_factory=dict)


class Contact(BaseModel):
    emails: list[str] = Field(default_factory=list)
    websites: list[str] = Field(default_factory=list)
    channel_note: Optional[str] = None  # e.g. "reply on thread", "apply via URL"


class Score(BaseModel):
    value: float                         # 0..1 relevance
    backend: str                         # "llm:<model>" | "heuristic" | "classifier:<ver>"
    rationale: str = ""
    features: dict[str, Any] = Field(default_factory=dict)
    scored_at: datetime = Field(default_factory=utcnow)


class Label(BaseModel):
    value: bool                          # True = relevant lead
    reviewer: str
    note: str = ""
    labelled_at: datetime = Field(default_factory=utcnow)


class Lead(BaseModel):
    fingerprint: str
    canonical_url: Optional[str] = None
    source: str
    source_id: str
    title: str
    text: str
    author: Optional[str] = None
    company: Optional[str] = None
    posted_at: Optional[datetime] = None
    collected_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    seen_count: int = 1
    also_seen_in: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    remote: Optional[bool] = None
    contact: Contact = Field(default_factory=Contact)
    status: LeadStatus = LeadStatus.NEW
    score: Optional[Score] = None
    label: Optional[Label] = None
    extra: dict[str, Any] = Field(default_factory=dict)


# ---- API payloads ------------------------------------------------------------

class LabelIn(BaseModel):
    relevant: bool
    reviewer: str = "reviewer"
    note: str = ""


class SuppressIn(BaseModel):
    value: str                           # email address or domain
    reason: str = "opt-out"
