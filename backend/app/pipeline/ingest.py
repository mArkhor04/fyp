"""Collection run: collectors -> normalise -> filter -> de-duplicate -> store."""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Optional

from pymongo.errors import DuplicateKeyError

from ..collectors import Collector, CollectorError, build_collectors_checked
from ..config import Settings
from ..models import Contact, Lead, LeadStatus, RawItem
from . import suppression
from .contacts import extract_emails, extract_websites
from .dedup import NearDupIndex, fingerprint, simhash, to_signed64
from .normalize import canonical_url, detect_remote, extract_keywords, guess_company
from .linkedin_text import is_linkedin_url, split_linkedin_text
from .progress import Progress, progress_for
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
    heuristic_passed: int = 0  # new leads that passed the stage-1 gate (eligible for Groq)
    heuristic_filtered: int = 0  # new leads below the threshold / classified as not a client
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
                  near_dedup: bool = True, window: Optional[TimeWindow] = None,
                  on_item: Optional[Callable[[SourceStats], None]] = None,
                  threshold: Optional[int] = None, **_ignored) -> None:
    """Normalise, filter, de-duplicate and store. The recency gate runs here,
    before anything is stored or sent to the LLM; there is no "allow undated"
    escape hatch any more."""
    now = now or datetime.now(timezone.utc)
    window = window or TimeWindow.last_days(settings.recency_days)
    if threshold is None:
        from ..scoring.screening import effective_threshold

        threshold = effective_threshold(db, settings)
    for raw in items:
        stats.fetched += 1
        if on_item is not None:
            on_item(stats)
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
        if is_linkedin_url(raw.url):
            # keep the post body as the lead text; the author's profile headline is metadata
            text, headline, li_author = split_linkedin_text(text)
            title = re.sub(r"\s*\|\s*[^|]{1,120}$", "", title) if li_author and title.endswith(li_author) else title
            raw.extra = {**raw.extra, "platform": "linkedin", "author_headline": headline}
            raw.author = raw.author or li_author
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
        # stage 1: heuristic screening (deterministic, no API call)
        from ..scoring.screening import screen_lead

        h = screen_lead({"title": lead.title, "text": lead.text, "source": lead.source, "url": lead.url,
                         "extra": lead.extra}, threshold)
        lead.heuristic = h
        lead.ai_status = "pending" if h["passed"] or not settings.prefilter_enabled else "filtered"
        if lead.ai_status == "pending":
            stats.heuristic_passed += 1
        else:
            stats.heuristic_filtered += 1
        try:
            res = db.leads.insert_one(lead.model_dump(mode="python"))
        except DuplicateKeyError:
            stats.dup_exact += 1
            continue
        index.add(res.inserted_id, sh, raw.author, title, text)
        stats.inserted += 1


def _source_label(settings: Settings, name: str) -> str:
    try:
        from ..collectors import load_sources

        return next((src.get("label") or name for src in load_sources(settings.sources_file)
                     if src["name"] == name), name)
    except Exception:
        return name


def run_collection(db, settings: Settings, only: list[str] | None = None,
                   collectors: list[Collector] | None = None, window: Optional[TimeWindow] = None,
                   run_id=None, progress: Optional[Progress] = None,
                   keywords: Optional[list[str]] = None) -> RunReport:
    """Collect from the selected sources (`only`; None = sources enabled in sources.yaml)
    within `window` (None = last RECENCY_DAYS). Every source is attempted on its own:
    an unknown, blocked or failing source is reported, never fatal for the others.

    `progress` receives an event at every real step (see pipeline.progress).
    `keywords` (validated, see collectors.keywords) replace the built-in queries of every
    source that can search, and filter the sources that cannot; None/[] = built-in queries."""
    from ..collectors.keywords import plan_for

    keywords = list(keywords or [])
    progress = progress or progress_for(db, run_id)
    window = window or TimeWindow.last_days(settings.recency_days)
    from ..scoring.screening import effective_threshold

    threshold = effective_threshold(db, settings)
    progress.event("init", f"Initializing lead collection (posts published in the {window.describe()})")
    report = RunReport(started_at=datetime.now(timezone.utc))
    index = NearDupIndex.from_db(db, report.started_at - timedelta(days=max(settings.recency_days, 30) * 2))
    if collectors is None:
        progress.event("sources", "Loading selected sources")
        collectors, problems = build_collectors_checked(settings, only)
        for name, problem in problems.items():
            report.sources.setdefault(name, SourceStats()).error = problem
            log.warning("source %s not collected: %s", name, problem)
            progress.event("sources", f"{_source_label(settings, name)} cannot run: {problem}",
                           source=name, level="warning")
    labels = {c.name: _source_label(settings, c.name) for c in collectors}
    plans = {c.name: plan_for(c.kind, c.options, keywords) for c in collectors}
    if keywords:
        progress.event("keywords", f"Using {len(keywords)} keyword(s): " + ", ".join(f"'{k}'" for k in keywords))
        for c in collectors:
            pl = plans[c.name]
            if pl["uses"] == "keywords":
                msg = f"{labels[c.name]}: searches {len(pl['queries'])} keyword quer(ies) - {pl['how']}"
            elif pl["uses"] == "keyword_filter":
                msg = f"{labels[c.name]}: cannot search by keyword - {pl['how']}"
            else:
                msg = f"{labels[c.name]}: does not use keywords, built-in queries"
            progress.event("keywords", msg + (f" ({pl['limitation']})" if pl.get("limitation") else ""),
                           source=c.name, level="warning" if pl["uses"] != "keywords" else "info")
    else:
        progress.event("keywords", "No keywords chosen: every source uses its built-in search queries")
    progress.event("sources", f"{len(collectors)} source(s) to collect: " + (", ".join(labels.values()) or "none"),
                   current=0, total=len(collectors))
    if any(c.kind == "agent_reach" for c in collectors):
        from ..collectors.agent_reach import AgentReachClient

        client = AgentReachClient(settings.agent_reach_bin, settings.agent_reach_timeout)
        path = client.path()
        progress.event("agent_reach", f"Connecting to Agent-Reach ({path})" if path else
                       "Agent-Reach is not installed - its sources will fail",
                       level="info" if path else "error")
    total = len(collectors)
    for i, c in enumerate(collectors, 1):
        stats = report.sources.setdefault(c.name, SourceStats())
        c.window = window
        c.keywords = keywords
        label = labels[c.name]
        progress.event("collecting", f"Collecting posts from {label} ({i}/{total})",
                       current=i - 1, total=total, source=c.name)
        progress.position("collecting", i - 1, total, c.name, force=True, items_fetched=0, source_label=label)

        def tick(st: SourceStats, _label=label, _name=c.name, _i=i) -> None:
            progress.position("collecting", _i - 1, total, _name, items_fetched=st.fetched, items_saved=st.inserted,
                              source_label=_label)

        try:
            if "allow_undated" in c.options:
                log.warning("source %s: option allow_undated is no longer supported; undated "
                            "items are always rejected", c.name)
            process_items(db, settings, c.collect(), stats, index, window=window,
                          near_dedup=bool(c.options.get("near_dedup", True)), on_item=tick, threshold=threshold)
        except CollectorError as exc:
            stats.error = str(exc)
            log.warning("source %s failed: %s", c.name, exc)
        except Exception as exc:  # keep other sources running
            stats.error = f"{type(exc).__name__}: {exc}"
            log.exception("source %s crashed", c.name)
        dups = stats.dup_same_item + stats.dup_exact + stats.dup_near + stats.dup_url
        if stats.error:
            progress.event("collecting", f"{label} failed after {stats.fetched} post(s): {stats.error}",
                           current=i, total=total, source=c.name, level="error")
        else:
            progress.event("collecting", f"{label} finished: {stats.fetched} post(s) collected",
                           current=i, total=total, source=c.name)
        if stats.fetched:
            progress.event("processing",
                           f"{label}: normalized {stats.fetched} post(s) - {dups} duplicate(s) removed, "
                           f"{stats.stale + stats.future_dated} outside the time window, "
                           f"{stats.undated} without a trustworthy publication date",
                           current=i, total=total, source=c.name)
            if stats.inserted:
                progress.event("heuristic",
                               f"{label}: heuristic scoring of {stats.inserted} new post(s) - "
                               f"{stats.heuristic_passed} passed the threshold ({threshold}) and are eligible for "
                               f"Groq, {stats.heuristic_filtered} filtered out; all {stats.inserted} saved with "
                               f"their heuristic results",
                               current=i, total=total, source=c.name)
    report.finished_at = datetime.now(timezone.utc)
    t = report.totals()
    log.info("collection totals (%s): %s", window.describe(), t)
    dup_total = sum(t.get(k, 0) for k in ("dup_same_item", "dup_exact", "dup_near", "dup_url"))
    failed = [labels.get(k, k) for k, v in report.sources.items() if v.error]
    progress.event("collected",
                   f"Collection completed: {t.get('fetched', 0)} post(s) collected, {dup_total} duplicate(s) "
                   f"removed, {t.get('stale', 0) + t.get('future_dated', 0) + t.get('undated', 0)} rejected by "
                   f"the recency filter, {t.get('inserted', 0)} new post(s) saved and scored by heuristics: "
                   f"{t.get('heuristic_passed', 0)} eligible for Groq, {t.get('heuristic_filtered', 0)} filtered "
                   f"(threshold {threshold})"
                   + (f"; failed: {', '.join(failed)}" if failed else ""),
                   current=total, total=total, level="warning" if failed else "info")
    doc = {**report.to_doc(), "window": window.to_dict(), "window_label": window.describe(),
           "selected_sources": only, "keywords": keywords,
           "keyword_plan": {name: {k: v for k, v in pl.items() if k != "how"} for name, pl in plans.items()}}
    if run_id is not None:
        db.runs.update_one({"_id": run_id}, {"$set": {"collect": doc}})
    else:
        db.runs.insert_one(doc)
    return report
