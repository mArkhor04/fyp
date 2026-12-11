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
from .recency import RecencyReason, check_recency

log = logging.getLogger(__name__)
rejections = logging.getLogger("leadgen.rejections")  # one line per rejected item, with the reason

MIN_TEXT_CHARS = 40


@dataclass
class SourceStats:
    fetched: int = 0
    inserted: int = 0
    dup_same_item: int = 0
    dup_exact: int = 0
    dup_near: int = 0
    dup_url: int = 0           # same canonical URL already stored from another source
    stale: int = 0             # published before the recency cutoff
    undated: int = 0           # no publication date, or only an untrusted / invalid one
    future_dated: int = 0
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


def _reject(db, raw: RawItem, reason: str, now: datetime, detail: str = "") -> None:
    rejections.info("rejected source=%s id=%s reason=%s %s", raw.source, raw.source_id, reason, detail)
    db.raw_items.update_one({"source": raw.source, "source_id": raw.source_id, "fetched_at": now},
                            {"$set": {"rejected_reason": reason}})


def process_items(db, settings: Settings, items: Iterable[RawItem], stats: SourceStats,
                  index: NearDupIndex, now: Optional[datetime] = None,
                  near_dedup: bool = True, **_ignored) -> None:
    """Normalise, filter, de-duplicate and store. The recency gate runs here,
    before anything is stored or sent to the LLM; there is no "allow undated"
    escape hatch any more."""
    now = now or datetime.now(timezone.utc)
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

        # 2. recency gate on the ORIGINAL publication date (UTC, trusted provenance only)
        # a collector that does not say where its date came from is not trusted
        rec = check_recency(raw.posted_at, settings.recency_days, now, raw.date_source or "unknown")
        if not rec.valid:
            if rec.reason == RecencyReason.STALE:
                stats.stale += 1
            elif rec.reason == RecencyReason.FUTURE:
                stats.future_dated += 1
            else:
                stats.undated += 1
            _reject(db, raw, rec.reason, now,
                    f"published={rec.published_at.isoformat() if rec.published_at else None} "
                    f"date_source={raw.date_source} cutoff={rec.cutoff.isoformat()}")
            continue

        title = (raw.title or "").strip() or (raw.text or "").strip().split("\n", 1)[0][:200]
        text = (raw.text or "").strip()
        if len(f"{title} {text}") < MIN_TEXT_CHARS:
            stats.too_short += 1
            _reject(db, raw, "too_short", now)
            continue

        full = f"{title}\n{text}"
        emails, sites = extract_emails(full), extract_websites(full)

        # 3. opt-out / deletion-request suppression
        if suppression.is_suppressed(db, emails, sites):
            stats.suppressed += 1
            _reject(db, raw, "suppressed_contact", now)
            continue

        # 4. same post reached through a different source (e.g. reddit API + web search)
        curl = canonical_url(raw.url)
        if curl:
            same_url = db.leads.find_one({"canonical_url": curl}, {"_id": 1})
            if same_url:
                stats.dup_url += 1
                _merge_sighting(db, same_url["_id"], raw.source, now)
                _reject(db, raw, "duplicate_url", now, curl)
                continue

        # 5. exact duplicate (e.g. cross-posted to two subreddits)
        fp = fingerprint(title, text)
        dup = db.leads.find_one({"fingerprint": fp}, {"_id": 1})
        if dup:
            stats.dup_exact += 1
            _merge_sighting(db, dup["_id"], raw.source, now)
            _reject(db, raw, "duplicate_exact", now)
            continue

        # 6. near duplicate
        sh = simhash(full)
        near = index.find(sh, raw.author, title, text) if near_dedup else None
        if near is not None:
            stats.dup_near += 1
            _merge_sighting(db, near, raw.source, now)
            _reject(db, raw, "duplicate_near", now)
            continue

        lead = Lead(
            fingerprint=fp,
            canonical_url=curl,
            url=raw.url,
            source=raw.source,
            source_id=raw.source_id,
            title=title[:300],
            text=text[:20000],
            author=raw.author,
            company=guess_company(title, raw.source),
            posted_at=rec.published_at,
            date_source=raw.date_source,
            collected_at=now,
            last_seen_at=now,
            keywords=extract_keywords(full),
            remote=detect_remote(full),
            contact=Contact(emails=emails, websites=sites,
                            channel_note=None if emails else "reply via source post"),
            status=LeadStatus.NEW,
            extra={**raw.extra, "simhash": to_signed64(sh)},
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
            if "allow_undated" in c.options:
                log.warning("source %s: option allow_undated is no longer supported; undated "
                            "items are always rejected", c.name)
            process_items(db, settings, c.collect(), stats, index,
                          near_dedup=bool(c.options.get("near_dedup", True)))
        except CollectorError as exc:
            stats.error = str(exc)
            log.warning("source %s failed: %s", c.name, exc)
        except Exception as exc:  # keep other sources running
            stats.error = f"{type(exc).__name__}: {exc}"
            log.exception("source %s crashed", c.name)
    report.finished_at = datetime.now(timezone.utc)
    log.info("collection totals: %s", report.totals())
    db.runs.insert_one(report.to_doc())
    return report
