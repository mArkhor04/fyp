"""Collection run: collectors -> normalise -> filter -> de-duplicate -> store."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from pymongo.errors import DuplicateKeyError

from ..collectors import Collector, CollectorError, build_collectors
from ..config import Settings
from ..models import Contact, Lead, LeadStatus, RawItem
from . import suppression
from .contacts import extract_emails, extract_websites
from .dedup import NearDupIndex, fingerprint, simhash, to_signed64
from .normalize import canonical_url, detect_remote, extract_keywords, guess_company

log = logging.getLogger(__name__)

MIN_TEXT_CHARS = 40


@dataclass
class SourceStats:
    fetched: int = 0
    inserted: int = 0
    dup_same_item: int = 0
    dup_exact: int = 0
    dup_near: int = 0
    stale: int = 0
    undated: int = 0
    too_short: int = 0
    suppressed: int = 0
    error: Optional[str] = None


@dataclass
class RunReport:
    started_at: datetime
    finished_at: Optional[datetime] = None
    sources: dict[str, SourceStats] = field(default_factory=dict)

    def to_doc(self) -> dict:
        return {"kind": "collect", "started_at": self.started_at, "finished_at": self.finished_at,
                "sources": {k: asdict(v) for k, v in self.sources.items()},
                "totals": self.totals()}

    def totals(self) -> dict:
        t: dict[str, int] = {}
        for s in self.sources.values():
            for k, v in asdict(s).items():
                if isinstance(v, int):
                    t[k] = t.get(k, 0) + v
        return t


def _merge_sighting(db, lead_id, source: str, now: datetime) -> None:
    db.leads.update_one(
        {"_id": lead_id},
        {"$set": {"last_seen_at": now}, "$inc": {"seen_count": 1}, "$addToSet": {"also_seen_in": source}},
    )


def process_items(db, settings: Settings, items: Iterable[RawItem], stats: SourceStats,
                  index: NearDupIndex, allow_undated: bool = False, now: Optional[datetime] = None,
                  near_dedup: bool = True) -> None:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=settings.recency_days)
    for raw in items:
        stats.fetched += 1
        db.raw_items.insert_one({"source": raw.source, "source_id": raw.source_id,
                                 "fetched_at": now, "item": raw.model_dump(mode="json")})

        # 1. same item seen on an earlier run
        existing = db.leads.find_one({"source": raw.source, "source_id": raw.source_id}, {"_id": 1})
        if existing:
            stats.dup_same_item += 1
            db.leads.update_one({"_id": existing["_id"]}, {"$set": {"last_seen_at": now}})
            continue

        # 2. recency filter
        if raw.posted_at is None:
            if not allow_undated:
                stats.undated += 1
                continue
        elif raw.posted_at < cutoff:
            stats.stale += 1
            continue

        title = (raw.title or "").strip() or (raw.text or "").strip().split("\n", 1)[0][:200]
        text = (raw.text or "").strip()
        if len(f"{title} {text}") < MIN_TEXT_CHARS:
            stats.too_short += 1
            continue

        full = f"{title}\n{text}"
        emails, sites = extract_emails(full), extract_websites(full)

        # 3. opt-out / deletion-request suppression
        if suppression.is_suppressed(db, emails, sites):
            stats.suppressed += 1
            continue

        # 4. exact duplicate (e.g. cross-posted to two subreddits)
        fp = fingerprint(title, text)
        dup = db.leads.find_one({"fingerprint": fp}, {"_id": 1})
        if dup:
            stats.dup_exact += 1
            _merge_sighting(db, dup["_id"], raw.source, now)
            continue

        # 5. near duplicate
        sh = simhash(full)
        near = index.find(sh, raw.author, title, text) if near_dedup else None
        if near is not None:
            stats.dup_near += 1
            _merge_sighting(db, near, raw.source, now)
            continue

        lead = Lead(
            fingerprint=fp,
            canonical_url=canonical_url(raw.url),
            source=raw.source,
            source_id=raw.source_id,
            title=title[:300],
            text=text[:20000],
            author=raw.author,
            company=guess_company(title, raw.source),
            posted_at=raw.posted_at,
            collected_at=now,
            last_seen_at=now,
            keywords=extract_keywords(full),
            remote=detect_remote(full),
            contact=Contact(emails=emails, websites=sites,
                            channel_note=None if emails else "reply via source post"),
            status=LeadStatus.NEW,
            extra={**raw.extra, "simhash": to_signed64(sh), "undated": raw.posted_at is None},
        )
        try:
            res = db.leads.insert_one(lead.model_dump(mode="python"))
        except DuplicateKeyError:
            stats.dup_exact += 1
            continue
        index.add(res.inserted_id, sh, raw.author, title, text)
        stats.inserted += 1


def run_collection(db, settings: Settings, only: list[str] | None = None,
                   collectors: list[Collector] | None = None) -> RunReport:
    report = RunReport(started_at=datetime.now(timezone.utc))
    index = NearDupIndex.from_db(db, report.started_at - timedelta(days=settings.recency_days * 2))
    for c in collectors if collectors is not None else build_collectors(settings, only):
        stats = report.sources.setdefault(c.name, SourceStats())
        try:
            process_items(db, settings, c.collect(), stats, index,
                          allow_undated=bool(c.options.get("allow_undated", c.kind == "agent_reach")),
                          near_dedup=bool(c.options.get("near_dedup", True)))
        except CollectorError as exc:
            stats.error = str(exc)
            log.warning("source %s failed: %s", c.name, exc)
        except Exception as exc:  # keep other sources running
            stats.error = f"{type(exc).__name__}: {exc}"
            log.exception("source %s crashed", c.name)
    report.finished_at = datetime.now(timezone.utc)
    db.runs.insert_one(report.to_doc())
    return report
