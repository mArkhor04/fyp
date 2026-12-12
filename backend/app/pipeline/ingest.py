"""Collection run: collectors -> normalise -> filter -> de-duplicate -> store."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from pymongo.errors import DuplicateKeyError

from ..collectors import Collector, CollectorError, build_collectors_checked
from ..config import Settings
from ..models import Contact, Lead, LeadStatus, RawItem
from . import suppression
from .contacts import extract_emails, extract_websites
from .dedup import NearDupIndex, fingerprint, simhash, to_signed64
from .normalize import canonical_url, detect_remote, extract_keywords, guess_company
from .recency import RecencyReason, TimeWindow, check_recency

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
    deleted_before: int = 0    # the user deleted this post earlier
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
                  near_dedup: bool = True, window: Optional[TimeWindow] = None, **_ignored) -> None:
    """Normalise, filter, de-duplicate and store. The recency gate runs here,
    before anything is stored or sent to the LLM; there is no "allow undated"
    escape hatch any more."""
    now = now or datetime.now(timezone.utc)
    window = window or TimeWindow.last_days(settings.recency_days)
    for raw in items:
        stats.fetched += 1
        db.raw_items.insert_one({"source": raw.source, "source_id": raw.source_id,
                                 "fetched_at": now, "item": raw.model_dump(mode="json")})

        # 0. the user deleted this exact post earlier: never bring it back
        if db.deleted_leads.find_one({"source_id_key": f"{raw.source}\x00{raw.source_id}"}, {"_id": 1}):
            stats.deleted_before += 1
            continue

        # 1. same item seen on an earlier run
        existing = db.leads.find_one({"source": raw.source, "source_id": raw.source_id}, {"_id": 1})
        if existing:
            stats.dup_same_item += 1
            db.leads.update_one({"_id": existing["_id"]}, {"$set": {"last_seen_at": now}})
            continue

        # 2. recency gate on the ORIGINAL publication date (UTC, trusted provenance only)
        # a collector that does not say where its date came from is not trusted
        rec = check_recency(raw.posted_at, window, now, raw.date_source or "unknown")
        if not rec.valid:
            if rec.reason in (RecencyReason.STALE, RecencyReason.AFTER_END):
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
        if db.deleted_leads.find_one({"fingerprint": fp}, {"_id": 1}):
            stats.deleted_before += 1
            continue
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
            collection_window=window.to_dict(),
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
                   collectors: list[Collector] | None = None, window: Optional[TimeWindow] = None,
                   run_id=None) -> RunReport:
    """Collect from the selected sources (`only`; None = sources enabled in sources.yaml)
    within `window` (None = last RECENCY_DAYS). Every source is attempted on its own:
    an unknown, blocked or failing source is reported, never fatal for the others."""
    window = window or TimeWindow.last_days(settings.recency_days)
    report = RunReport(started_at=datetime.now(timezone.utc))
    index = NearDupIndex.from_db(db, report.started_at - timedelta(days=max(settings.recency_days, 30) * 2))
    if collectors is None:
        collectors, problems = build_collectors_checked(settings, only)
        for name, problem in problems.items():
            report.sources.setdefault(name, SourceStats()).error = problem
            log.warning("source %s not collected: %s", name, problem)
    for c in collectors:
        stats = report.sources.setdefault(c.name, SourceStats())
        c.window = window
        try:
            if "allow_undated" in c.options:
                log.warning("source %s: option allow_undated is no longer supported; undated "
                            "items are always rejected", c.name)
            process_items(db, settings, c.collect(), stats, index, window=window,
                          near_dedup=bool(c.options.get("near_dedup", True)))
        except CollectorError as exc:
            stats.error = str(exc)
            log.warning("source %s failed: %s", c.name, exc)
        except Exception as exc:  # keep other sources running
            stats.error = f"{type(exc).__name__}: {exc}"
            log.exception("source %s crashed", c.name)
    report.finished_at = datetime.now(timezone.utc)
    log.info("collection totals (%s): %s", window.describe(), report.totals())
    doc = {**report.to_doc(), "window": window.to_dict(), "window_label": window.describe(),
           "selected_sources": only}
    if run_id is not None:
        db.runs.update_one({"_id": run_id}, {"$set": {"collect": doc}})
    else:
        db.runs.insert_one(doc)
    return report
