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
    SCORED = "scored"          # scored, decision "rejected" (not a potential client)
    UNCERTAIN = "uncertain"    # scored, intent ambiguous: needs a human decision
    QUALIFIED = "qualified"    # decision "qualified" or manually verified relevant
    REJECTED = "rejected"      # manually verified irrelevant
    SUPPRESSED = "suppressed"  # contact opted out / asked for deletion
    CONTACTED = "contacted"    # (Task 5) outreach email sent
    EXPIRED = "expired"        # publication date fell outside the recency window


class RawItem(BaseModel):
    """What a collector yields before normalisation."""

    source: str                         # e.g. "hn_whoishiring", "reddit", "github", "agent_reach:web"
    source_id: str                      # stable id within the source
    url: Optional[str] = None
    title: Optional[str] = None
    text: str = ""
    author: Optional[str] = None
    posted_at: Optional[datetime] = None   # ORIGINAL publication time (UTC), see pipeline.recency
    # where posted_at came from: platform_created | feed_published | page_published
    # (trusted) or search_index | updated | retrieved (never accepted)
    date_source: Optional[str] = None
    extra: dict[str, Any] = Field(default_factory=dict)


class Contact(BaseModel):
    emails: list[str] = Field(default_factory=list)
    websites: list[str] = Field(default_factory=list)
    channel_note: Optional[str] = None  # e.g. "reply on thread", "apply via URL"


class Score(BaseModel):
    value: float                         # 0..1 relevance (= assessment.relevance_score / 100)
    backend: str                         # "llm:groq:<model>" | "heuristic" | "classifier:<ver>"
    rationale: str = ""
    features: dict[str, Any] = Field(default_factory=dict)   # weighted criterion points
    # Full structured classification (app.scoring.assessment.LeadAssessment)
    assessment: dict[str, Any] = Field(default_factory=dict)
    scored_at: datetime = Field(default_factory=utcnow)


class Label(BaseModel):
    value: bool                          # True = relevant lead
    reviewer: str
    note: str = ""
    labelled_at: datetime = Field(default_factory=utcnow)


class Lead(BaseModel):
    fingerprint: str
    canonical_url: Optional[str] = None
    url: Optional[str] = None            # original source URL as collected
    source: str
    source_id: str
    title: str
    text: str
    author: Optional[str] = None
    company: Optional[str] = None
    posted_at: Optional[datetime] = None
    date_source: Optional[str] = None
    # time window the lead was collected under ({"max_age_hours": 24} or {"start","end"});
    # the scoring gate and the expiry sweep re-check the lead against it
    collection_window: Optional[dict[str, Any]] = None
    # stage 1 (heuristic screening, app.scoring.heuristic.screen) and stage-2 state
    heuristic: Optional[dict[str, Any]] = None
    ai_status: Optional[str] = None      # pending | filtered | analyzed | expired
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


# ---- content distribution payloads ------------------------------------------

class ContentIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    body: str = Field("", max_length=20000)           # brief / default text
    url: Optional[str] = None                          # page being promoted
    media_urls: list[str] = Field(default_factory=list, max_length=4)
    schema_type: Optional[str] = None                  # "JobPosting" / "BroadcastEvent" enable the Indexing API
    variants: dict[str, dict[str, Any]] = Field(default_factory=dict)


class GenerateIn(BaseModel):
    platforms: list[str] = Field(default_factory=lambda: ["x", "facebook"])


class PublishIn(BaseModel):
    platforms: list[str]
    force: bool = False
    dry_run: Optional[bool] = None                     # None = PUBLISH_DRY_RUN setting


class ManualCompleteIn(BaseModel):
    external_url: str
    note: str = ""


class PipelineRunIn(BaseModel):
    sources: list[str] = Field(min_length=1)           # source ids from GET /api/lead-sources
    window: Optional[str] = None                        # preset: 1h 6h 12h 24h 3d 7d 14d 30d
    hours: Optional[float] = Field(None, gt=0)          # or any number of hours
    start: Optional[str] = None                         # or a custom range (ISO-8601, with time zone)
    end: Optional[str] = None
    score: bool = True                                  # analyse new leads with Groq right after collecting
    keywords: Optional[list[str]] = None                # search keywords; None/[] = built-in queries per source
